"""Enforced Sections/Licences permissions; draft stage policy is independent."""

from django.contrib.contenttypes.models import ContentType
from django.core.exceptions import PermissionDenied
from django.http import Http404
from django.test import RequestFactory, TestCase
from django.urls import reverse
from unittest.mock import patch
from core import gold_operation_permissions as ops
from core import role_permissions, views
from core.models import (
    Role,
    AccountRole,
    JournalRolePermission,
    JournalRolePermissionChange,
)
from submission import views as sub_views
from submission.models import Section, Licence
from utils import setting_handler
from utils.testing import helpers


class OperationPermissionsTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.press = helpers.create_press()
        cls.one, cls.two = helpers.create_journals()
        cls.one.workflow()
        cls.two.workflow()
        for slug in ("journal-manager", "author", "editor-in-chief", "section-editor"):
            Role.objects.get_or_create(
                slug=slug, defaults={"name": slug.replace("-", " ").title()}
            )
        cls.manager = helpers.create_user(
            "op-manager@example.com",
            ["journal-manager", "author"],
            cls.one,
            is_active=True,
        )
        cls.chief = helpers.create_user(
            "op-chief@example.com",
            ["editor-in-chief", "author"],
            cls.one,
            is_active=True,
        )
        cls.section_editor = helpers.create_user(
            "op-section@example.com", ["section-editor"], cls.one, is_active=True
        )
        cls.staff = helpers.create_user(
            "op-staff@example.com", ["author"], cls.one, is_active=True, is_staff=True
        )
        cls.foreign_chief = helpers.create_user(
            "op-other@example.com", ["editor-in-chief"], cls.two, is_active=True
        )
        cls.chief_role = Role.objects.get(slug="editor-in-chief")
        for j in (cls.one, cls.two):
            for group in ops.LEGACY_GROUPS:
                setting_handler.save_setting(
                    "permission", group, j, ["editor-in-chief", "journal-manager"]
                )
        cls.a = Section.objects.create(journal=cls.one, name="A", sequence=0)
        cls.b = Section.objects.create(journal=cls.one, name="B", sequence=1)
        cls.foreign = Section.objects.create(
            journal=cls.two, name="Foreign", sequence=1
        )
        cls.la = Licence.objects.create(
            journal=cls.one,
            name="LA",
            short_name="LA",
            url="https://example.com/a",
            order=0,
        )
        cls.lb = Licence.objects.create(
            journal=cls.one,
            name="LB",
            short_name="LB",
            url="https://example.com/b",
            order=1,
        )
        cls.lf = Licence.objects.create(
            journal=cls.two,
            name="LF",
            short_name="LF",
            url="https://example.com/f",
            order=1,
        )
        cls.lp = Licence.objects.create(
            press=cls.press,
            name="LP",
            short_name="LP",
            url="https://example.com/p",
            order=0,
        )

    def req(self, user=None, slug="editor-in-chief", journal=None, data=None):
        request = (
            RequestFactory().get("/")
            if data is None
            else RequestFactory().post("/", data)
        )
        request.user = user or self.chief
        request.journal = journal or self.one
        request.press = self.press
        request.repository = None
        request.site_type = request.journal
        request.model_content_type = ContentType.objects.get_for_model(request.journal)
        request.active_role_slug = slug
        request.journal_roles = list(
            AccountRole.objects.filter(
                user=request.user, journal=request.journal
            ).select_related("role")
        )
        request.session = {}
        return request

    def configure(self, group, *actions):
        ops.save_group(
            self.req(self.manager, "journal-manager"),
            group,
            [f"{group}.{action}" for action in actions],
        )

    def test_legacy_fallback_before_save(self):
        self.assertEqual(len(ops.CODES), 25)
        self.assertEqual(
            ops.allowed_operations(self.req(), "sections"), ops.group_codes("sections")
        )
        self.assertEqual(
            ops.allowed_operations(self.req(), "licenses"), ops.group_codes("licenses")
        )
        self.assertFalse(JournalRolePermission.objects.exists())

    def test_save_independent_groups_and_stage_codes(self):
        JournalRolePermission.objects.create(
            journal=self.one, role=self.chief_role, code="workflow.review"
        )
        self.configure("sections", "view", "edit")
        self.assertEqual(
            ops.allowed_operations(self.req(), "sections"),
            {"sections.view", "sections.edit"},
        )
        self.assertEqual(
            ops.allowed_operations(self.req(), "licenses"), ops.group_codes("licenses")
        )
        self.assertTrue(
            JournalRolePermission.objects.filter(code="workflow.review").exists()
        )
        self.assertEqual(JournalRolePermissionChange.objects.count(), 1)

    def test_empty_explicit_grants_do_not_fall_back(self):
        self.configure("sections")
        self.assertFalse(ops.allowed_operations(self.req(), "sections"))
        self.assertTrue(
            JournalRolePermission.objects.filter(code=ops.marker("sections")).exists()
        )

    def test_view_dependency_and_invalid_codes(self):
        for desired in (
            ["sections.delete"],
            ["licenses.view"],
            ["sections.view", "sections.view"],
        ):
            with self.assertRaises(PermissionDenied):
                ops.save_group(
                    self.req(self.manager, "journal-manager"), "sections", desired
                )
        self.assertFalse(JournalRolePermission.objects.exists())

    def test_protected_authority_and_active_role(self):
        self.configure("licenses")
        self.assertEqual(
            ops.allowed_operations(
                self.req(self.manager, "journal-manager"), "licenses"
            ),
            ops.group_codes("licenses"),
        )
        self.assertEqual(
            ops.allowed_operations(
                self.req(self.staff, "author", self.two), "licenses"
            ),
            ops.group_codes("licenses"),
        )
        for user, slug in (
            (self.manager, "author"),
            (self.chief, "author"),
            (self.section_editor, "section-editor"),
            (self.section_editor, "journal-manager"),
        ):
            self.assertFalse(ops.can_operation(self.req(user, slug), "licenses.view"))
        with self.assertRaises(PermissionDenied):
            ops.save_group(self.req(self.manager, "author"), "sections", [])

    def test_journal_isolation(self):
        self.configure("licenses", "view")
        self.assertFalse(ops.can_operation(self.req(), "licenses.edit"))
        other = self.req(self.foreign_chief, journal=self.two)
        self.assertTrue(ops.can_operation(other, "licenses.edit"))
        with self.assertRaises(PermissionDenied):
            ops.save_group(
                self.req(self.manager, "journal-manager", self.two), "licenses", []
            )
        self.assertFalse(ops.can_operation(self.req(journal=self.two), "licenses.view"))

    def test_chief_cannot_delegate_operational_permissions_or_use_legacy_post(self):
        with self.assertRaises(PermissionDenied):
            ops.save_group(self.req(), "licenses", ["licenses.view"])
        self.configure("sections", "view")
        with self.assertRaises(PermissionDenied):
            role_permissions.update_role_permissions(
                self.req(
                    self.manager,
                    "journal-manager",
                    data={"sections": "on", "licenses": "on"},
                ),
                slug="editor-in-chief",
            )
        self.assertFalse(ops.can_operation(self.req(), "sections.delete"))

    def test_section_view_only_denies_actions_and_hides_controls(self):
        self.configure("sections", "view")
        response = views.section_list(self.req())
        self.assertEqual(response.status_code, 200)
        self.assertNotContains(response, "Add New Section")
        self.assertNotContains(
            response,
            'href="%s"'
            % reverse("core_manager_section", kwargs={"section_id": self.a.pk}),
        )
        for callback, args, data in (
            (views.manage_section, (), None),
            (views.manage_section, (self.a.pk,), None),
            (views.section_list, (), {"delete": self.a.pk}),
            (views.section_articles, (self.a.pk,), None),
            (
                views.editorial_ordering,
                ("sections",),
                {"section[]": [self.a.pk, self.b.pk]},
            ),
        ):
            with self.assertRaises(PermissionDenied):
                callback(self.req(data=data), *args)

    def test_section_delete_cross_journal_denied(self):
        self.configure("sections", "view", "delete")
        with self.assertRaises(Http404):
            views.section_list(self.req(data={"delete": self.foreign.pk}))
        self.assertTrue(Section.objects.filter(pk=self.foreign.pk).exists())

    def test_section_reorder_requires_full_permutation(self):
        self.configure("sections", "view", "reorder")
        bad = views.editorial_ordering(
            self.req(data={"section[]": [self.b.pk, self.foreign.pk]}), "sections"
        )
        self.assertEqual(bad.status_code, 400)
        self.a.refresh_from_db()
        self.assertEqual(self.a.sequence, 0)
        ids = list(
            Section.objects.filter(journal=self.one)
            .order_by("-pk")
            .values_list("pk", flat=True)
        )
        ok = views.editorial_ordering(self.req(data={"section[]": ids}), "sections")
        self.assertEqual(ok.status_code, 200)
        self.assertEqual(Section.objects.get(pk=ids[0]).sequence, 0)

    def test_section_edit_cannot_set_sequence(self):
        self.configure("sections", "view", "edit")
        with self.assertRaises(PermissionDenied):
            views.manage_section(self.req(data={"sequence": "999"}), self.a.pk)
        self.a.refresh_from_db()
        self.assertEqual(self.a.sequence, 0)

    def test_license_view_only_denies_get_and_post_mutations(self):
        self.configure("licenses", "view")
        response = sub_views.licenses(self.req())
        self.assertEqual(response.status_code, 200)
        self.assertNotContains(response, "Add New License")
        self.assertNotContains(
            response,
            reverse("submission_delete_license", kwargs={"license_pk": self.la.pk}),
        )
        for callback, args, data in (
            (sub_views.licenses, (self.la.pk,), None),
            (sub_views.licenses, (), {"save": "1"}),
            (sub_views.licenses, (), {"order[]": [self.la.pk, self.lb.pk]}),
            (sub_views.delete_license, (self.la.pk,), None),
            (sub_views.delete_license, (self.la.pk,), {"delete": "1"}),
        ):
            with self.assertRaises(PermissionDenied):
                callback(self.req(data=data), *args)

    def test_license_edit_cannot_set_order(self):
        self.configure("licenses", "view", "edit")
        with self.assertRaises(PermissionDenied):
            sub_views.licenses(self.req(data={"save": "1", "order": "999"}), self.la.pk)
        self.la.refresh_from_db()
        self.assertEqual(self.la.order, 0)

    def test_license_reorder_rejects_mixed_actions_and_foreign_ids(self):
        self.configure("licenses", "view", "reorder")
        for payload in (
            {"save": "1", "order[]": [self.la.pk]},
            {"order[]": [self.la.pk, self.lf.pk]},
        ):
            self.assertEqual(
                sub_views.licenses(self.req(data=payload)).status_code, 400
            )
        self.la.refresh_from_db()
        self.assertEqual(self.la.order, 0)
        ids = list(
            Licence.objects.filter(journal=self.one)
            .order_by("-pk")
            .values_list("pk", flat=True)
        )
        self.assertEqual(
            sub_views.licenses(self.req(data={"order[]": ids})).status_code, 200
        )
        self.assertEqual(Licence.objects.get(pk=ids[0]).order, 0)

    def test_license_target_scope_and_press_scope(self):
        self.configure("licenses", "view", "edit", "delete")
        for obj in (self.lf, self.lp):
            with self.assertRaises(Http404):
                sub_views.licenses(self.req(), obj.pk)
            with self.assertRaises(Http404):
                sub_views.delete_license(self.req(data={"delete": "1"}), obj.pk)
        press_req = self.req(self.staff, "author")
        press_req.journal = None
        self.assertEqual(list(sub_views._scoped_licenses(press_req)), [self.lp])
        self.assertTrue(ops.can_operation(press_req, "licenses.delete"))

    def test_operation_matrix_renders_only_for_higher_management(self):
        request = self.req(self.manager, "journal-manager")
        response = ops.operation_matrix(request)
        self.assertContains(response, "ACTIVE POLICY")
        self.assertContains(response, "Inherited from existing permissions")
        self.assertContains(response, 'value="sections.reorder"')
        self.assertContains(response, 'value="licenses.delete"')
        with self.assertRaises(PermissionDenied):
            ops.operation_matrix(self.req())
        self.assertFalse(JournalRolePermission.objects.exists())

    @patch("submission.views.messages.add_message")
    def test_license_create_only_and_edit_only_are_independent(self, message):
        self.configure("licenses", "view", "create")
        data = {
            "save": "1",
            "name": "New licence",
            "short_name": "New",
            "url": "https://example.com/new",
            "available_for_submission": "on",
        }
        self.assertEqual(sub_views.licenses(self.req(data=data)).status_code, 302)
        created = Licence.objects.get(journal=self.one, name="New licence")
        self.assertEqual(created.order, 0)
        with self.assertRaises(PermissionDenied):
            sub_views.licenses(self.req(data=data), created.pk)
        self.configure("licenses", "view", "edit")
        data["name"] = "Changed licence"
        self.assertEqual(
            sub_views.licenses(self.req(data=data), created.pk).status_code, 302
        )
        created.refresh_from_db()
        self.assertEqual(created.name, "Changed licence")
        self.assertEqual(created.order, 0)
        with self.assertRaises(PermissionDenied):
            sub_views.licenses(self.req(data=data))

    @patch("submission.views.messages.add_message")
    def test_license_delete_grant_applies_only_to_requested_journal(self, message):
        self.configure("licenses", "view", "delete")
        self.assertEqual(
            sub_views.delete_license(
                self.req(data={"delete": "1"}), self.la.pk
            ).status_code,
            302,
        )
        self.assertFalse(Licence.objects.filter(pk=self.la.pk).exists())
        self.assertTrue(Licence.objects.filter(pk=self.lf.pk).exists())

    def test_operation_matrix_post_is_csrf_protected(self):
        req = self.req(
            self.manager,
            "journal-manager",
            data={"group": "sections", "permissions": ["sections.view"]},
        )
        self.assertEqual(ops.operation_matrix(req).status_code, 403)
        self.assertFalse(JournalRolePermission.objects.exists())

    @patch("core.views.messages.add_message")
    def test_delete_unused_section_requires_grant(self, message):
        self.configure("sections", "view", "delete")
        self.assertEqual(
            views.section_list(self.req(data={"delete": self.a.pk})).status_code, 302
        )
        self.assertFalse(Section.objects.filter(pk=self.a.pk).exists())
        self.assertTrue(Section.objects.filter(pk=self.foreign.pk).exists())

    def test_operation_matrix_save_request_is_audited(self):
        req = self.req(
            self.manager,
            "journal-manager",
            data={"group": "sections", "permissions": ["sections.view"]},
        )
        req._dont_enforce_csrf_checks = True  # separate test covers real CSRF rejection
        self.assertEqual(ops.operation_matrix(req).status_code, 302)
        self.assertEqual(
            ops.allowed_operations(self.req(), "sections"), {"sections.view"}
        )
        self.assertEqual(JournalRolePermissionChange.objects.count(), 1)

    def test_section_create_and_edit_permissions_are_independent(self):
        from core.forms import SectionForm

        request = self.req()
        form = SectionForm(request=request)
        payload = {
            "number_of_reviewers": "2",
            "public_submissions": "on",
            "is_filterable": "on",
            "indexing": "on",
        }
        # Include translated fields if present in the actual installed form.
        for field in form.fields:
            if field == "name" or field.startswith("name_"):
                payload[field] = "New section"
            elif field == "plural" or field.startswith("plural_"):
                payload[field] = "New sections"
        self.configure("sections", "view", "create")
        self.assertEqual(views.manage_section(self.req(data=payload)).status_code, 302)
        created = Section.objects.get(journal=self.one, name="New section")
        self.assertEqual(created.sequence, 0)
        with self.assertRaises(PermissionDenied):
            views.manage_section(self.req(), created.pk)
        self.configure("sections", "view", "edit")
        for field in list(payload):
            if field == "name" or field.startswith("name_"):
                payload[field] = "Edited section"
        self.assertEqual(
            views.manage_section(self.req(data=payload), created.pk).status_code, 302
        )
        created.refresh_from_db()
        self.assertEqual(created.name, "Edited section")
        self.assertEqual(created.sequence, 0)
        with self.assertRaises(PermissionDenied):
            views.manage_section(self.req())

    def test_view_articles_grant_exposes_only_current_journal_section_articles(self):
        helpers.create_article(
            self.one, section=self.a, title="Local manuscript for section"
        )
        helpers.create_article(
            self.two, section=self.a, title="Foreign cross-linked manuscript"
        )
        self.configure("sections", "view", "view_articles")
        response = views.section_articles(self.req(), self.a.pk)
        self.assertContains(response, "Local manuscript for section")
        self.assertNotContains(response, "Foreign cross-linked manuscript")
        with self.assertRaises(Http404):
            views.section_articles(self.req(), self.foreign.pk)
