"""Journal-owned custom roles and protection of privileged role assignment."""

from uuid import uuid4

from django.core.exceptions import PermissionDenied
from django.db import transaction
from django.db.models import Q

from core.models import AccountRole, Role, JournalRolePermissionChange
from journal.models import Journal


def roles_for_journal(journal):
    qs = Role.objects.filter(journal__isnull=True)
    if journal and journal.pk:
        qs = Role.objects.filter(Q(journal__isnull=True) | Q(journal_id=journal.pk))
    return qs.order_by("name", "pk")


def require_role_scope(role, journal):
    if role.journal_id is not None and role.journal_id != getattr(journal, "pk", None):
        raise PermissionDenied("Role belongs to another journal.")


def require_membership_change(request, role, journal):
    """Prevent cross-journal writes and self-escalation through new role grants."""
    from core.gold_operation_permissions import (
        can_manage_operations,
        effective_group,
        group_codes,
        GROUPS,
    )
    from security.journal_management import require_manager_role_change

    require_role_scope(role, journal)
    if not request.user.is_authenticated or not request.user.is_active:
        raise PermissionDenied
    if not request.user.is_staff and (
        journal is None or getattr(request, "journal", None) != journal
    ):
        raise PermissionDenied("Only current journal memberships may be changed.")
    require_manager_role_change(request.user, role.slug)
    if request.user.is_staff:
        return
    # A role that carries explicitly configured operational authority is not
    # assignable by a lower administrator. Higher authority can assign any.
    if can_manage_operations(request):
        return
    from core.gold_operation_permissions import explicit_codes, marker

    if not request.user.has_senior_editor_role(request):
        raise PermissionDenied("Select an authorized active role.")
    if role.journal_id is not None:
        raise PermissionDenied(
            "Only Journal Manager or Staff may assign a custom role."
        )
    if any(
        marker(group) in explicit_codes(journal, role)
        and effective_group(journal, role, group) & group_codes(group)
        for group in GROUPS
    ):
        raise PermissionDenied(
            "Only higher management may assign a configured permission role."
        )


@transaction.atomic
def create_role(request, name):
    from core.gold_operation_permissions import management_authority

    actor_slug = management_authority(request)
    journal = Journal.objects.select_for_update().get(pk=request.journal.pk)
    name = name.strip()
    if not 1 <= len(name) <= 100:
        raise PermissionDenied("Role name must contain 1–100 characters.")
    if (
        name.casefold() in ("journal staff", "staff", "editor", "administrator")
        or roles_for_journal(journal).filter(name__iexact=name).exists()
    ):
        raise PermissionDenied("Role name already exists or is reserved.")
    # Prefix and random suffix ensure no collision with installed role slugs,
    # even when two journals use the same display name.
    slug = f"custom-{journal.pk}-{uuid4().hex}"
    role = Role.objects.create(name=name, slug=slug, journal=journal)
    JournalRolePermissionChange.objects.create(
        journal=journal,
        role=role,
        role_slug=slug,
        actor=request.user,
        actor_role=actor_slug,
        added=["role.created"],
        removed=[],
    )
    return role


@transaction.atomic
def change_membership(request, role, account, action):
    from core.gold_operation_permissions import management_authority

    actor_slug = management_authority(request)
    journal = Journal.objects.select_for_update().get(pk=request.journal.pk)
    require_membership_change(request, role, journal)
    if role.journal_id != journal.pk:
        raise PermissionDenied(
            "This form only manages custom roles of the current journal."
        )
    if action == "assign":
        if not account.is_active:
            raise PermissionDenied("Account is inactive.")
        _, changed = AccountRole.objects.get_or_create(
            journal=journal, role=role, user=account
        )
    elif action == "remove":
        changed, _ = AccountRole.objects.filter(
            journal=journal, role=role, user=account
        ).delete()
    else:
        raise PermissionDenied("Invalid membership action.")
    if changed:
        # No personal fields are written into the audit record.
        marker = f"membership.account.{account.pk}"
        JournalRolePermissionChange.objects.create(
            journal=journal,
            role=role,
            role_slug=role.slug,
            actor=request.user,
            actor_role=actor_slug,
            added=[marker] if action == "assign" else [],
            removed=[marker] if action == "remove" else [],
        )


# These are audited route names, not URL prefixes and not implicit native-role
# aliases. The endpoint itself independently checks action-level grants.
OPERATION_ROUTES = frozenset(
    (
        "core_manager_sections",
        "core_manager_section_add",
        "core_manager_section",
        "core_manager_section_articles",
        "submission_licenses",
        "submission_licenses_id",
        "submission_delete_license",
        "core_gold_workflow_queue",
        "edit_metadata",
        "core_gold_editor_assignments",
        "review_assign_editor",
        "review_unassign_editor",
        "review_assignment_notification",
    )
)
# Account self-service and anonymous/public presentation routes only.
SELF_SERVICE_ROUTES = frozenset(
    (
        "core_dashboard",
        "core_role_tools",
        "core_switch_active_role",
        "core_edit_profile",
        "core_logout",
        "core_login",
        "set_language",
        "core_organization_search",
        "core_organization_name_create",
        "core_organization_name_update",
        "core_affiliation_create",
        "core_affiliation_update",
        "core_affiliation_update_from_orcid",
        "core_affiliation_delete",
    )
)
PUBLIC_READ_ROUTES = frozenset(
    (
        "website_index",
        "journal_articles",
        "journal_issues",
        "current_issue",
        "journal_issue",
        "article_view",
        "article_view_custom_identifier",
        "serve_article_pdf",
        "serve_article_xml",
        "serve_article_ris",
        "serve_article_bib",
        "article_view_galley",
        "journal_issue_download_galley",
        "journal_indexing",
        "search",
        "core_public_profile",
        "review_attachment_download",
    )
)


def enforce_custom_route(request, view_kwargs):
    role = getattr(request, "active_role", None)
    if not role or role.journal_id is None or request.user.is_staff:
        return
    journal = getattr(request, "journal", None)
    if (
        not journal
        or role.journal_id != journal.pk
        or not AccountRole.objects.filter(
            user=request.user,
            journal=journal,
            role=role,
        ).exists()
    ):
        raise PermissionDenied("Invalid custom role membership.")
    name = getattr(getattr(request, "resolver_match", None), "url_name", None)
    if name in OPERATION_ROUTES or name in SELF_SERVICE_ROUTES:
        return
    if name in PUBLIC_READ_ROUTES and request.method in ("GET", "HEAD", "OPTIONS"):
        return
    if (
        name == "core_editorial_ordering"
        and view_kwargs.get("type_to_order") == "sections"
    ):
        return
    raise PermissionDenied(
        "This operation is not connected to custom role permissions. Switch role."
    )
