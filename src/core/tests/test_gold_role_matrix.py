"""Draft policy safety, Press scope, journal isolation, and bounded delegation."""

from types import SimpleNamespace

from django.core.exceptions import PermissionDenied
from django.contrib.contenttypes.models import ContentType
from django.test import TestCase, RequestFactory
from django.urls import reverse

from core import gold_workflow_role_matrix as matrix
from core.gold_role_policy import ROLE_PROFILES, STAGES, CONFIGURED, DELEGATE_CODE
from core.models import (
    AccountRole,
    Role,
    JournalRolePermission,
    JournalRolePermissionChange,
)
from utils.testing import helpers


class RoleMatrixTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.press = helpers.create_press()
        cls.one, cls.two = helpers.create_journals()
        for slug, (name, _, _, _) in ROLE_PROFILES.items():
            if slug != "journal-staff":
                Role.objects.get_or_create(slug=slug, defaults={"name": name})
        cls.manager = helpers.create_user(
            "matrix-manager@testing.example",
            ["journal-manager", "author"],
            cls.one,
            is_active=True,
        )
        cls.chief = helpers.create_user(
            "matrix-chief@testing.example", ["editor-in-chief"], cls.one, is_active=True
        )
        cls.staff = helpers.create_user(
            "matrix-staff@testing.example",
            ["author"],
            cls.one,
            is_active=True,
            is_staff=True,
        )
        cls.board = helpers.create_user(
            "matrix-board@testing.example",
            ["editorial-board-member"],
            cls.one,
            is_active=True,
        )
        cls.reviewer = Role.objects.get(slug="reviewer")
        cls.editor = Role.objects.get(slug="editor-in-chief")

    def request(self, user, slug, journal=None):
        return SimpleNamespace(
            user=user,
            active_role_slug=slug,
            journal=journal or self.one,
            press=self.press,
        )

    def manager_request(self):
        return self.request(self.manager, "journal-manager")

    def test_catalogue_and_protected_virtual_staff(self):
        rows = matrix.matrix_context(self.manager_request())["rows"]
        self.assertEqual(len(rows), 13)
        staff = rows[0]
        self.assertEqual(staff["slug"], "journal-staff")
        self.assertEqual(staff["scope"], "Whole Press")
        self.assertIsNone(staff["role"])
        self.assertFalse(staff["can_edit"])
        self.assertFalse(Role.objects.filter(slug="journal-staff").exists())
        self.assertNotIn("editor", ROLE_PROFILES)
        self.assertNotIn("publisher", ROLE_PROFILES)
        self.assertNotIn("technical-editor", ROLE_PROFILES)
        board = next(row for row in rows if row["slug"] == "editorial-board-member")
        self.assertFalse(board["can_edit"])
        self.assertFalse(any(s["checked"] for s in board["stages"]))
        self.assertFalse(JournalRolePermission.objects.exists())

    def test_staff_across_press_journals_without_membership(self):
        for journal in (self.one, self.two):
            req = self.request(self.staff, "author", journal)
            self.assertEqual(matrix.authority(req)[0], "journal-staff")
            matrix.save_stage_assignment(req, self.reviewer.pk, ["review"])
        self.assertEqual(
            JournalRolePermissionChange.objects.filter(
                actor_role="journal-staff"
            ).count(),
            2,
        )
        self.assertFalse(
            AccountRole.objects.filter(user=self.staff, journal=self.two).exists()
        )

    def test_manager_cannot_cross_journal_or_use_inactive_role(self):
        for request in (
            self.request(self.manager, "journal-manager", self.two),
            self.request(self.manager, "author"),
            self.request(self.board, "journal-manager"),
        ):
            with self.assertRaises(PermissionDenied):
                matrix.matrix_context(request)

    def test_protected_rows_and_unmapped_roles_cannot_be_saved(self):
        for slug in (
            "journal-manager",
            "editorial-board-member",
            "reader",
            "journal-staff",
            "technical-editor",
        ):
            role, _ = Role.objects.get_or_create(slug=slug, defaults={"name": slug})
            with self.assertRaises(PermissionDenied):
                matrix.save_stage_assignment(self.manager_request(), role.pk, [])
        self.assertFalse(JournalRolePermission.objects.exists())

    def test_scope_ceiling_and_duplicate_inputs(self):
        for stages in (["production"], ["review", "review"], ["unknown"]):
            with self.assertRaises(PermissionDenied):
                matrix.save_stage_assignment(
                    self.manager_request(), self.reviewer.pk, stages
                )
        self.assertFalse(JournalRolePermission.objects.exists())

    def test_save_empty_is_distinct_from_unsaved_proposal(self):
        req = self.manager_request()
        matrix.save_stage_assignment(req, self.reviewer.pk, ["review"])
        self.assertEqual(
            matrix.codes(self.one, self.reviewer), {CONFIGURED, "workflow.review"}
        )
        matrix.save_stage_assignment(req, self.reviewer.pk, [])
        self.assertEqual(matrix.codes(self.one, self.reviewer), {CONFIGURED})
        self.assertEqual(matrix.codes(self.two, self.reviewer), set())
        row = next(
            row
            for row in matrix.matrix_context(req)["rows"]
            if row["slug"] == "reviewer"
        )
        self.assertTrue(row["configured"])
        self.assertFalse(any(s["checked"] for s in row["stages"]))
        self.assertEqual(JournalRolePermissionChange.objects.count(), 2)

    def test_chief_delegation_is_explicit_and_bounded(self):
        req = self.request(self.chief, "editor-in-chief")
        with self.assertRaises(PermissionDenied):
            matrix.matrix_context(req)
        matrix.save_stage_assignment(
            self.manager_request(), self.editor.pk, ["review"], True
        )
        self.assertIn(DELEGATE_CODE, matrix.codes(self.one, self.editor))
        matrix.save_stage_assignment(req, self.reviewer.pk, ["review"])
        author = Role.objects.get(slug="author")
        matrix.save_stage_assignment(req, author.pk, ["review"])
        self.assertEqual(
            matrix.codes(self.one, author), {CONFIGURED, "workflow.review"}
        )
        with self.assertRaises(PermissionDenied):
            matrix.save_stage_assignment(req, author.pk, ["production"])
        with self.assertRaises(PermissionDenied):
            matrix.save_stage_assignment(req, self.editor.pk, [])
        with self.assertRaises(PermissionDenied):
            matrix.save_stage_assignment(req, self.reviewer.pk, ["review"], True)
        matrix.save_stage_assignment(
            self.manager_request(), self.editor.pk, ["review"], False
        )
        with self.assertRaises(PermissionDenied):
            matrix.matrix_context(req)

    def test_legacy_permission_codes_preserved(self):
        JournalRolePermission.objects.create(
            journal=self.one, role=self.reviewer, code="legacy.example"
        )
        matrix.save_stage_assignment(
            self.manager_request(), self.reviewer.pk, ["review"]
        )
        self.assertIn("legacy.example", matrix.codes(self.one, self.reviewer))

    def test_ambiguous_role_denied(self):
        Role.objects.create(slug="reviewer", name="Duplicate reviewer")
        with self.assertRaises(PermissionDenied):
            matrix.save_stage_assignment(
                self.manager_request(), self.reviewer.pk, ["review"]
            )

    def test_no_operational_account_changes(self):
        before = list(
            AccountRole.objects.order_by("pk").values_list(
                "pk", "role_id", "journal_id", "user_id"
            )
        )
        matrix.save_stage_assignment(
            self.manager_request(), self.editor.pk, list(STAGES), True
        )
        self.assertEqual(
            before,
            list(
                AccountRole.objects.order_by("pk").values_list(
                    "pk", "role_id", "journal_id", "user_id"
                )
            ),
        )
        self.manager.refresh_from_db()
        self.assertFalse(self.manager.is_staff)

    def test_csrf_required_for_post(self):
        request = RequestFactory().post(
            reverse("core_manager_role_workflow"),
            {"role_id": self.reviewer.pk, "stages": ["review"]},
        )
        request.user, request.journal, request.press = (
            self.manager,
            self.one,
            self.press,
        )
        request.active_role_slug = "journal-manager"
        self.assertEqual(matrix.workflow_role_matrix(request).status_code, 403)
        self.assertFalse(JournalRolePermission.objects.exists())

    def test_matrix_renders_and_does_not_save_on_get(self):
        request = RequestFactory().get(reverse("core_manager_role_workflow"))
        request.user, request.journal, request.press = (
            self.manager,
            self.one,
            self.press,
        )
        request.active_role_slug = "journal-manager"
        request.repository = None
        request.site_type = self.one
        request.model_content_type = ContentType.objects.get_for_model(self.one)
        request.journal_roles = list(
            AccountRole.objects.filter(
                user=self.manager, journal=self.one
            ).select_related("role")
        )
        request.session = {}
        response = matrix.workflow_role_matrix(request)
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "DRAFT POLICY")
        self.assertContains(response, "Whole Press")
        self.assertContains(response, "Editorial Board Member")
        self.assertContains(response, "Proposed (not saved)")
        self.assertFalse(JournalRolePermission.objects.exists())
