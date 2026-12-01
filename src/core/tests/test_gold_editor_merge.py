"""Regression checks for the role merge, using a disposable test database."""

from io import StringIO
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace

from django.core.management import call_command, CommandError
from django.test import TestCase, RequestFactory

from core import models
from core.editorial_roles import can_receive_editor_assignment
from core.editor_role_merge import LINKS, raw_permission_values
from core.middleware import ActiveRoleMiddleware
from review.models import EditorAssignment
from review.logic import assign_editor
from security.journal_management import can_manage_journal
from utils.testing import helpers


class EditorRoleMergeTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        helpers.create_press()
        for name, slug in (
            ("Editor", "editor"),
            ("Editor-in-Chief", "editor-in-chief"),
            ("Journal Manager", "journal-manager"),
            ("Section Editor", "section-editor"),
        ):
            models.Role.objects.get_or_create(slug=slug, defaults={"name": name})
        cls.old = models.Role.objects.get(slug="editor")
        cls.chief_role = models.Role.objects.get(slug="editor-in-chief")
        cls.one, cls.two = helpers.create_journals()
        cls.editor = helpers.create_user(
            "merge-editor@example.com", ["editor"], cls.one, is_active=True
        )
        cls.chief = helpers.create_user(
            "merge-chief@example.com", ["editor-in-chief"], cls.one, is_active=True
        )
        cls.both = helpers.create_user(
            "merge-both@example.com",
            ["editor", "editor-in-chief"],
            cls.one,
            is_active=True,
        )
        cls.section = helpers.create_user(
            "merge-section@example.com", ["section-editor"], cls.one, is_active=True
        )
        cls.manager = helpers.create_user(
            "merge-manager@example.com", ["journal-manager"], cls.one, is_active=True
        )
        cls.orphan = helpers.create_user("merge-orphan@example.com", is_active=True)
        cls.article = helpers.create_article(cls.one)
        cls.other_article = helpers.create_article(cls.two)
        for article, user, kind in (
            (cls.article, cls.editor, "editor"),
            (cls.article, cls.section, "section-editor"),
            (cls.other_article, cls.orphan, "editor"),
        ):
            EditorAssignment.objects.create(
                article=article, editor=user, editor_type=kind
            )
        group = models.SettingGroup.objects.create(name="merge_test")
        cls.setting = models.Setting.objects.create(
            group=group, name="legacy_only", types="char"
        )
        cls.setting.editable_by.add(cls.old)
        cls.shared_setting = models.Setting.objects.create(
            group=group, name="both", types="char"
        )
        cls.shared_setting.editable_by.add(cls.old, cls.chief_role)
        cls.permission = models.Setting.objects.get(
            group__name="permission", name="sections"
        )
        legacy_value = '["editor", "journal-manager", "editor-in-chief"]'
        fields = [
            f.name
            for f in models.SettingValue._meta.concrete_fields
            if f.name == "value" or f.name.startswith("value_")
        ]
        raw_permission_values().filter(setting=cls.permission, journal=None).update(
            **{field: legacy_value for field in fields}
        )
        cls.no_permission = models.SettingValue.objects.create(
            setting=cls.permission, journal=cls.two, value='["journal-manager"]'
        )

    def setUp(self):
        self.temp = TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.backup = str(Path(self.temp.name) / "roles.json")

    def run_command(self, **kwargs):
        output = StringIO()
        call_command("gold_merge_editor_roles", stdout=output, **kwargs)
        return output.getvalue()

    def snapshot(self):
        return {
            "roles": list(models.Role.objects.order_by("pk").values()),
            "memberships": list(models.AccountRole.objects.order_by("pk").values()),
            "setting_links": list(LINKS.objects.order_by("pk").values()),
            "permissions": list(raw_permission_values().order_by("pk").values()),
            "assignments": list(EditorAssignment.objects.order_by("pk").values()),
        }

    def test_dry_run_changes_nothing(self):
        before = self.snapshot()
        self.assertIn("DRY RUN", self.run_command())
        self.assertEqual(before, self.snapshot())

    def test_move_deduplicate_and_restore_exact_data(self):
        before = self.snapshot()
        self.run_command(apply=True, backup=self.backup)
        self.assertFalse(models.Role.objects.filter(slug="editor").exists())
        self.assertEqual(
            models.Role.objects.get(slug="editor-in-chief").pk, self.chief_role.pk
        )
        self.assertEqual(
            set(self.one.editors().values_list("pk", flat=True)),
            {self.editor.pk, self.chief.pk, self.both.pk},
        )
        self.assertEqual(
            models.AccountRole.objects.filter(
                role=self.chief_role, journal=self.one
            ).count(),
            3,
        )
        self.assertFalse(self.two.editors().exists())
        self.assertTrue(self.setting.editable_by.filter(pk=self.chief_role.pk).exists())
        self.assertEqual(self.shared_setting.editable_by.count(), 1)
        self.assertEqual(
            set(self.permission.default_setting_value.processed_value),
            {"editor-in-chief", "journal-manager"},
        )
        self.no_permission.refresh_from_db()
        self.assertEqual(self.no_permission.value, '["journal-manager"]')
        self.assertEqual(self.snapshot()["assignments"], before["assignments"])
        self.assertIn("nothing to merge", self.run_command())
        self.assertEqual(Path(self.backup).stat().st_mode & 0o777, 0o600)
        self.run_command(restore=self.backup)
        self.assertEqual(self.snapshot(), before)

    def test_missing_backup_refused(self):
        before = self.snapshot()
        with self.assertRaises(CommandError):
            self.run_command(apply=True)
        self.assertEqual(self.snapshot(), before)

    def test_existing_backup_not_overwritten(self):
        Path(self.backup).write_text("keep")
        before = self.snapshot()
        with self.assertRaises(CommandError):
            self.run_command(apply=True, backup=self.backup)
        self.assertEqual(Path(self.backup).read_text(), "keep")
        self.assertEqual(self.snapshot(), before)

    def test_unexpected_role_reference_refused(self):
        models.AccessRequest.objects.create(
            role=self.old, user=self.editor, journal=self.one
        )
        before = self.snapshot()
        with self.assertRaisesMessage(CommandError, "Unexpected Editor references"):
            self.run_command(apply=True, backup=self.backup)
        self.assertEqual(self.snapshot(), before)
        self.assertFalse(Path(self.backup).exists())

    def test_malformed_permission_refused(self):
        self.no_permission.value = "{broken"
        self.no_permission.save()
        before = self.snapshot()
        with self.assertRaises(CommandError):
            self.run_command(apply=True, backup=self.backup)
        self.assertEqual(self.snapshot(), before)

    def test_restore_rolls_back_if_data_changed(self):
        self.run_command(apply=True, backup=self.backup)
        models.SettingValue.objects.filter(
            setting=self.permission, journal=None
        ).update(value="[]")
        before = self.snapshot()
        with self.assertRaises(CommandError):
            self.run_command(restore=self.backup)
        self.assertEqual(self.snapshot(), before)

    def test_chief_capability_is_journal_scoped_and_manager_boundary_unchanged(self):
        self.run_command(apply=True, backup=self.backup)
        request = SimpleNamespace(
            user=self.editor, journal=self.one, active_role_slug="editor-in-chief"
        )
        self.assertTrue(self.editor.is_editor(request))
        self.assertTrue(self.editor.is_editor_in_chief(request))
        self.assertFalse(can_manage_journal(request))
        request.journal = self.two
        self.assertFalse(self.editor.is_editor(request))
        self.assertFalse(
            can_receive_editor_assignment(self.editor, self.two, "editor-in-chief")
        )
        request.journal, request.user, request.active_role_slug = (
            self.one,
            self.manager,
            "journal-manager",
        )
        self.assertTrue(can_manage_journal(request))
        self.assertFalse(
            can_receive_editor_assignment(self.manager, self.one, "editor-in-chief")
        )
        self.assertTrue(
            can_receive_editor_assignment(self.section, self.one, "section-editor")
        )
        self.assertFalse(
            can_receive_editor_assignment(self.section, self.one, "editor-in-chief")
        )
        self.assertFalse(
            can_receive_editor_assignment(self.orphan, self.two, "editor-in-chief")
        )

    def test_legacy_session_reselects_the_canonical_role(self):
        self.run_command(apply=True, backup=self.backup)
        request = RequestFactory().get("/")
        request.user = self.both
        request.journal = self.one
        request.session = {
            ActiveRoleMiddleware.SESSION_KEY: {str(self.one.pk): "editor"}
        }
        ActiveRoleMiddleware.process_request(request)
        self.assertEqual(request.active_role_slug, "editor-in-chief")

    def test_reassignment_does_not_rewrite_history(self):
        self.run_command(apply=True, backup=self.backup)
        original = EditorAssignment.objects.get(
            article=self.article, editor=self.editor
        )
        existing, created = assign_editor(self.article, self.editor, "editor-in-chief")
        self.assertFalse(created)
        self.assertEqual(existing.pk, original.pk)
        self.assertEqual(existing.assigned, original.assigned)
        self.assertEqual(existing.editor_type, "editor")
        self.assertEqual(existing.editor_role_label, "Editor-in-Chief")
        new, created = assign_editor(self.article, self.chief, "editor-in-chief")
        self.assertTrue(created)
        self.assertEqual(new.editor_type, "editor")
