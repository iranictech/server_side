"""Explicit, reversible data transition for the retired journal Editor role."""

import json
import os
from pathlib import Path

from django.apps import apps
from django.db import connection, transaction
from django.db.models import QuerySet
from django.core.management.base import CommandError

from core.models import Role, AccountRole, Setting, SettingValue
from core.editorial_roles import EDITOR_IN_CHIEF, LEGACY_EDITOR
from core.role_permissions import MANAGED_PERMISSIONS

LINKS = Setting.editable_by.through
VERSION = 1


def db_identity():
    return {
        "vendor": connection.vendor,
        "name": str(connection.settings_dict["NAME"]),
        "host": str(connection.settings_dict.get("HOST") or ""),
        "port": str(connection.settings_dict.get("PORT") or ""),
    }


def find_role(slug, lock=False, required=True):
    qs = Role.objects.filter(slug=slug)
    if lock:
        qs = qs.select_for_update()
    rows = list(qs)
    if len(rows) > 1 or (required and not rows):
        raise CommandError("Expected exactly one role with slug %s." % slug)
    return rows[0] if rows else None


def role_references(role_id, include_supported=False):
    """Refuse to cascade-delete any unexpected concrete/through FK reference."""
    found = []
    for model in apps.get_models(include_auto_created=True):
        if model._meta.proxy:
            continue
        if not include_supported and model in (AccountRole, LINKS):
            continue
        for field in model._meta.concrete_fields:
            if (
                field.is_relation
                and (field.many_to_one or field.one_to_one)
                and field.remote_field.model is Role
            ):
                count = model._base_manager.filter(**{field.attname: role_id}).count()
                if count:
                    found.append("%s.%s: %d" % (model._meta.label, field.name, count))
    return found


def link_plan(model, key_fields, old, chief, lock):
    qs = model.objects.filter(role_id__in=(old, chief)).order_by("pk")
    if lock:
        qs = qs.select_for_update()
    rows = list(qs.values("id", "role_id", *key_fields))
    canonical = {
        tuple(r[k] for k in key_fields): r["id"] for r in rows if r["role_id"] == chief
    }
    output = []
    for row in rows:
        if row.pop("role_id") == old:
            row["duplicate_id"] = canonical.get(tuple(row[k] for k in key_fields))
            output.append(row)
    return output


def raw_permission_values():
    # SettingValue is registered with django-modeltranslation. Bypass its
    # automatic language rewriting so both the original and every installed
    # translated database column are backed up and migrated independently.
    return QuerySet(model=SettingValue, using="default")


def permission_plan(lock):
    fields = [
        f.name
        for f in SettingValue._meta.concrete_fields
        if f.name == "value" or f.name.startswith("value_")
    ]
    qs = (
        raw_permission_values()
        .filter(
            setting__group__name="permission",
            setting__name__in=MANAGED_PERMISSIONS,
        )
        .order_by("pk")
    )
    if lock:
        qs = qs.select_for_update(of=("self",))
    result = []
    for row in qs.values("id", "setting__types", *fields):
        for field in fields:
            value = row[field]
            if not value:
                continue
            if row["setting__types"] != "json":
                raise CommandError(
                    "Unexpected permission setting type (value ID %d)." % row["id"]
                )
            try:
                allowed = json.loads(value)
            except (ValueError, TypeError) as exc:
                raise CommandError(
                    "Invalid permission JSON (value ID %d, %s)." % (row["id"], field)
                ) from exc
            if not isinstance(allowed, list) or not all(
                isinstance(s, str) for s in allowed
            ):
                raise CommandError(
                    "Expected a role list (value ID %d, %s)." % (row["id"], field)
                )
            if LEGACY_EDITOR not in allowed:
                continue
            # Preserve unrelated entries and collapse only duplicated chief entries.
            updated = []
            for slug in allowed:
                slug = EDITOR_IN_CHIEF if slug == LEGACY_EDITOR else slug
                if slug == EDITOR_IN_CHIEF and slug in updated:
                    continue
                updated.append(slug)
            result.append(
                {
                    "id": row["id"],
                    "field": field,
                    "old": value,
                    "new": json.dumps(updated),
                }
            )
    return result


def build_plan(lock=False):
    chief = find_role(EDITOR_IN_CHIEF, lock)
    old = find_role(LEGACY_EDITOR, lock, required=False)
    if old is None:
        if permission_plan(lock):
            raise CommandError(
                "Legacy permission tokens remain without the Editor role; inspect manually."
            )
        return None
    refs = role_references(old.pk)
    if refs:
        raise CommandError(
            "Unexpected Editor references; no changes made: " + "; ".join(refs)
        )
    return {
        "version": VERSION,
        "database": db_identity(),
        "legacy_role": {"id": old.pk, "name": old.name, "slug": old.slug},
        "chief_id": chief.pk,
        "memberships": link_plan(
            AccountRole, ("user_id", "journal_id"), old.pk, chief.pk, lock
        ),
        "setting_links": link_plan(LINKS, ("setting_id",), old.pk, chief.pk, lock),
        "permission_values": permission_plan(lock),
    }


def write_backup(path, plan):
    path = Path(path)
    if not path.is_absolute():
        raise CommandError("Backup must use an absolute file path.")
    try:
        fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as backup:
            json.dump(plan, backup, indent=2)
            backup.flush()
            os.fsync(backup.fileno())
    except OSError as exc:
        raise CommandError("Cannot create new private backup: %s" % exc) from exc


def move_links(model, rows, old, chief):
    for row in rows:
        qs = model.objects.filter(pk=row["id"], role_id=old)
        if row["duplicate_id"] is None:
            if qs.update(role_id=chief) != 1:
                raise CommandError("Membership changed; stop and retry.")
        else:
            deleted, _ = qs.delete()
            if deleted != 1:
                raise CommandError("Unexpected dependent rows; rolled back.")


@transaction.atomic
def apply_merge(path):
    plan = build_plan(lock=True)
    if plan is None:
        return None
    write_backup(path, plan)
    old, chief = plan["legacy_role"]["id"], plan["chief_id"]
    move_links(AccountRole, plan["memberships"], old, chief)
    move_links(LINKS, plan["setting_links"], old, chief)
    for row in plan["permission_values"]:
        if (
            raw_permission_values()
            .filter(pk=row["id"], **{row["field"]: row["old"]})
            .update(**{row["field"]: row["new"]})
            != 1
        ):
            raise CommandError("Permission value changed; rolled back.")
    refs = role_references(old, include_supported=True)
    if refs:
        raise CommandError("Legacy role still referenced: " + "; ".join(refs))
    deleted, _ = Role.objects.filter(pk=old, slug=LEGACY_EDITOR).delete()
    if deleted != 1:
        raise CommandError("Unexpected dependent rows; rolled back.")
    return plan


def restore_links(model, rows, key_fields, old, chief):
    for row in rows:
        key = {k: row[k] for k in key_fields}
        existing_id = (
            row["duplicate_id"] if row["duplicate_id"] is not None else row["id"]
        )
        if (
            not model.objects.select_for_update()
            .filter(pk=existing_id, role_id=chief, **key)
            .exists()
        ):
            raise CommandError(
                "Role links changed since merge; manual restore required."
            )
        if row["duplicate_id"] is not None:
            if model.objects.filter(pk=row["id"]).exists():
                raise CommandError("Original link ID reused; manual restore required.")
            model.objects.create(pk=row["id"], role_id=old, **key)
        else:
            model.objects.filter(pk=row["id"]).update(role_id=old)


@transaction.atomic
def restore_merge(path):
    try:
        with open(path, encoding="utf-8") as backup:
            plan = json.load(backup)
    except (OSError, ValueError) as exc:
        raise CommandError("Cannot read backup: %s" % exc) from exc
    if plan.get("version") != VERSION or plan.get("database") != db_identity():
        raise CommandError("Backup version/database does not match.")
    legacy = plan["legacy_role"]
    chief = find_role(EDITOR_IN_CHIEF, lock=True)
    if chief.pk != plan["chief_id"] or legacy["slug"] != LEGACY_EDITOR:
        raise CommandError("Backup role identity does not match.")
    if Role.objects.filter(pk=legacy["id"]).exists() or find_role(
        LEGACY_EDITOR, lock=True, required=False
    ):
        raise CommandError("Original role ID or slug already exists; restore refused.")
    old = legacy["id"]
    Role.objects.create(**legacy)
    restore_links(
        AccountRole, plan["memberships"], ("user_id", "journal_id"), old, chief.pk
    )
    restore_links(LINKS, plan["setting_links"], ("setting_id",), old, chief.pk)
    for row in plan["permission_values"]:
        if (
            raw_permission_values()
            .filter(pk=row["id"], **{row["field"]: row["new"]})
            .update(**{row["field"]: row["old"]})
            != 1
        ):
            raise CommandError(
                "Permission value changed since merge; manual restore required."
            )
    return plan
