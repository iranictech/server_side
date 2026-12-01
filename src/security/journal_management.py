"""Journal Manager administration; authenticated Staff retains Press authority."""

from functools import wraps

from django.core.exceptions import PermissionDenied


def can_manage_journal(request):
    journal = getattr(request, "journal", None)
    user = getattr(request, "user", None)
    return bool(
        journal is not None
        and user is not None
        and user.is_authenticated
        and user.is_active
        and (
            user.is_staff
            or (
                getattr(request, "active_role_slug", None) == "journal-manager"
                and user.is_journal_manager(journal)
            )
        )
    )


def require_journal_management(request):
    # Keep the existing authorization of press/repository/system routes.
    # The existing view decorators still apply there.
    if getattr(request, "journal", None) is not None and not can_manage_journal(
        request
    ):
        raise PermissionDenied("Select your Journal Manager role for this journal.")


def journal_management_required(view):
    """Additional guard on existing management views, not a replacement auth check."""

    @wraps(view)
    def wrapped(request, *args, **kwargs):
        require_journal_management(request)
        return view(request, *args, **kwargs)

    return wrapped


def require_manager_role_change(user, role_slug):
    # Preserve existing Staff-only journal-manager enrollment policy.
    # Apply to both creation and removal, on every management entry point.
    if role_slug == "journal-manager" and not user.is_staff:
        raise PermissionDenied(
            "Only system Staff may assign or remove Journal Manager."
        )


def require_protected_account_admin(actor, account, request=None):
    # Account identity is global, not journal-specific. Prevent account takeover
    # or deletion as a way to defeat the journal-manager access boundary.
    if actor.is_staff:
        return
    if account.pk == actor.pk:
        return
    if (
        account.is_staff
        or account.is_superuser
        or account.accountrole_set.filter(role__slug="journal-manager").exists()
    ):
        raise PermissionDenied("Only system Staff may administer a privileged account.")

    from core.models import JournalRolePermission
    from core.gold_operation_permissions import CODES

    for membership in account.accountrole_set.select_related("role", "journal"):
        if JournalRolePermission.objects.filter(
            journal=membership.journal,
            role=membership.role,
            code__in=CODES,
        ).exists():
            if (
                not request
                or getattr(request, "journal", None) != membership.journal
                or not can_manage_journal(request)
            ):
                raise PermissionDenied(
                    "Only higher management may administer this permission-bearing account."
                )
