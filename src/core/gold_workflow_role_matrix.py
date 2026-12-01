"""Draft stage configuration. No existing workflow or membership checks are changed."""

from collections import defaultdict

from django.core.exceptions import PermissionDenied
from django.db import transaction
from django.shortcuts import redirect, render
from django.views.decorators.csrf import csrf_protect
from django.views.decorators.http import require_http_methods

from core.models import (
    AccountRole,
    Role,
    JournalRolePermission,
    JournalRolePermissionChange,
)
from core.gold_role_policy import (
    STAGES,
    STAGE_LABELS,
    STAGE_CODES,
    ROLE_PROFILES,
    PROTECTED,
    CONFIGURED,
    DELEGATE_CODE,
    ceiling,
)
from journal.models import Journal
from press.models import Press


def codes(journal, role):
    return set(
        JournalRolePermission.objects.filter(
            journal=journal,
            role=role,
        ).values_list("code", flat=True)
    )


def authority(request):
    """Staff is virtual Press authority; never derive it from a journal role."""
    user = getattr(request, "user", None)
    journal = getattr(request, "journal", None)
    if not (
        user
        and user.is_authenticated
        and user.is_active
        and journal
        and journal.pk
        and Journal.objects.filter(pk=journal.pk).exists()
    ):
        raise PermissionDenied("An active journal context is required.")
    if user.is_staff:
        # Janeway's Press.journals() covers all journals in this installation.
        # Fail closed if this installation ever has multiple presses.
        press = getattr(request, "press", None)
        if press and list(Press.objects.values_list("pk", flat=True)[:2]) == [press.pk]:
            return "journal-staff", None, STAGE_CODES
        raise PermissionDenied("Unverified Press scope.")
    slug = getattr(request, "active_role_slug", None)
    if slug not in ("journal-manager", "editor-in-chief"):
        raise PermissionDenied("An active authorized management role is required.")
    matches = list(
        AccountRole.objects.filter(
            user=user,
            journal=journal,
            role__slug=slug,
        ).select_related("role")[:2]
    )
    if len(matches) != 1 or Role.objects.filter(slug=slug).count() != 1:
        raise PermissionDenied("Missing or ambiguous role membership.")
    role = matches[0].role
    if slug == "journal-manager":
        return slug, role, STAGE_CODES
    current = codes(journal, role)
    if not {CONFIGURED, DELEGATE_CODE} <= current or (current & STAGE_CODES) - ceiling(
        slug
    ):
        raise PermissionDenied("No saved matrix delegation.")
    return slug, role, current & STAGE_CODES


def available(request):
    try:
        authority(request)
    except PermissionDenied:
        return False
    return True


def editable_codes(actor_slug, actor_stages, target_slug):
    if target_slug in PROTECTED or target_slug == actor_slug:
        return frozenset()
    return ceiling(target_slug) & actor_stages


@transaction.atomic
def save_stage_assignment(request, target_id, stages, delegation=None):
    journal = getattr(request, "journal", None)
    if not journal or not journal.pk:
        raise PermissionDenied("Journal required.")
    journal = Journal.objects.select_for_update().get(pk=journal.pk)
    actor_slug, _, actor_stages = authority(request)
    target = Role.objects.filter(pk=target_id).first()
    if target is None or Role.objects.filter(slug=target.slug).count() != 1:
        raise PermissionDenied("Unknown or ambiguous role.")
    editable = editable_codes(actor_slug, actor_stages, target.slug)
    if not editable:
        raise PermissionDenied("Protected or unconfigurable role.")
    if (
        not isinstance(stages, (list, tuple))
        or any(not isinstance(s, str) or s not in STAGES for s in stages)
        or len(stages) != len(set(stages))
    ):
        raise PermissionDenied("Invalid stages.")
    requested = {"workflow." + s for s in stages}
    if not requested <= editable:
        raise PermissionDenied("A stage is outside the current authority.")
    current = codes(journal, target)
    if (current & STAGE_CODES) - ceiling(target.slug):
        raise PermissionDenied("Existing stage conflict requires audit.")
    # A partial delegated editor must not implicitly grant its uneditable stages.
    desired = (current - editable) | requested | {CONFIGURED}
    if delegation is not None:
        if (
            actor_slug not in ("journal-staff", "journal-manager")
            or target.slug != "editor-in-chief"
            or type(delegation) is not bool
        ):
            raise PermissionDenied(
                "Only higher management may delegate matrix configuration."
            )
        if delegation:
            desired.add(DELEGATE_CODE)
        else:
            desired.discard(DELEGATE_CODE)
    added, removed = desired - current, current - desired
    if removed:
        JournalRolePermission.objects.filter(
            journal=journal, role=target, code__in=removed
        ).delete()
    if added:
        JournalRolePermission.objects.bulk_create(
            [
                JournalRolePermission(journal=journal, role=target, code=code)
                for code in sorted(added)
            ]
        )
    if added or removed:
        JournalRolePermissionChange.objects.create(
            journal=journal,
            role=target,
            actor=request.user,
            role_slug=target.slug,
            actor_role=actor_slug,
            added=sorted(added),
            removed=sorted(removed),
        )


def matrix_context(request):
    actor_slug, _, actor_stages = authority(request)
    journal = request.journal
    by_slug = defaultdict(list)
    for role in Role.objects.all():
        by_slug[role.slug].append(role)
    grants = defaultdict(set)
    for role_id, code in JournalRolePermission.objects.filter(
        journal=journal
    ).values_list("role_id", "code"):
        grants[role_id].add(code)
    rows = []
    for slug, (name, level, scope, _) in ROLE_PROFILES.items():
        matches = by_slug[slug]
        role = matches[0] if len(matches) == 1 and slug != "journal-staff" else None
        current = grants[role.pk] if role else set()
        configured = CONFIGURED in current
        conflict = (
            len(matches) > 1
            or (slug == "journal-staff" and bool(matches))
            or bool((current & STAGE_CODES) - ceiling(slug))
        )
        editable = (
            editable_codes(actor_slug, actor_stages, slug)
            if role and not conflict
            else frozenset()
        )
        fixed = slug in PROTECTED
        # Display proposed defaults only for rows not configured. They are not effective grants.
        displayed = current & STAGE_CODES if configured and not fixed else ceiling(slug)
        if not configured and actor_slug == "editor-in-chief" and not fixed:
            displayed = (
                editable  # Never imply a delegated editor can save other stages.
            )
        rows.append(
            {
                "slug": slug,
                "name": name,
                "level": level,
                "scope": scope,
                "role": role,
                "conflict": conflict,
                "registered": bool(role) or slug == "journal-staff",
                "configured": configured or fixed,
                "fixed": fixed,
                "can_edit": bool(editable),
                "can_delegate": bool(
                    editable
                    and slug == "editor-in-chief"
                    and actor_slug in ("journal-staff", "journal-manager")
                ),
                "delegated": DELEGATE_CODE in current,
                "stages": [
                    {
                        "slug": stage,
                        "label": label,
                        "allowed": "workflow." + stage in ceiling(slug),
                        "checked": "workflow." + stage in displayed,
                        "editable": "workflow." + stage in editable,
                    }
                    for stage, label in zip(STAGES, STAGE_LABELS)
                ],
            }
        )
    return {"rows": rows, "stage_labels": STAGE_LABELS, "actor_slug": actor_slug}


@csrf_protect
@require_http_methods(["GET", "POST"])
def workflow_role_matrix(request):
    authority(request)
    if request.method == "POST":
        try:
            if len(request.POST.getlist("role_id")) != 1:
                raise ValueError
            target_id = int(request.POST["role_id"])
        except (ValueError, TypeError):
            raise PermissionDenied("Invalid role.")
        delegation = request.POST.getlist("delegation")
        if delegation not in ([], ["yes"], ["no"]):
            raise PermissionDenied("Invalid delegation.")
        save_stage_assignment(
            request,
            target_id,
            request.POST.getlist("stages"),
            None if not delegation else delegation == ["yes"],
        )
        return redirect("core_manager_role_workflow")
    return render(
        request, "admin/core/manager/roles/workflow.html", matrix_context(request)
    )
