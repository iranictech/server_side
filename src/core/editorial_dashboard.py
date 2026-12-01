"""Read-only queues for the two active editorial roles.

The queue predicates use the existing workflow/assignment models. They grant
no permission to modify articles or to access another journal.
"""

from dataclasses import dataclass
from urllib.parse import urlencode

from django.core.exceptions import PermissionDenied
from django.core.paginator import Paginator
from django.db.models import Count, F, OuterRef, Q, Subquery
from django.http import Http404
from django.urls import NoReverseMatch, reverse
from django.utils import timezone

from core.models import Workflow
from review.models import DecisionDraft, EditorAssignment, ReviewAssignment, ReviewRound
from submission import models as sub


EDITORIAL_ROLES = {
    "editor-in-chief": ("Editor-in-Chief", "editor"),
    "section-editor": ("Section Editor", "section-editor"),
}
CLOSED_STAGES = sub.FINAL_STAGES
PRE_REVIEW_STAGES = {sub.STAGE_UNASSIGNED, sub.STAGE_ASSIGNED}
PAGE_SIZE = 25


@dataclass
class Queue:
    key: str
    label: str
    description: str
    scope: str
    queryset: object
    count: int
    url: str
    selected: bool = False
    tools_url: str = None

    @property
    def sidebar_label(self):
        return {
            "active": "All active",
            "awaiting-review": "Awaiting review",
            "closed": "Closed manuscripts",
            "overdue": "Overdue reviews",
            "decision-drafts": "Decision drafts",
        }.get(self.key, self.label)


def active_editorial_role(request):
    """Only the actual enrolled, selected role can open the new dashboard."""
    slug = getattr(request, "active_role_slug", None)
    user = request.user
    if (
        slug in EDITORIAL_ROLES
        and request.journal
        and user.is_authenticated
        and user.is_active
        and user.has_active_role(request, slug, staff_override=False)
    ):
        return slug
    return None


def stage_counts(articles):
    # Article has Meta.ordering; clear it so GROUP BY doesn't split by title/date.
    return {
        row["stage"]: row["total"]
        for row in articles.order_by().values("stage").annotate(total=Count("pk"))
    }


def article_workflow_elements(journal):
    # Unlike journal.workflow(), this function never creates a missing workflow.
    workflow = Workflow.objects.filter(journal=journal).order_by("pk").first()
    if workflow is None:
        return []
    return list(
        workflow.elements.filter(journal=journal).order_by(
            "order", "element_name", "pk"
        )
    )


def queue_url(scope, key, page=None):
    query = {"scope": scope, "queue": key}
    if page is not None:
        query["page"] = page
    return reverse("core_dashboard") + "?" + urlencode(query)


def overdue_article_ids(journal, now_date):
    """Distinct manuscripts with an outstanding due review in the latest round."""
    latest_round = (
        ReviewRound.objects.filter(article_id=OuterRef("article_id"))
        .order_by("-round_number")
        .values("pk")[:1]
    )
    return (
        ReviewAssignment.objects.filter(
            article__journal=journal,
            article__stage=sub.STAGE_UNDER_REVIEW,
            review_round_id=Subquery(latest_round),
            is_complete=False,
            date_declined__isnull=True,
            date_due__lte=now_date,
        )
        .exclude(decision="withdrawn")
        .order_by()
        .values("article_id")
    )


def pending_draft_article_ids(journal, **recipient):
    """Pending decisions are real drafts, not a claim of decision readiness."""
    return (
        DecisionDraft.objects.filter(
            article__journal=journal,
            article__stage__in=sub.REVIEW_ACCESSIBLE_STAGES,
            **recipient,
        )
        .filter(Q(editor_decision__isnull=True) | Q(editor_decision=""))
        .order_by()
        .values("article_id")
    )


def workflow_label(element):
    labels = {
        "review": "Review",
        "copyediting": "Copyediting",
        "typesetting": "Typesetting",
        "production": "Production",
        "proofing": "Proofing",
        "prepublication": "Prepublication",
    }
    return labels.get(
        element.element_name,
        element.element_name.replace("_", " ").replace("-", " ").title(),
    )


def action_url(article, elements, selected, role):
    """Reuse existing routes; do not add bypasses or link to unknown workflows."""
    if selected.key == "decision-drafts":
        route = (
            "decision_helper" if role == "editor-in-chief" else "review_draft_decision"
        )
    elif article.stage == sub.STAGE_UNASSIGNED:
        route = "review_unassigned_article"
    elif article.stage in CLOSED_STAGES:
        route = "manage_archive_article"
    else:
        element = next(
            (element for element in elements if article.stage in element.stages), None
        )
        route = element.jump_url if element else None
    if not route:
        return None
    try:
        return reverse(route, kwargs={"article_id": article.pk})
    except NoReverseMatch:
        return None


def build_editorial_queues(request):
    """The same read-only queue catalogue powers the main sidebar and grid."""
    role = active_editorial_role(request)
    if role is None:
        raise PermissionDenied("An active editorial role in this journal is required.")
    can_oversee = role == "editor-in-chief"
    role_label, assignment_type = EDITORIAL_ROLES[role]

    journal = request.journal
    user_id = request.user.pk
    articles = sub.Article.objects.filter(journal=journal).exclude(
        stage=sub.STAGE_UNSUBMITTED
    )
    assigned_ids = (
        EditorAssignment.objects.filter(
            article__journal=journal, editor_id=user_id, editor_type=assignment_type
        )
        .order_by()
        .values("article_id")
    )
    mine = articles.filter(pk__in=Subquery(assigned_ids))
    active = mine.exclude(stage__in=CLOSED_STAGES)
    elements = article_workflow_elements(journal)
    my_counts = stage_counts(mine)
    journal_counts = stage_counts(articles) if can_oversee else {}
    groups = {"mine": [], "mine_attention": [], "journal": [], "journal_attention": []}
    queues = {}

    def add(group, key, label, description, queryset, count=None):
        scope_name = "mine" if group.startswith("mine") else "journal"
        queue = Queue(
            key,
            label,
            description,
            scope_name,
            queryset,
            queryset.count() if count is None else count,
            queue_url(scope_name, key),
        )
        groups[group].append(queue)
        queues[(scope_name, key)] = queue

    def add_stages(group, key, label, description, queryset, counts, stages):
        stages = set(stages)
        add(
            group,
            key,
            label,
            description,
            queryset.filter(stage__in=stages),
            sum(counts.get(stage, 0) for stage in stages),
        )

    add(
        "mine",
        "active",
        "All active assignments",
        "Assigned manuscripts not in a final stage.",
        active,
        sum(n for stage, n in my_counts.items() if stage not in CLOSED_STAGES),
    )
    review_buckets = [
        (
            "awaiting-review",
            "Awaiting review start",
            "Assigned to you; Unassigned or Assigned article stage.",
            PRE_REVIEW_STAGES,
        ),
        (
            "under-review",
            "Under review",
            "Current article stage is Under Review.",
            {sub.STAGE_UNDER_REVIEW},
        ),
        (
            "revision",
            "Under revision",
            "Author revision stage.",
            {sub.STAGE_UNDER_REVISION},
        ),
        (
            "accepted",
            "Accepted",
            "Accepted articles still in the review workflow.",
            {sub.STAGE_ACCEPTED},
        ),
    ]
    covered = set(CLOSED_STAGES)
    for qkey, label, desc, stages in review_buckets:
        add_stages("mine", qkey, label, desc, mine, my_counts, stages)
        covered.update(stages)

    # Use the configured journal workflow, including plugin-specific stages.
    for element in elements:
        if element.element_name == "review":
            continue
        stages = set(element.stages) - covered - {sub.STAGE_UNSUBMITTED}
        if not stages:
            continue
        add_stages(
            "mine",
            "stage-%s" % element.pk,
            workflow_label(element),
            "Assigned manuscripts in this workflow stage.",
            mine,
            my_counts,
            stages,
        )
        covered.update(stages)
    remaining = set(my_counts) - covered
    if remaining:
        add_stages(
            "mine",
            "other-stage",
            "Other stages",
            "Assigned manuscripts outside configured stages.",
            mine,
            my_counts,
            remaining,
        )
    add_stages(
        "mine",
        "closed",
        "Closed manuscripts",
        "Published, rejected or archived; retained assignment history.",
        mine,
        my_counts,
        CLOSED_STAGES,
    )

    overdue_ids = overdue_article_ids(journal, timezone.now().date())
    add(
        "mine_attention",
        "overdue",
        "Articles with overdue reviews",
        "At least one outstanding review due today or earlier in the latest round.",
        mine.filter(pk__in=Subquery(overdue_ids)),
    )
    if can_oversee:
        drafts = articles.filter(
            pk__in=Subquery(pending_draft_article_ids(journal, editor_id=user_id))
        )
        add(
            "mine_attention",
            "decision-drafts",
            "Decision drafts addressed to me",
            "Pending drafts assigned to you as recipient, even without an EditorAssignment.",
            drafts,
        )
    else:
        drafts = mine.filter(
            pk__in=Subquery(
                pending_draft_article_ids(journal, section_editor_id=user_id)
            )
        )
        add(
            "mine_attention",
            "decision-drafts",
            "My pending decision drafts",
            "Drafts you submitted that have not received an editorial decision.",
            drafts,
        )

    if can_oversee:
        add_stages(
            "journal",
            "unassigned",
            "Unassigned",
            "Article stage is Unassigned (not an assignment count).",
            articles,
            journal_counts,
            {sub.STAGE_UNASSIGNED},
        )
        for element in elements:
            add_stages(
                "journal",
                "stage-%s" % element.pk,
                workflow_label(element),
                "All journal manuscripts in this configured workflow stage.",
                articles,
                journal_counts,
                element.stages,
            )
        # One distinct union of the configured stage queues for the Main
        # chart's "View all" link. It is not a new visibility grant.
        chart_stages = {sub.STAGE_UNASSIGNED}
        for element in elements:
            chart_stages.update(element.stages)
        chart_articles = articles.filter(stage__in=chart_stages)
        queues[("journal", "all-stages")] = Queue(
            "all-stages",
            "All configured stages",
            "Distinct manuscripts in the displayed journal workflow stages.",
            "journal",
            chart_articles,
            chart_articles.count(),
            queue_url("journal", "all-stages"),
        )
        add(
            "journal_attention",
            "overdue",
            "Articles with overdue reviews",
            "All journal manuscripts with at least one outstanding due review.",
            articles.filter(pk__in=Subquery(overdue_ids)),
        )
        add(
            "journal_attention",
            "decision-drafts",
            "Pending decision drafts",
            "Journal manuscripts with a draft awaiting an editorial decision.",
            articles.filter(pk__in=Subquery(pending_draft_article_ids(journal))),
        )

    return {
        "editorial_role_label": role_label,
        "can_oversee": can_oversee,
        "personal_queues": groups["mine"],
        "personal_attention": groups["mine_attention"],
        "journal_queues": groups["journal"],
        "journal_attention": groups["journal_attention"],
        "queues_by_key": queues,
        "workflow_elements": elements,
    }


def dashboard_context(request):
    role = active_editorial_role(request)
    if role is None:
        raise PermissionDenied("An active editorial role in this journal is required.")
    can_oversee = role == "editor-in-chief"
    role_label, assignment_type = EDITORIAL_ROLES[role]
    scope = request.GET.get("scope", "mine")
    key = request.GET.get("queue", "active" if scope == "mine" else "unassigned")
    if scope == "journal" and not can_oversee:
        raise PermissionDenied(
            "Journal workflow requires the active Editor-in-Chief role."
        )
    if scope not in ("mine", "journal"):
        raise Http404("Unknown dashboard scope.")

    workspace = build_editorial_queues(request)
    queues = workspace["queues_by_key"]
    elements = workspace["workflow_elements"]
    selected = queues.get((scope, key))
    if selected is None:
        raise Http404("Unknown dashboard queue.")
    selected.selected = True
    workspace["selected_scope"] = scope
    # Keep the original workflow tools reachable without a duplicate menu.
    # Only expose routes previously available to the same active role.
    element = None
    route = None
    if scope == "journal":
        if key == "unassigned":
            route = "review_unassigned"
        else:
            element = next(
                (item for item in elements if key == "stage-%s" % item.pk), None
            )
    elif key in {
        "awaiting-review",
        "under-review",
        "revision",
        "accepted",
        "overdue",
        "decision-drafts",
    }:
        element = next(
            (item for item in elements if item.element_name == "review"), None
        )
    elif key.startswith("stage-"):
        element = next((item for item in elements if key == "stage-%s" % item.pk), None)
    if element and (can_oversee or element.element_name in {"review", "copyediting"}):
        route = element.handshake_url
    if route:
        try:
            selected.tools_url = reverse(route)
        except NoReverseMatch:
            pass

    page = Paginator(
        selected.queryset.order_by(F("date_submitted").desc(nulls_last=True), "-pk"),
        PAGE_SIZE,
    ).get_page(request.GET.get("page"))
    rows = [
        {
            "article": article,
            "action_url": action_url(article, elements, selected, role),
        }
        for article in page.object_list
    ]
    return {
        **workspace,
        "editorial_sidebar_data": workspace,
        "selected_queue": selected,
        "article_rows": rows,
        "page_obj": page,
        "previous_page_url": queue_url(scope, key, page.previous_page_number())
        if page.has_previous()
        else None,
        "next_page_url": queue_url(scope, key, page.next_page_number())
        if page.has_next()
        else None,
    }
