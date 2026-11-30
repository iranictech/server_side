from django.conf import settings


def can_operate_zenodo(request, article):
    return bool(
        getattr(settings, "ZENODO_SANDBOX_UI_ENABLED", False)
        and request.user.is_authenticated
        and request.user.is_active
        and request.user.is_superuser
        and request.journal
        and request.journal.code == "ua"
        and article.journal_id == request.journal.pk
        and article.pk == 40
    )
