from types import SimpleNamespace
from unittest.mock import patch

from django.core.exceptions import PermissionDenied, ValidationError
from django.http import Http404
from django.test import RequestFactory, TestCase
from django.contrib.contenttypes.models import ContentType
from django.urls import reverse

from core import gold_operation_permissions as ops
from core import gold_custom_roles as custom
from core import views
from core.middleware import ActiveRoleMiddleware
from core.models import AccountRole, JournalRolePermission, Role
from submission import views as submission_views
from submission.models import Section, Licence
from utils.testing import helpers


class CustomRoleTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.press = helpers.create_press()
        cls.one, cls.two = helpers.create_journals()
        cls.one.workflow()
        cls.two.workflow()
        for slug in (
            "editor-in-chief",
            "journal-manager",
            "author",
            "reviewer",
            "editorial-board-member",
        ):
            Role.objects.get_or_create(
                slug=slug, defaults={"name": slug.replace("-", " ").title()}
            )
        cls.manager = helpers.create_user(
            "custom-manager@example.com", ["journal-manager"], cls.one, is_active=True
        )
        cls.manager_two = helpers.create_user(
            "custom-manager-two@example.com",
            ["journal-manager"],
            cls.two,
            is_active=True,
        )
        cls.chief = helpers.create_user(
            "custom-chief@example.com", ["editor-in-chief"], cls.one, is_active=True
        )
        cls.account = helpers.create_user(
            "custom-member@example.com", ["author", "reviewer"], cls.one, is_active=True
        )
        cls.foreign = Section.objects.create(journal=cls.two, name="Other")
        cls.section = Section.objects.create(journal=cls.one, name="Local")

    def request(self, user=None, role="journal-manager", journal=None, data=None):
        req = (
            RequestFactory().get("/")
            if data is None
            else RequestFactory().post("/", data)
        )
        req.user = user or self.manager
        req.journal = journal or self.one
        req.press, req.repository = self.press, None
        req.site_type = req.journal
        req.model_content_type = ContentType.objects.get_for_model(req.journal)
        req.active_role_slug = role
        req.active_role = Role.objects.filter(slug=role).first()
        req.journal_roles = list(
            AccountRole.objects.filter(
                user=req.user, journal=req.journal
            ).select_related("role")
        )
        req.session = {}
        return req

    def make_role(self):
        role = custom.create_role(self.request(), "Journal Operations Assistant")
        custom.change_membership(self.request(), role, self.account, "assign")
        return role

    def test_create_scoped_role_no_grants_or_staff_flags(self):
        role = self.make_role()
        self.assertEqual(role.journal_id, self.one.pk)
        self.assertIn(role, custom.roles_for_journal(self.one))
        self.assertNotIn(role, custom.roles_for_journal(self.two))
        self.assertFalse(JournalRolePermission.objects.filter(role=role).exists())
        self.assertFalse(
            ops.can_operation(self.request(self.account, role.slug), "sections.view")
        )
        self.account.refresh_from_db()
        self.assertFalse(self.account.is_staff)

    def test_same_name_in_two_journals_has_distinct_id(self):
        one = self.make_role()
        two = custom.create_role(
            self.request(self.manager_two, journal=self.two), one.name
        )
        self.assertNotEqual(one.slug, two.slug)
        with self.assertRaises(PermissionDenied):
            custom.create_role(self.request(), one.name)

    def test_editor_cannot_create_or_change_permission(self):
        role = self.make_role()
        req = self.request(self.chief, "editor-in-chief")
        with self.assertRaises(PermissionDenied):
            custom.create_role(req, "Not allowed")
        with self.assertRaises(PermissionDenied):
            ops.save_group(req, "sections", ["sections.view"], role.pk)
        with self.assertRaises(PermissionDenied):
            custom.require_membership_change(req, role, self.one)

    def test_custom_role_assignment_scope_and_model_guard(self):
        role = self.make_role()
        with self.assertRaises(PermissionDenied):
            custom.change_membership(
                self.request(self.manager_two, journal=self.two),
                role,
                self.account,
                "assign",
            )
        with self.assertRaises(ValidationError):
            AccountRole.objects.create(journal=self.two, role=role, user=self.account)
        with self.assertRaises(PermissionDenied):
            custom.require_membership_change(self.request(), role, self.two)
        with self.assertRaises(Http404):
            ops.save_group(
                self.request(self.manager_two, journal=self.two),
                "sections",
                ["sections.view"],
                role.pk,
            )

    def test_custom_role_effective_view_and_revoke(self):
        role = self.make_role()
        actor = self.request(self.account, role.slug)
        with self.assertRaises(PermissionDenied):
            views.section_list(actor)
        ops.save_group(self.request(), "sections", ["sections.view"], role.pk)
        self.assertEqual(views.section_list(actor).status_code, 200)
        self.assertFalse(
            ops.can_operation(self.request(self.account, "reviewer"), "sections.view")
        )
        with self.assertRaises(PermissionDenied):
            views.manage_section(actor, self.section.pk)
        ops.save_group(self.request(), "sections", [], role.pk)
        with self.assertRaises(PermissionDenied):
            views.section_list(actor)

    def test_builtin_reviewer_can_receive_non_native_operation(self):
        reviewer = Role.objects.get(slug="reviewer")
        ops.save_group(self.request(), "licenses", ["licenses.view"], reviewer.pk)
        req = self.request(self.account, "reviewer")
        self.assertTrue(ops.can_operation(req, "licenses.view"))
        self.assertEqual(submission_views.licenses(req).status_code, 200)
        self.assertFalse(ops.can_operation(req, "licenses.edit"))

    def test_custom_section_reorder_real_write_and_cross_journal_denial(self):
        role = self.make_role()
        section = Section.objects.create(journal=self.one, name="Second", sequence=2)
        ops.save_group(
            self.request(), "sections", ["sections.view", "sections.reorder"], role.pk
        )
        # Janeway creates an Article section for every new journal.
        # Submit the full permutation, including that section.
        other_ids = list(
            Section.objects.filter(journal=self.one)
            .exclude(
                pk=section.pk,
            )
            .order_by("pk")
            .values_list("pk", flat=True)
        )
        order = [section.pk, *other_ids]
        self.assertIn(self.section.pk, other_ids)
        success = self.request(self.account, role.slug, data={"section[]": order})
        self.assertEqual(views.editorial_ordering(success, "sections").status_code, 200)
        self.assertEqual(
            list(
                Section.objects.filter(journal=self.one)
                .order_by(
                    "sequence",
                )
                .values_list("pk", flat=True)
            ),
            order,
        )
        # Supply the correct number of distinct IDs but swap in a foreign one.
        before = list(Section.objects.order_by("pk").values_list("pk", "sequence"))
        bad_order = order[:-1] + [self.foreign.pk]
        bad = self.request(self.account, role.slug, data={"section[]": bad_order})
        self.assertEqual(views.editorial_ordering(bad, "sections").status_code, 400)
        self.assertEqual(
            list(Section.objects.order_by("pk").values_list("pk", "sequence")), before
        )

    def test_custom_role_licence_removal_real_write(self):
        role = self.make_role()
        license = Licence.objects.create(
            journal=self.one,
            name="Local",
            short_name="Local",
            url="https://example.com/cc",
            order=1,
        )
        foreign = Licence.objects.create(
            journal=self.two,
            name="Foreign",
            short_name="Foreign",
            url="https://example.com/cc",
            order=1,
        )
        ops.save_group(
            self.request(), "licenses", ["licenses.view", "licenses.delete"], role.pk
        )
        actor = self.request(self.account, role.slug, data={"delete": "1"})
        actor._dont_enforce_csrf_checks = True
        with self.assertRaises(Http404):
            submission_views.delete_license(actor, foreign.pk)
        with patch("submission.views.messages.add_message"):
            result = submission_views.delete_license(actor, license.pk)
            self.assertEqual(result.status_code, 302)
        self.assertFalse(Licence.objects.filter(pk=license.pk).exists())
        self.assertTrue(Licence.objects.filter(pk=foreign.pk).exists())

    def test_active_role_middleware_requires_real_membership_and_denies_unconnected_routes(
        self,
    ):
        role = self.make_role()
        req = self.request(self.account, role.slug)
        req.session["janeway_active_roles"] = {str(self.one.pk): role.slug}
        ActiveRoleMiddleware.process_request(req)
        self.assertEqual(req.active_role_slug, role.slug)
        req.resolver_match = SimpleNamespace(url_name="review_in_review")
        with self.assertRaises(PermissionDenied):
            ActiveRoleMiddleware.process_view(req, None, (), {})
        req.resolver_match = SimpleNamespace(url_name="core_manager_sections")
        self.assertIsNone(ActiveRoleMiddleware.process_view(req, None, (), {}))
        custom.change_membership(self.request(), role, self.account, "remove")
        with self.assertRaises(PermissionDenied):
            ActiveRoleMiddleware.process_view(req, None, (), {})

    def test_protected_roles_and_view_dependency(self):
        for slug in ("journal-manager", "editorial-board-member"):
            with self.assertRaises(PermissionDenied):
                ops.save_group(
                    self.request(), "sections", [], Role.objects.get(slug=slug).pk
                )
        role = self.make_role()
        with self.assertRaises(PermissionDenied):
            ops.save_group(self.request(), "sections", ["sections.edit"], role.pk)

    def test_membership_removal_preserves_other_roles(self):
        role = self.make_role()
        custom.change_membership(self.request(), role, self.account, "remove")
        self.assertFalse(
            AccountRole.objects.filter(role=role, user=self.account).exists()
        )
        self.assertTrue(
            AccountRole.objects.filter(
                user=self.account, role__slug="author", journal=self.one
            ).exists()
        )

    def test_active_matrix_renders_creation_and_grants_not_draft(self):
        role = self.make_role()
        req = self.request()
        req.GET = req.GET.copy()
        req.GET["role_id"] = str(role.pk)
        response = ops.operation_matrix(req)
        self.assertContains(response, "Create Role")
        self.assertContains(response, "Assign Role")
        self.assertContains(response, 'value="sections.edit"')
        self.assertNotContains(response, "Save stages")
        self.assertFalse(JournalRolePermission.objects.filter(role=role).exists())

    def test_csrf_required_on_creation(self):
        resp = ops.operation_matrix(
            self.request(data={"action": "create_role", "name": "New"})
        )
        self.assertEqual(resp.status_code, 403)

    def test_http_permissions_follow_selected_custom_role(self):
        role = self.make_role()
        self.client.force_login(self.account)
        session = self.client.session
        session["janeway_active_roles"] = {str(self.one.pk): role.slug}
        session.save()
        url = reverse("core_manager_sections")
        self.assertEqual(self.client.get(url).status_code, 403)
        ops.save_group(self.request(), "sections", ["sections.view"], role.pk)
        self.assertEqual(self.client.get(url).status_code, 200)
        self.assertEqual(
            self.client.get(reverse("core_manager_section_add")).status_code, 403
        )
        self.assertEqual(self.client.get(reverse("review_home")).status_code, 403)
        ops.save_group(self.request(), "sections", [], role.pk)
        self.assertEqual(self.client.get(url).status_code, 403)
