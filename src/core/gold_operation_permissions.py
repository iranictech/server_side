"""Enforced operation catalogue for installed and journal-owned roles."""

from django.core.exceptions import PermissionDenied
from django.db import transaction
from django.http import HttpResponse, HttpResponseBadRequest
from django.shortcuts import redirect, render, get_object_or_404
from django.views.decorators.csrf import csrf_protect
from django.views.decorators.http import require_http_methods

from core.gold_workflow_role_matrix import authority
from core.gold_role_policy import ROLE_PROFILES
from core.models import (
    Account,
    AccountRole,
    Role,
    JournalRolePermission,
    JournalRolePermissionChange,
)
from core.gold_custom_roles import (
    roles_for_journal,
    create_role,
    change_membership,
    require_role_scope,
)
from journal.models import Journal
from press.models import Press
from utils import setting_handler


LEGACY_GROUPS = {
    "sections": ("view", "create", "edit", "delete", "reorder", "view_articles"),
    "licenses": ("view", "create", "edit", "delete", "reorder"),
}
# Existing draft workflow.* grants are intentionally not read. New action codes
# are distinct and only generated from audited entry points.
STAGE_GROUPS = {
    "workflow_submission": "Submission",
    "workflow_review": "Review",
    "workflow_copyediting": "Copyediting",
    "workflow_production": "Production",
}
EDITOR_ASSIGNMENT_GROUPS = frozenset(("workflow_submission", "workflow_review"))
EDITOR_ASSIGNMENT_ACTIONS = ("assign_editor", "remove_editor", "notify_editor")
GROUPS = {
    **LEGACY_GROUPS,
    **{
        key: ("view", "edit_metadata")
        + (EDITOR_ASSIGNMENT_ACTIONS if key in EDITOR_ASSIGNMENT_GROUPS else ())
        for key in STAGE_GROUPS
    },
}
LABELS = {
    "sections": "Sections (Article Types)",
    "licenses": "Licences",
    **STAGE_GROUPS,
}
OP_LABELS = {
    "view": "View",
    "create": "Create",
    "edit": "Edit",
    "delete": "Delete",
    "reorder": "Reorder",
    "view_articles": "View Articles",
    "edit_metadata": "Use editorial metadata form",
    "assign_editor": "Assign editor",
    "remove_editor": "Remove editor (optional unassignment email)",
    "notify_editor": "Notify assigned editor",
}
# Staff and Manager are protected by the agreed hierarchy; Board is explicitly non-operational.
PROTECTED_OPERATIONS = frozenset(
    ("journal-staff", "journal-manager", "editorial-board-member")
)
CODES = frozenset(
    f"{group}.{action}" for group, actions in GROUPS.items() for action in actions
)


def marker(group):
    return f"operations.{group}.configured"


def assignment_marker(group):
    return f"operations.{group}.editor_actions_configured"


def legacy_editor_actions(journal, role, group, stored=None):
    """Old queue-only grants must not silently revoke newly integrated native actions."""
    if (
        group not in EDITOR_ASSIGNMENT_GROUPS
        or role.journal_id is not None
        or role.slug in PROTECTED_OPERATIONS
    ):
        return False
    if stored is None:
        stored = explicit_codes(journal, role)
    return assignment_marker(group) not in stored


def group_codes(group):
    return {f"{group}.{action}" for action in GROUPS[group]}


def explicit_codes(journal, role):
    return set(
        JournalRolePermission.objects.filter(
            journal=journal,
            role=role,
        ).values_list("code", flat=True)
    )


def effective_group(journal, role, group):
    """Eschew empty-as-unconfigured ambiguity and keep existing grants until saved."""
    require_role_scope(role, journal)
    if role.slug == "journal-manager":
        return group_codes(group)
    if role.slug in PROTECTED_OPERATIONS:
        return set()
    stored = explicit_codes(journal, role)
    if marker(group) in stored:
        return stored & group_codes(group)
    if group in STAGE_GROUPS:
        # No automatic promotion of an old proposal or native role.
        return set()
    # The previous release only inherited these operations for EIC.
    # Do not silently grant legacy roles new powers or import draft stage grants.
    if role.slug != "editor-in-chief" or role.journal_id is not None:
        return set()
    setting = setting_handler.get_setting("permission", group, journal)
    allowed = setting.processed_value
    if not isinstance(allowed, (list, tuple, set)):
        return set()
    return group_codes(group) if role.slug in allowed else set()


def allowed_operations(request, group):
    user = getattr(request, "user", None)
    journal = getattr(request, "journal", None)
    if (
        group not in GROUPS
        or not user
        or not user.is_authenticated
        or not user.is_active
    ):
        return set()
    if user.is_staff:
        if Press.objects.count() != 1:
            return set()
        if journal and journal.pk and Journal.objects.filter(pk=journal.pk).exists():
            return group_codes(group)
        press = getattr(request, "press", None)
        if (
            not journal
            and group == "licenses"
            and press
            and Press.objects.filter(pk=press.pk).exists()
        ):
            return group_codes(group)
        return set()
    slug = getattr(request, "active_role_slug", None)
    if not journal or not journal.pk or not slug:
        return set()
    matches = list(
        AccountRole.objects.filter(
            user=user, journal=journal, role__slug=slug
        ).select_related("role")[:2]
    )
    if len(matches) != 1 or Role.objects.filter(slug=slug).count() != 1:
        return set()
    if matches[0].role.journal_id not in (None, journal.pk):
        return set()
    if slug == "journal-manager":
        return group_codes(group)
    effective = effective_group(journal, matches[0].role, group)
    return effective if f"{group}.view" in effective else set()


def can_operation(request, code):
    return code in CODES and code in allowed_operations(request, code.split(".")[0])


def require_operation(request, code):
    if not can_operation(request, code):
        raise PermissionDenied(f"Operation not permitted: {code}")


def flags(request, group):
    effective = allowed_operations(request, group)
    return {action: f"{group}.{action}" in effective for action in GROUPS[group]}


def management_authority(request):
    slug, _, _ = authority(request)
    if slug not in ("journal-staff", "journal-manager"):
        raise PermissionDenied("Active journal manager or Press staff required.")
    return slug


def can_manage_operations(request):
    try:
        management_authority(request)
    except PermissionDenied:
        return False
    return True


def chief_role():
    roles = list(Role.objects.filter(slug="editor-in-chief")[:2])
    if len(roles) != 1:
        raise PermissionDenied("Missing or ambiguous Editor-in-Chief role.")
    return roles[0]


@transaction.atomic
def save_group(request, group, desired, target_id=None):
    if group not in GROUPS:
        raise PermissionDenied("Unknown operation group.")
    if (
        not isinstance(desired, (list, tuple))
        or any(
            not isinstance(code, str) or code not in group_codes(group)
            for code in desired
        )
        or len(desired) != len(set(desired))
    ):
        raise PermissionDenied("Invalid operation permissions.")
    requested = set(desired)
    if requested and f"{group}.view" not in requested:
        raise PermissionDenied("View is required for other manager operations.")
    journal = getattr(request, "journal", None)
    if not journal or not journal.pk:
        raise PermissionDenied("Journal required.")
    journal = Journal.objects.select_for_update().get(pk=journal.pk)
    actor_slug = management_authority(request)
    role = (
        chief_role()
        if target_id is None
        else get_object_or_404(roles_for_journal(journal), pk=target_id)
    )
    if role.slug in PROTECTED_OPERATIONS:
        raise PermissionDenied("Protected role.")
    if Role.objects.filter(slug=role.slug).count() != 1:
        raise PermissionDenied("Ambiguous role.")
    current = explicit_codes(journal, role)
    affected = group_codes(group) | {marker(group)}
    updated = (current - affected) | requested | {marker(group)}
    if group in EDITOR_ASSIGNMENT_GROUPS:
        updated.add(assignment_marker(group))
    added, removed = updated - current, current - updated
    if removed:
        JournalRolePermission.objects.filter(
            journal=journal, role=role, code__in=removed
        ).delete()
    if added:
        JournalRolePermission.objects.bulk_create(
            [
                JournalRolePermission(journal=journal, role=role, code=code)
                for code in sorted(added)
            ]
        )
    if added or removed:
        JournalRolePermissionChange.objects.create(
            journal=journal,
            role=role,
            actor=request.user,
            role_slug=role.slug,
            actor_role=actor_slug,
            added=sorted(added),
            removed=sorted(removed),
        )


def matrix_context(request, target_id=None):
    management_authority(request)
    journal = request.journal
    all_roles = roles_for_journal(journal)
    role = (
        chief_role()
        if target_id is None
        else get_object_or_404(all_roles, pk=target_id)
    )
    stored = explicit_codes(journal, role)

    def summary(target, group):
        grants = effective_group(journal, target, group)
        stored_target = explicit_codes(journal, target)
        pending = legacy_editor_actions(journal, target, group, stored_target)
        return {
            "count": len(grants) if f"{group}.view" in grants else 0,
            "total": len(GROUPS[group]),
            "legacy": group in STAGE_GROUPS
            and target.journal_id is None
            and target.slug not in PROTECTED_OPERATIONS
            and (marker(group) not in stored_target or pending),
            "pending_editor_actions": pending,
            "protected": target.slug in PROTECTED_OPERATIONS,
            "group": group,
            "checked": f"{group}.view" in grants,
        }

    rows = []
    for target in all_roles:
        stage_cells = [summary(target, group) for group in STAGE_GROUPS]
        rows.append(
            {
                "role": target,
                "name": target.name,
                "slug": target.slug,
                "custom": bool(target.journal_id),
                # Descriptive only: the old profile ceilings are not consulted.
                "level": ROLE_PROFILES.get(target.slug, ("", "Custom permissions"))[1],
                "stages": stage_cells,
                "editable_stages": any(
                    not c["legacy"] and not c["protected"] for c in stage_cells
                ),
                "management": [summary(target, group) for group in LEGACY_GROUPS],
            }
        )
    # Virtual Staff authority is not a journal enrollment.
    rows.insert(
        0,
        {
            "name": "Journal Staff",
            "slug": "journal-staff",
            "level": "Press administrator",
            "stages": [
                {
                    "group": group,
                    "checked": True,
                    "count": len(GROUPS[group]),
                    "total": len(GROUPS[group]),
                    "protected": True,
                }
                for group in STAGE_GROUPS
            ],
            "management": [
                {
                    "count": len(GROUPS[group]),
                    "total": len(GROUPS[group]),
                    "protected": True,
                }
                for group in LEGACY_GROUPS
            ],
        },
    )
    groups = []
    for group, actions in GROUPS.items():
        effective = effective_group(journal, role, group)
        groups.append(
            {
                "slug": group,
                "label": LABELS[group],
                "configured": marker(group) in stored,
                "workflow": group in STAGE_GROUPS,
                "editor_actions": group in EDITOR_ASSIGNMENT_GROUPS,
                "pending_editor_actions": legacy_editor_actions(
                    journal, role, group, stored
                ),
                "legacy": group in STAGE_GROUPS
                and role.journal_id is None
                and role.slug not in PROTECTED_OPERATIONS
                and marker(group) not in stored,
                "operations": [
                    {
                        "code": f"{group}.{action}",
                        "label": "View journal queue"
                        if group in STAGE_GROUPS and action == "view"
                        else OP_LABELS[action],
                        "checked": f"{group}.{action}" in effective
                        and f"{group}.view" in effective,
                    }
                    for action in actions
                ],
            }
        )
    members = AccountRole.objects.filter(journal=journal, role=role).select_related(
        "user"
    )
    return {
        "operation_groups": groups,
        "role_catalog": all_roles,
        "rows": rows,
        "stage_labels": STAGE_GROUPS.values(),
        "selected_role": role,
        "read_only_role": role.slug in PROTECTED_OPERATIONS,
        "custom_members": members if role.journal_id else (),
    }


def _pk(value):
    if not value or not value.isascii() or not value.isdecimal() or len(value) > 18:
        raise PermissionDenied("Invalid identifier.")
    return int(value)


def _role_redirect(role):
    from django.urls import reverse

    return redirect(f"{reverse('core_manager_role_workflow')}?role_id={role.pk}")


@csrf_protect
@require_http_methods(["GET", "POST"])
def operation_matrix(request):
    management_authority(request)
    if request.method == "POST":
        action = request.POST.get("action", "save_permissions")
        if action == "create_role":
            return _role_redirect(create_role(request, request.POST.get("name", "")))
        role_id = (
            _pk(request.POST["role_id"])
            if "role_id" in request.POST
            else chief_role().pk
        )
        role = get_object_or_404(roles_for_journal(request.journal), pk=role_id)
        if action == "save_permissions":
            groups = request.POST.getlist("group")
            if len(groups) != 1:
                raise PermissionDenied("Invalid operation group.")
            save_group(
                request,
                groups[0],
                request.POST.getlist("permissions"),
                target_id=role_id,
            )
        elif action == "save_stage_visibility":
            groups = request.POST.getlist("stage_group")
            visible = request.POST.getlist("visible_stage")
            if (
                not groups
                or len(groups) != len(set(groups))
                or len(visible) != len(set(visible))
                or not set(groups) <= set(STAGE_GROUPS)
                or not set(visible) <= set(groups)
            ):
                raise PermissionDenied("Invalid stage visibility selection.")
            with transaction.atomic():
                journal = Journal.objects.select_for_update().get(pk=request.journal.pk)
                for group in groups:
                    if role.journal_id is None and (
                        marker(group) not in explicit_codes(journal, role)
                        or legacy_editor_actions(journal, role, group)
                    ):
                        raise PermissionDenied(
                            "Configure the existing role's native group in details first."
                        )
                    # Clearing a stage gate revokes all registered operations in
                    # that stage only. Keeping it checked preserves subgrants.
                    desired = (
                        effective_group(journal, role, group) | {group + ".view"}
                        if group in visible
                        else set()
                    )
                    save_group(request, group, sorted(desired), target_id=role_id)
        elif action == "save_role_permissions":
            groups = request.POST.getlist("apply_group")
            if (
                not groups
                or len(groups) != len(set(groups))
                or any(g not in GROUPS for g in groups)
            ):
                raise PermissionDenied("Select valid permission groups to save.")
            with transaction.atomic():
                for group in groups:
                    save_group(
                        request,
                        group,
                        request.POST.getlist("permissions." + group),
                        target_id=role_id,
                    )
        elif action == "assign_member":
            # Exact email, never loose/global account listing.
            email = request.POST.get("email", "").strip()
            accounts = (
                list(Account.objects.filter(email__iexact=email)[:2]) if email else []
            )
            if len(accounts) != 1:
                raise PermissionDenied("No unique existing account matches this email.")
            change_membership(request, role, accounts[0], "assign")
        elif action == "remove_member":
            member = get_object_or_404(
                AccountRole,
                pk=_pk(request.POST.get("membership_id")),
                journal=request.journal,
                role=role,
            )
            change_membership(request, role, member.user, "remove")
        else:
            raise PermissionDenied("Unknown action.")
        return _role_redirect(role)
    target = _pk(request.GET.get("role_id")) if "role_id" in request.GET else None
    return render(
        request,
        "admin/core/manager/roles/operations.html",
        matrix_context(request, target),
    )


@require_http_methods(["GET"])
def role_tools(request):
    if (
        not request.user.is_authenticated
        or not request.user.is_active
        or not getattr(request, "journal", None)
    ):
        raise PermissionDenied
    from core.gold_workflow_operations import stage_links

    return render(
        request,
        "admin/core/manager/roles/tools.html",
        {
            "stage_links": stage_links(request),
            "show_sections": can_operation(request, "sections.view"),
            "show_licenses": can_operation(request, "licenses.view"),
        },
    )


@transaction.atomic
def reorder_objects(request, queryset, key, field):
    """Validate the full scoped permutation before changing any object."""
    try:
        ids = [int(value) for value in request.POST.getlist(key)]
    except (ValueError, TypeError):
        return HttpResponseBadRequest("Invalid order.")
    objects = {obj.pk: obj for obj in queryset.select_for_update()}
    if (
        len(ids) != len(objects)
        or len(ids) != len(set(ids))
        or set(ids) != set(objects)
    ):
        return HttpResponseBadRequest("Invalid order.")
    for position, pk in enumerate(ids):
        obj = objects[pk]
        setattr(obj, field, position)
        obj.save()
    return HttpResponse("Thanks")
