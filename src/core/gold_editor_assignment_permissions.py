"""Journal- and stage-scoped editorial assignment actions.

The existing assignment record, eligibility checker, email forms and events
remain authoritative. Granting a capability never aliases the active role to
an installed senior editor role. Automatic system assignment is unchanged.
"""

from functools import wraps

from django.core.exceptions import PermissionDenied
from django.db import transaction
from django.shortcuts import get_object_or_404, render
from django.urls import reverse
from django.views.decorators.csrf import csrf_protect
from django.views.decorators.http import require_http_methods

from core import gold_operation_permissions as ops
from core.gold_workflow_operations import (
    article_scope_allows,
    selected_membership,
    stage_group,
)
from core.models import AccountRole
from core.editorial_roles import SENIOR_EDITOR_SLUGS
from journal.models import Journal
from review.models import EditorAssignment
from security.logic import can_see_pii
from submission import models as sub


def matrix_controls_editor_actions(request, article):
    if request.user.is_staff:
        return False
    role = selected_membership(request)
    if role is None:
        return bool(getattr(getattr(request, "active_role", None), "journal_id", None))
    if role.journal_id is not None or role.slug == "editorial-board-member":
        return True
    group = stage_group(article)
    if group not in ops.EDITOR_ASSIGNMENT_GROUPS:
        return False
    if role.slug == "journal-manager":
        return True
    return not ops.legacy_editor_actions(request.journal, role, group)


def no_editorial_conflict(article, account):
    is_author = (
        article.owner_id == account.pk
        or article.author_accounts.filter(pk=account.pk).exists()
    )
    return not is_author or article.editor_override(account)


def editor_action_allowed(request, article, action):
    if action not in ops.EDITOR_ASSIGNMENT_ACTIONS:
        return False
    user = getattr(request, "user", None)
    journal = getattr(request, "journal", None)
    if (
        not user
        or not user.is_authenticated
        or not user.is_active
        or not journal
        or article.journal_id != journal.pk
    ):
        return False
    if user.is_staff:
        return True
    role = selected_membership(request)
    if role is None or not article_scope_allows(request, article):
        return False
    if matrix_controls_editor_actions(request, article):
        group = stage_group(article)
        return (
            group in ops.EDITOR_ASSIGNMENT_GROUPS
            and ops.can_operation(request, group + "." + action)
            and can_see_pii(request, article)
            and no_editorial_conflict(article, user)
        )
    # Unconfigured native authority remains the real selected senior role.
    return role.slug in SENIOR_EDITOR_SLUGS and user.has_senior_editor_role(request)


def editor_action_access(action, *, write_only=False):
    if action not in ops.EDITOR_ASSIGNMENT_ACTIONS:
        raise ValueError("Unknown editorial assignment action.")

    def decorator(view):
        @wraps(view)
        @csrf_protect
        @require_http_methods(["POST"] if write_only else ["GET", "HEAD", "POST"])
        @transaction.atomic
        def checked(request, article_id, *args, **kwargs):
            if (
                not getattr(request, "journal", None)
                or not request.user.is_authenticated
                or not request.user.is_active
            ):
                raise PermissionDenied
            qs = sub.Article.objects.filter(journal=request.journal)
            if request.method == "POST":
                # Same lock order as grant changes and the metadata form.
                Journal.objects.select_for_update().get(pk=request.journal.pk)
                qs = qs.select_for_update()
            article = get_object_or_404(qs, pk=article_id)
            if not editor_action_allowed(request, article, action):
                raise PermissionDenied(
                    "The active role cannot perform this editorial assignment action."
                )
            return view(request, article_id, *args, **kwargs)

        return checked

    return decorator


def assignment_return(request, article):
    if matrix_controls_editor_actions(request, article):
        return reverse(
            "core_gold_editor_assignments", kwargs={"article_id": article.pk}
        )
    return reverse("review_unassigned_article", kwargs={"article_id": article.pk})


def candidate_accounts(journal, article):
    already = EditorAssignment.objects.filter(article=article).values_list(
        "editor_id", flat=True
    )
    memberships = (
        AccountRole.objects.filter(
            journal=journal,
            role__journal__isnull=True,
            user__is_active=True,
            role__slug__in=(*SENIOR_EDITOR_SLUGS, "section-editor"),
        )
        .exclude(user_id__in=already)
        .select_related("user", "role")
    )
    rows = {}
    for membership in memberships:
        slug = (
            "editor-in-chief"
            if membership.role.slug in SENIOR_EDITOR_SLUGS
            else "section-editor"
        )
        # One choice per actual enrolled role even if legacy senior aliases coexist.
        if no_editorial_conflict(article, membership.user):
            rows[membership.user_id, slug] = {
                "account": membership.user,
                "slug": slug,
                "label": "Editor-in-Chief"
                if slug == "editor-in-chief"
                else "Section Editor",
            }
    return list(rows.values())


@require_http_methods(["GET", "HEAD"])
def assignment_panel(request, article_id):
    if not getattr(request, "journal", None):
        raise PermissionDenied
    article = get_object_or_404(sub.Article, pk=article_id, journal=request.journal)
    group = stage_group(article)
    if group not in ops.EDITOR_ASSIGNMENT_GROUPS:
        raise PermissionDenied(
            "Editorial assignments are not integrated for this stage."
        )
    flags = {
        action: editor_action_allowed(request, article, action)
        for action in ops.EDITOR_ASSIGNMENT_ACTIONS
    }
    if not any(flags.values()):
        raise PermissionDenied("No editor assignment operation is permitted.")
    return render(
        request,
        "admin/core/manager/roles/editor_assignments.html",
        {
            "article": article,
            "queue_url": reverse("core_gold_workflow_queue", kwargs={"stage": group})
            if ops.can_operation(request, group + ".view")
            else reverse(
                "review_unassigned" if group == "workflow_submission" else "review_home"
            ),
            "assignments": EditorAssignment.objects.filter(
                article=article
            ).select_related("editor"),
            "candidates": candidate_accounts(request.journal, article)
            if flags["assign_editor"]
            else [],
            "allowed": flags,
        },
    )
