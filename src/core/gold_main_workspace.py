"""Main workspace presentation. Reuses authorized queues and existing action URLs.

No mutations, change of role, or workflow transitions occur here.
"""

from urllib.parse import urlencode

from django.core.exceptions import PermissionDenied
from django.core.paginator import Paginator
from django.db.models import F, Q, Subquery
from django.http import Http404
from django.urls import NoReverseMatch, reverse

from core import editorial_dashboard as ed
from copyediting import models as ce
from production import models as prod
from proofing import logic as proof_logic, models as proof
from review import models as rev
from submission import models as sub
from typesetting import models as ts

ROLES = {
    "author": "Author",
    "reviewer": "Reviewer",
    "copyeditor": "Copyeditor",
    "typesetter": "Typesetter",
    "proofreader": "Proofreader",
}
COLORS = ("#526f93", "#7d9dbc", "#adc0d5", "#567c83", "#b19b7c", "#7c86a1", "#a1a9b1")
SORT = {"id": "pk", "title": "title", "stage": "stage", "date": "last_modified"}


def active_personal_role(request):
    slug = getattr(request, "active_role_slug", None)
    # Do not replace a Press staff, administrative, or custom workspace.
    user = request.user
    if (
        slug in ROLES
        and request.journal
        and user.is_authenticated
        and user.is_active
        and not user.is_staff
        and user.has_active_role(request, slug, staff_override=False)
    ):
        return slug
    return None


def url(params):
    return reverse("core_dashboard") + ("?" + urlencode(params) if params else "")


def route(name, **kwargs):
    try:
        return reverse(name, kwargs=kwargs or None)
    except NoReverseMatch:
        return None


def make_queue(key, label, queryset, description="", tools_url=None):
    return ed.Queue(
        key,
        label,
        description or "Manuscripts matching this queue.",
        "mine",
        queryset,
        queryset.count(),
        url({"work": key}),
        tools_url=tools_url,
    )


def personal_context(request, slug):
    if slug not in ROLES or slug != active_personal_role(request):
        raise PermissionDenied("Select an enrolled personal role.")
    journal, user = request.journal, request.user
    articles = sub.Article.objects.filter(journal=journal)
    elements = ed.article_workflow_elements(journal)
    configured = {e.element_name for e in elements}
    queues = []
    # A task queue counts distinct manuscripts, not assignment instances.
    # Retain the native task list as the action destination.
    sources = {}

    def add(key, label, queryset, desc="", tool=None, action=None):
        queues.append(
            make_queue(key, label, queryset, desc, route(tool) if tool else None)
        )
        sources[key] = action

    def task(key, label, tasks, field, tool, direct=None, kw=None):
        ids = tasks.order_by().values(field)
        qs = articles.filter(pk__in=Subquery(ids))

        def action(article):
            if direct:
                task_id = (
                    tasks.filter(**{field: article.pk})
                    .order_by("-pk")
                    .values_list("pk", flat=True)
                    .first()
                )
                if task_id:
                    link = route(direct, **{kw: task_id})
                    if link:
                        return link, "Open"
            return route(tool), "Requests"

        add(
            key,
            label,
            qs,
            "Distinct manuscripts assigned to you in this task state.",
            tool,
            action,
        )

    if slug == "author":
        owned = articles.filter(owner=user, stage=sub.STAGE_UNSUBMITTED)
        submitted = (
            articles.filter(frozenauthor__author=user)
            .exclude(stage=sub.STAGE_UNSUBMITTED)
            .distinct()
        )
        add(
            "incomplete",
            "Incomplete Articles",
            owned,
            "Your own unfinished submissions.",
            action=lambda a: (a.step_to_url(), "Continue"),
        )
        add(
            "active",
            "Active Articles",
            submitted.exclude(stage=sub.STAGE_PUBLISHED),
            "Submitted articles on which you are recorded as an author.",
            action=lambda a: (
                route("core_dashboard_article", article_id=a.pk),
                "View status",
            ),
        )
        add(
            "published",
            "Published Articles",
            submitted.filter(stage=sub.STAGE_PUBLISHED),
            action=lambda a: (a.url, "View live"),
        )
    elif slug == "reviewer":
        tasks = rev.ReviewAssignment.objects.filter(
            reviewer=user, article__journal=journal
        )
        tasks = tasks.filter(date_declined__isnull=True).exclude(decision="withdrawn")
        active = tasks.filter(is_complete=False, article__stage=sub.STAGE_UNDER_REVIEW)
        task(
            "new",
            "New Review Requests",
            active.filter(date_accepted__isnull=True),
            "article_id",
            "review_requests",
        )
        task(
            "active",
            "Accepted Reviews",
            active.filter(date_accepted__isnull=False),
            "article_id",
            "review_requests",
            "do_review",
            "assignment_id",
        )
        task(
            "completed",
            "Completed Reviews",
            tasks.filter(is_complete=True),
            "article_id",
            "review_requests",
        )
    elif slug == "copyeditor" and "copyediting" in configured:
        tasks = ce.CopyeditAssignment.active_objects.filter(
            copyeditor=user, article__journal=journal
        )
        task(
            "new",
            "Awaiting acceptance",
            tasks.filter(decision__isnull=True),
            "article_id",
            "copyedit_requests",
        )
        task(
            "active",
            "In Progress",
            tasks.filter(
                decision="accept",
                copyedit_reopened__isnull=True,
                copyeditor_completed__isnull=True,
            ),
            "article_id",
            "copyedit_requests",
            "do_copyedit",
            "copyedit_id",
        )
        reopened = tasks.filter(
            copyeditor_completed__isnull=False,
            copyedit_reopened__isnull=False,
            copyedit_reopened_complete__isnull=True,
            copyedit_accepted__isnull=True,
        )
        task(
            "reopened",
            "Reopened Requests",
            reopened,
            "article_id",
            "copyedit_requests",
            "do_copyedit",
            "copyedit_id",
        )
        completed = tasks.filter(
            Q(decision="accept", copyedit_accepted__isnull=False)
            | Q(copyeditor_completed__isnull=False)
        ).exclude(pk__in=Subquery(reopened.order_by().values("pk")))
        task("completed", "Completed", completed, "article_id", "copyedit_requests")
    elif slug == "typesetter":
        if "typesetting" in configured:
            tasks = ts.TypesettingAssignment.active_objects.filter(
                typesetter=user, round__article__journal=journal
            )
            active = tasks.filter(completed__isnull=True, cancelled__isnull=True)
            task(
                "ts-active",
                "Typesetting assignments",
                active,
                "round__article_id",
                "typesetting_assignments",
                "typesetting_assignment",
                "assignment_id",
            )
            task(
                "ts-past",
                "Past typesetting assignments",
                tasks.filter(Q(completed__isnull=False) | Q(cancelled__isnull=False)),
                "round__article_id",
                "typesetting_assignments",
            )
        if "production" in configured:
            tasks = prod.TypesetTask.active_objects.filter(
                typesetter=user, assignment__article__journal=journal
            )
            task(
                "new",
                "Production Requests",
                tasks.filter(accepted__isnull=True, completed__isnull=True),
                "assignment__article_id",
                "typesetter_requests",
            )
            task(
                "active",
                "In Progress",
                tasks.filter(accepted__isnull=False, completed__isnull=True),
                "assignment__article_id",
                "typesetter_requests",
                "do_typeset_task",
                "typeset_id",
            )
            task(
                "completed",
                "Completed Production",
                tasks.filter(accepted__isnull=False, completed__isnull=False),
                "assignment__article_id",
                "typesetter_requests",
            )
        if "proofing" in configured:
            for key, label, tasks in zip(
                ("correction-new", "correction-active", "correction-completed"),
                ("New Corrections", "Active Corrections", "Completed Corrections"),
                proof_logic.get_typesetting_tasks(request),
            ):
                task(
                    key,
                    label,
                    tasks,
                    "proofing_task__round__assignment__article_id",
                    "proofing_correction_requests",
                )
    elif slug == "proofreader":
        if "proofing" in configured:
            for key, label, tasks in zip(
                ("new", "active", "completed"),
                ("Proofreading Requests", "In Progress", "Completed"),
                proof_logic.get_tasks(request),
            ):
                task(
                    key,
                    label,
                    tasks,
                    "round__assignment__article_id",
                    "proofing_requests",
                    "do_proofing" if key == "active" else None,
                    "proofing_task_id",
                )
        if "typesetting" in configured:
            tasks = ts.GalleyProofing.active_objects.filter(
                proofreader=user, round__article__journal=journal
            )
            task(
                "galley-active",
                "Galley Proofreading",
                tasks.filter(completed__isnull=True),
                "round__article_id",
                "typesetting_proofreading_assignments",
                "typesetting_proofreading_assignment",
                "assignment_id",
            )
            task(
                "galley-completed",
                "Completed Galley Proofreading",
                tasks.filter(completed__isnull=False),
                "round__article_id",
                "typesetting_proofreading_assignments",
            )

    # Author may also be explicitly assigned proofreading; preserve existing links.
    if slug == "author" and "typesetting" in configured:
        tasks = ts.GalleyProofing.active_objects.filter(
            proofreader=user, round__article__journal=journal
        )
        task(
            "author-proof",
            "Galley Proofreading",
            tasks.filter(completed__isnull=True),
            "round__article_id",
            "typesetting_proofreading_assignments",
        )
    if slug == "author" and "proofing" in configured:
        new, active, complete = proof_logic.get_tasks(request)
        task(
            "author-proof-legacy",
            "Proofreading",
            new | active,
            "round__assignment__article_id",
            "proofing_requests",
        )

    if not queues:
        add(
            "active",
            "My assignments",
            articles.none(),
            "No configured workflow tasks for this active role.",
        )
    key = request.GET.get("work", queues[0].key)
    selected = next((q for q in queues if q.key == key), None)
    if selected is None:
        raise Http404("Unknown queue for this active role.")
    selected.selected = True
    return {
        "main_workspace": True,
        "editorial_role_label": ROLES[slug],
        "personal_queues": queues,
        "personal_attention": [],
        "journal_queues": [],
        "journal_attention": [],
        "selected_queue": selected,
        "can_oversee": False,
        "workspace_label": "My Submissions" if slug == "author" else "My Assignments",
        "show_author": slug == "author",
        "task_role": True,
        "show_submit": slug == "author",
        "workflow_elements": elements,
        "additional_plugin_elements": [
            element
            for element in journal.workflow_plugin_elements
            if element.element_name
            not in {"typesetting", "production", "proofing", "copyediting"}
        ],
        **present(request, selected, {"work": key}, sources[key], slug),
    }


def chart_context(context):
    # Existing queues can overlap in unusual custom workflow definitions.
    # Use distinct journal stage membership for donut; if overlap exists don't
    # pretend it is a partition. Bars continue showing their exact queue counts.
    queues = context["journal_queues"]
    total = sum(q.count for q in queues)
    max_count = max((q.count for q in queues), default=0)
    seen = set()
    overlap = False
    elements = {f"stage-{e.pk}": set(e.stages) for e in context["workflow_elements"]}
    for q in queues:
        stages = (
            {sub.STAGE_UNASSIGNED}
            if q.key == "unassigned"
            else elements.get(q.key, set())
        )
        overlap |= bool(seen & stages)
        seen.update(stages)
    bars, segments, cumulative = [], [], 0
    for index, queue in enumerate(queues):
        color = COLORS[index % len(COLORS)]
        bars.append(
            {
                "queue": queue,
                "color": color,
                "width": round(100 * queue.count / max_count) if max_count else 0,
            }
        )
        if total and queue.count:
            start = cumulative * 100 / total
            cumulative += queue.count
            end = cumulative * 100 / total
            segments.append(f"{color} {start:.4f}% {end:.4f}%")
    aggregate = context["queues_by_key"].get(("journal", "all-stages"))
    return {
        "workflow_bars": bars,
        "workflow_total": aggregate.count if aggregate else total,
        "workflow_all_url": aggregate.url if aggregate else None,
        "workflow_gradient": "conic-gradient(" + ", ".join(segments) + ")"
        if segments and not overlap
        else "#e9edf2",
        "workflow_overlap": overlap,
    }


def editorial_context(request):
    context = ed.dashboard_context(request)
    selected = context["selected_queue"]
    slug = ed.active_editorial_role(request)

    def action(article):
        return ed.action_url(
            article, context["workflow_elements"], selected, slug
        ), "Open"

    context.update(
        present(
            request,
            selected,
            {"scope": selected.scope, "queue": selected.key},
            action,
            slug,
        )
    )
    context.update(chart_context(context))
    context.update(
        main_workspace=True,
        workspace_label="My Assignments",
        show_author=True,
        show_search=True,
        show_kanban=slug == "editor-in-chief",
    )
    return context


def present(request, selected, params, action, slug):
    """Only search/sort/paginate the already authorized queryset."""
    q = request.GET.get("q", "").strip()[:100]
    qs = selected.queryset
    if q:
        condition = Q(title__icontains=q)
        if q.isascii() and q.isdigit() and len(q) <= 9:
            condition |= Q(pk=int(q))
        qs = qs.filter(condition)
    sort = request.GET.get("sort", "date")
    sort = sort if sort in SORT else "date"
    direction = request.GET.get("direction", "desc")
    direction = direction if direction in ("asc", "desc") else "desc"
    field = F(SORT[sort])
    qs = qs.order_by(
        field.asc(nulls_last=True)
        if direction == "asc"
        else field.desc(nulls_last=True),
        "pk" if direction == "asc" else "-pk",
    )
    try:
        size = int(request.GET.get("size", 10))
    except (ValueError, TypeError):
        size = 10
    size = size if size in (5, 10, 25) else 10
    page = Paginator(qs, size).get_page(request.GET.get("page"))
    rows = []
    for article in page.object_list:
        action_url, action_label = action(article) if action else (None, "")
        author = ""
        if slug in ("editor-in-chief", "section-editor", "author"):
            from security.logic import can_see_pii

            if (slug != "section-editor" or can_see_pii(request, article)) and (
                slug != "author"
                or article.user_is_author(request.user)
                or article.owner_id == request.user.pk
            ):
                author = article.author_list()
        rows.append(
            {
                "article": article,
                "action_url": action_url,
                "action_label": action_label,
                "author": author,
            }
        )
    filters = {**params, "q": q, "sort": sort, "direction": direction, "size": size}
    columns = []
    for key, label in (
        ("id", "Manuscript ID"),
        ("title", "Article title"),
        ("stage", "Stage / status"),
        ("date", "Updated"),
    ):
        columns.append(
            {
                "key": key,
                "label": label,
                "selected": sort == key,
                "direction": direction if sort == key else "",
                "url": url(
                    {
                        **filters,
                        "sort": key,
                        "direction": "asc"
                        if sort != key or direction == "desc"
                        else "desc",
                    }
                ),
            }
        )
    return {
        "article_rows": rows,
        "page_obj": page,
        "columns": columns,
        "search_query": q,
        "query_params": list(params.items()),
        "sort_key": sort,
        "sort_direction": direction,
        "page_size": size,
        "clear_search_url": url({**params, "size": size}),
        "previous_page_url": url({**filters, "page": page.previous_page_number()})
        if page.has_previous()
        else None,
        "next_page_url": url({**filters, "page": page.next_page_number()})
        if page.has_next()
        else None,
    }
