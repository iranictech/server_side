"""Dry run by default; explicit merge/restore with a private data backup."""

from django.core.management.base import BaseCommand, CommandError

from core.editor_role_merge import build_plan, apply_merge, restore_merge


class Command(BaseCommand):
    help = (
        "Merge legacy Editor into Editor-in-Chief without changing article assignments."
    )

    def add_arguments(self, parser):
        modes = parser.add_mutually_exclusive_group()
        modes.add_argument("--apply", action="store_true")
        modes.add_argument("--restore", metavar="BACKUP_JSON")
        parser.add_argument("--backup", metavar="NEW_BACKUP_JSON")

    def handle(self, *args, **options):
        if bool(options["apply"]) != bool(options["backup"]):
            raise CommandError("--apply and --backup must be supplied together.")
        if options["restore"]:
            restore_merge(options["restore"])
            self.stdout.write(self.style.SUCCESS("RESTORED ROLE DATA"))
            return
        plan = apply_merge(options["backup"]) if options["apply"] else build_plan()
        if not plan:
            self.stdout.write("No legacy Editor role; nothing to merge.")
            return
        self.stdout.write("Legacy Editor ID: %s" % plan["legacy_role"]["id"])
        self.stdout.write("Canonical Editor-in-Chief ID: %s" % plan["chief_id"])
        for label, field in (
            ("Journal memberships", "memberships"),
            ("Setting role links", "setting_links"),
        ):
            rows = plan[field]
            duplicates = sum(row["duplicate_id"] is not None for row in rows)
            self.stdout.write(
                "%s: %d to move, %d redundant links to remove"
                % (label, len(rows) - duplicates, duplicates)
            )
        self.stdout.write(
            "Permission-list columns (incl. translations): %d"
            % len(plan["permission_values"])
        )
        self.stdout.write("Article assignments: unchanged")
        self.stdout.write(
            self.style.SUCCESS(
                "MERGED" if options["apply"] else "DRY RUN: no database changes"
            )
        )
