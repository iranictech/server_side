from django.db import migrations


def register_board_role(apps, schema_editor):
    role = apps.get_model("core", "Role")
    existing = role.objects.using(schema_editor.connection.alias).filter(
        slug="editorial-board-member"
    )
    if existing.count() > 1:
        raise RuntimeError(
            "Ambiguous Editorial Board Member role; audit before migration."
        )
    if not existing.exists():
        role.objects.using(schema_editor.connection.alias).create(
            slug="editorial-board-member", name="Editorial Board Member"
        )


class Migration(migrations.Migration):
    dependencies = [("core", "0111_journal_role_permission_engine")]
    # Preserve role records and any later memberships when reversing this migration.
    operations = [migrations.RunPython(register_board_role, migrations.RunPython.noop)]
