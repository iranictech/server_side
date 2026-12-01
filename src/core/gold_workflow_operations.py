"""Explicit, journal-scoped workflow functions for the unified permission matrix.

A stage cell summarizes only the registered actions. It is never an alias for
an installed editorial role, nor does it grant every URL in a workflow app.
Existing stage drafts and unrelated native endpoints are not activated here.
"""

from functools import wraps

from django.core.exceptions import PermissionDenied
from django.core.paginator import Paginator
from django.db import transaction
from django.shortcuts import get_object_or_404, render
from django.urls import reverse
from django.views.decorators.csrf import csrf_protect
from django.views.decorators.http import require_http_methods

from core import gold_operation_permissions as ops
from core.models import AccountRole
from journal.models import Journal
from security.logic import can_see_pii
from submission import models as sub

STAGES = {
    "workflow_submission": (sub.STAGE_UNASSIGNED,),
    "workflow_review": (
        sub.STAGE_ASSIGNED,
        sub.STAGE_UNDER_REVIEW,
        sub.STAGE_UNDER_REVISION,
        sub.STAGE_ACCEPTED,
    ),
    "workflow_copyediting": (
        sub.STAGE_EDITOR_COPYEDITING,
        sub.STAGE_AUTHOR_COPYEDITING,
        sub.STAGE_FINAL_COPYEDITING,
    ),
    "workflow_production": (
        sub.STAGE_TYPESETTING,
        sub.STAGE_TYPESETTING_PLUGIN,
        sub.STAGE_PROOFING,
        sub.STAGE_READY_FOR_PUBLICATION,
    ),
}


def stage_group(article):
    return next(
        (key for key, stages in STAGES.items() if article.stage in stages), None
    )


def stage_links(request):
    return [
        {
            "label": label,
            "url": reverse("core_gold_workflow_queue", kwargs={"stage": group}),
        }
        for group, label in ops.STAGE_GROUPS.items()
        if ops.can_operation(request, group + ".view")
    ]


@require_http_methods(["GET", "HEAD"])
def journal_queue(request, stage):
    if stage not in STAGES:
        raise PermissionDenied("Unknown workflow stage.")
    ops.require_operation(request, stage + ".view")
    articles = sub.Article.objects.filter(
        journal=request.journal,
        stage__in=STAGES[stage],
    ).order_by("-pk")
    role = selected_membership(request)
    if role and role.slug == "section-editor" and not request.user.is_staff:
        articles = articles.filter(
            editorassignment__editor=request.user,
            editorassignment__editor_type="section-editor",
        ).distinct()
    page = Paginator(articles, 25).get_page(request.GET.get("page"))
    # This is a link to the real native assignment actions, not authorization.
    from core.gold_editor_assignment_permissions import editor_action_allowed

    for article in page:
        article.gold_editor_actions = stage in ops.EDITOR_ASSIGNMENT_GROUPS and any(
            editor_action_allowed(request, article, action)
            for action in ops.EDITOR_ASSIGNMENT_ACTIONS
        )
    return render(
        request,
        "admin/core/manager/roles/workflow_queue.html",
        {
            "stage_label": ops.STAGE_GROUPS[stage],
            "stage_links": stage_links(request),
            "page": page,
            "may_edit_metadata": ops.can_operation(request, stage + ".edit_metadata"),
        },
    )


def selected_membership(request):
    journal = getattr(request, "journal", None)
    slug = getattr(request, "active_role_slug", None)
    if (
        not journal
        or not slug
        or not request.user.is_authenticated
        or not request.user.is_active
    ):
        return None
    membership = list(
        AccountRole.objects.filter(
            journal=journal,
            user=request.user,
            role__slug=slug,
        ).select_related("role")[:2]
    )
    if len(membership) != 1 or membership[0].role.journal_id not in (None, journal.pk):
        return None
    return membership[0].role


def article_scope_allows(request, article):
    """Keep assigned-manuscript scope independent of operation grants."""
    if (
        not getattr(request, "journal", None)
        or article.journal_id != request.journal.pk
    ):
        return False
    if request.user.is_staff:
        return True
    role = selected_membership(request)
    if role is None:
        return False
    if role.slug == "section-editor":
        return article.editorassignment_set.filter(
            editor=request.user, editor_type="section-editor"
        ).exists()
    return True


def matrix_controls_metadata(request, article):
    """Preserve unconfigured native editorial access; custom roles never inherit it."""
    role = selected_membership(request)
    group = stage_group(article)
    if role is None:
        return False
    if role.journal_id is not None:
        return True
    if group and ops.marker(group) in ops.explicit_codes(request.journal, role):
        return True
    return role.slug in ("journal-manager", "editorial-board-member")


def require_matrix_metadata(request, article):
    if not article_scope_allows(request, article):
        raise PermissionDenied(
            "This article is outside the active role's assignment scope."
        )
    group = stage_group(article)
    if group is None:
        raise PermissionDenied(
            "This article is outside the integrated active workflow."
        )
    ops.require_operation(request, group + ".edit_metadata")
    # An explicit journal-wide editorial grant is not a conflict-of-interest
    # override, and never authorizes editing one's own article in another role.
    if not can_see_pii(request, article):
        raise PermissionDenied(
            "The existing anonymisation policy protects this metadata form."
        )
    if (
        article.owner_id == request.user.pk
        or article.author_accounts.filter(pk=request.user.pk).exists()
    ):
        if not article.editor_override(request.user):
            raise PermissionDenied("Editorial conflict of interest.")


def metadata_access(legacy_decorator):
    """Wrap precisely the native editorial metadata form, not all article actions."""

    def decorator(view):
        legacy_view = legacy_decorator(view)

        @wraps(view)
        @csrf_protect
        @require_http_methods(["GET", "POST", "HEAD"])
        @transaction.atomic
        def checked(request, article_id, *args, **kwargs):
            if not request.user.is_authenticated or not request.user.is_active:
                raise PermissionDenied
            if not getattr(request, "journal", None):
                raise PermissionDenied("A journal is required.")
            # Prevent a stage change between permission check and POST mutation.
            articles = sub.Article.objects.filter(journal=request.journal)
            if request.method == "POST":
                Journal.objects.select_for_update().get(pk=request.journal.pk)
                articles = articles.select_for_update()
            article = get_object_or_404(articles, pk=article_id)
            role = selected_membership(request)
            group = stage_group(article)
            if request.user.is_staff:
                return legacy_view(request, article_id=article_id, *args, **kwargs)
            if (
                getattr(getattr(request, "active_role", None), "journal_id", None)
                is not None
                and role is None
            ):
                raise PermissionDenied("No valid custom role membership.")
            if matrix_controls_metadata(request, article):
                # Preserve installed Manager access to other native stages.
                if role and role.slug == "journal-manager" and group is None:
                    return legacy_view(request, article_id=article_id, *args, **kwargs)
                require_matrix_metadata(request, article)
                return view(request, article_id, *args, **kwargs)
            # Legacy fallback is limited to the selected native editorial
            # membership. A second role on the account must not bypass a
            # revoked/custom policy while an unrelated active role is selected.
            if role is None or role.slug not in (
                "editor",
                "editor-in-chief",
                "section-editor",
                "production",
            ):
                raise PermissionDenied(
                    "Select a role authorized for the editorial metadata form."
                )
            return legacy_view(request, article_id=article_id, *args, **kwargs)

        return checked

    return decorator
