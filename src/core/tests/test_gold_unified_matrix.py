from unittest.mock import patch

from django.contrib.contenttypes.models import ContentType
from django.core.exceptions import PermissionDenied
from django.http import Http404, HttpResponse
from django.test import RequestFactory, TestCase
from django.urls import reverse

from core import gold_custom_roles as custom, gold_operation_permissions as ops
from core import gold_workflow_operations as workflow
from core.models import AccountRole, JournalRolePermission, Role
from submission import models as sub, views as submission_views
from utils.testing import helpers


class UnifiedMatrixTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.press = helpers.create_press()
        cls.one, cls.two = helpers.create_journals()
        cls.one.workflow()
        cls.two.workflow()
        for slug in (
            "journal-manager",
            "editor-in-chief",
            "author",
            "reviewer",
            "editorial-board-member",
        ):
            Role.objects.get_or_create(slug=slug, defaults={"name": slug})
        cls.manager = helpers.create_user(
            "matrix-manager@example.com", ["journal-manager"], cls.one, is_active=True
        )
        cls.other_manager = helpers.create_user(
            "other-matrix@example.com", ["journal-manager"], cls.two, is_active=True
        )
        cls.worker = helpers.create_user(
            "matrix-worker@example.com", ["author", "reviewer"], cls.one, is_active=True
        )
        cls.license = helpers.create_licence(cls.one, "Local", "Local")
        cls.unassigned = helpers.create_article(
            cls.one,
            title="Unassigned local",
            stage=sub.STAGE_UNASSIGNED,
            license=cls.license,
            abstract="Original abstract",
        )
        cls.review = helpers.create_article(
            cls.one,
            title="Review local",
            stage=sub.STAGE_UNDER_REVIEW,
            license=cls.license,
            abstract="Original abstract",
        )
        cls.copyedit = helpers.create_article(
            cls.one, title="Copyediting local", stage=sub.STAGE_EDITOR_COPYEDITING
        )
        cls.production = helpers.create_article(
            cls.one, title="Production local", stage=sub.STAGE_TYPESETTING_PLUGIN
        )
        cls.draft = helpers.create_article(
            cls.one, title="Private draft", stage=sub.STAGE_UNSUBMITTED
        )
        cls.foreign = helpers.create_article(
            cls.two, title="Foreign confidential", stage=sub.STAGE_UNDER_REVIEW
        )

    def req(self, user=None, slug="journal-manager", journal=None, data=None):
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
        req.active_role_slug = slug
        req.active_role = Role.objects.get(slug=slug)
        req.journal_roles = list(
            AccountRole.objects.filter(
                user=req.user, journal=req.journal
            ).select_related("role")
        )
        req.session = {}
        req._dont_enforce_csrf_checks = True
        return req

    def role(self):
        role = custom.create_role(self.req(), "Custom workflow assistant")
        custom.change_membership(self.req(), role, self.worker, "assign")
        return role

    def actor(self, role, data=None):
        return self.req(self.worker, role.slug, data=data)

    def grant(self, role, stage="workflow_review", edit=False):
        codes = [stage + ".view"]
        if edit:
            codes.append(stage + ".edit_metadata")
        ops.save_group(self.req(), stage, codes, role.pk)

    def client_for(self, role):
        self.client.force_login(self.worker)
        session = self.client.session
        session["janeway_active_roles"] = {str(self.one.pk): role.slug}
        session.save()
        return self.client

    def test_new_role_in_same_matrix_and_foreign_role_not_listed(self):
        role = self.role()
        other = custom.create_role(
            self.req(self.other_manager, journal=self.two), "Foreign role"
        )
        response = ops.operation_matrix(self.req())
        self.assertContains(response, "Current Roles")
        self.assertContains(response, "Custom workflow assistant")
        self.assertNotContains(response, "Foreign role")
        for label in (
            "Submission",
            "Review",
            "Copyediting",
            "Production",
            "Sections",
            "Licences",
        ):
            self.assertContains(response, label)
        self.assertNotIn(
            other.pk,
            [
                r["role"].pk
                for r in ops.matrix_context(self.req())["rows"]
                if r.get("role")
            ],
        )
        self.assertFalse(JournalRolePermission.objects.filter(role=role).exists())

    def test_each_stage_queue_is_real_and_journal_scoped(self):
        role = self.role()
        actor = self.actor(role)
        for group, article in (
            ("workflow_submission", self.unassigned),
            ("workflow_review", self.review),
            ("workflow_copyediting", self.copyedit),
            ("workflow_production", self.production),
        ):
            with self.assertRaises(PermissionDenied):
                workflow.journal_queue(actor, group)
            self.grant(role, group)
            response = workflow.journal_queue(actor, group)
            self.assertContains(response, article.title)
            self.assertNotContains(response, "Foreign confidential")
            self.assertNotContains(response, "Private draft")
            self.assertEqual(response.status_code, 200)
            ops.save_group(self.req(), group, [], role.pk)
            with self.assertRaises(PermissionDenied):
                workflow.journal_queue(actor, group)

    def test_old_draft_grant_never_activates_stage(self):
        role = self.role()
        JournalRolePermission.objects.create(
            journal=self.one, role=role, code="workflow.review"
        )
        with self.assertRaises(PermissionDenied):
            workflow.journal_queue(self.actor(role), "workflow_review")

    def test_builtin_has_no_ceiling_for_registered_stage_actions(self):
        reviewer = Role.objects.get(slug="reviewer")
        self.grant(reviewer, "workflow_production", True)
        self.assertTrue(
            ops.can_operation(
                self.req(self.worker, "reviewer"), "workflow_production.edit_metadata"
            )
        )
        self.assertFalse(
            ops.can_operation(
                self.req(self.worker, "author"), "workflow_production.edit_metadata"
            )
        )

    def test_stage_toggle_keeps_actions_and_revokes_only_selected_group(self):
        role = self.role()
        self.grant(role, "workflow_review", True)
        self.grant(role, "workflow_submission")
        req = self.req(
            data={
                "action": "save_stage_visibility",
                "role_id": role.pk,
                "stage_group": ["workflow_review"],
                "visible_stage": ["workflow_review"],
            }
        )
        self.assertEqual(ops.operation_matrix(req).status_code, 302)
        self.assertTrue(
            ops.can_operation(self.actor(role), "workflow_review.edit_metadata")
        )
        req = self.req(
            data={
                "action": "save_stage_visibility",
                "role_id": role.pk,
                "stage_group": ["workflow_review"],
            }
        )
        self.assertEqual(ops.operation_matrix(req).status_code, 302)
        self.assertFalse(ops.can_operation(self.actor(role), "workflow_review.view"))
        self.assertTrue(ops.can_operation(self.actor(role), "workflow_submission.view"))

    def test_multigroup_save_is_atomic(self):
        role = self.role()
        req = self.req(
            data={
                "action": "save_role_permissions",
                "role_id": role.pk,
                "apply_group": ["workflow_review", "sections"],
                "permissions.workflow_review": "workflow_review.view",
                "permissions.sections": "sections.delete",
            }
        )
        with self.assertRaises(PermissionDenied):
            ops.operation_matrix(req)
        self.assertFalse(JournalRolePermission.objects.filter(role=role).exists())

    def test_protected_and_cross_journal_role_grant_denied(self):
        role = self.role()
        with self.assertRaises(Http404):
            ops.save_group(
                self.req(self.other_manager, journal=self.two),
                "workflow_review",
                ["workflow_review.view"],
                role.pk,
            )
        for slug in ("journal-manager", "editorial-board-member"):
            with self.assertRaises(PermissionDenied):
                self.grant(Role.objects.get(slug=slug))

    def test_actual_http_route_and_active_role_switch(self):
        role = self.role()
        client = self.client_for(role)
        url = reverse("core_gold_workflow_queue", kwargs={"stage": "workflow_review"})
        self.assertEqual(client.get(url).status_code, 403)
        self.grant(role)
        self.assertContains(client.get(url), "Review local")
        self.assertEqual(client.get(reverse("review_home")).status_code, 403)
        session = client.session
        session["janeway_active_roles"] = {str(self.one.pk): "author"}
        session.save()
        self.assertEqual(client.get(url).status_code, 403)

    def test_metadata_permission_is_checked_in_native_view(self):
        role = self.role()
        actor = self.actor(role)
        self.grant(role)
        with self.assertRaises(PermissionDenied):
            submission_views.edit_metadata(actor, self.review.pk)
        self.grant(role, edit=True)
        self.assertEqual(
            submission_views.edit_metadata(actor, self.review.pk).status_code, 200
        )
        with self.assertRaises(Http404):
            submission_views.edit_metadata(actor, self.foreign.pk)
        with self.assertRaises(PermissionDenied):
            submission_views.edit_metadata(actor, self.unassigned.pk)
        with self.assertRaises(PermissionDenied):
            submission_views.edit_metadata(actor, self.draft.pk)
        ops.save_group(self.req(), "workflow_review", [], role.pk)
        with self.assertRaises(PermissionDenied):
            submission_views.edit_metadata(actor, self.review.pk)

    def test_mutation_permission_and_native_form_write(self):
        role = self.role()
        self.grant(role, edit=True)
        data = {
            "metadata": "1",
            "title": "Corrected title",
            "abstract": "Corrected abstract",
            "section": str(self.review.section_id),
            "license": str(self.license.pk),
            "language": "eng",
            "non_specialist_summary": "Summary",
        }
        actor = self.actor(role, data=data)
        with patch("submission.views.messages.add_message"):
            response = submission_views.edit_metadata(actor, self.review.pk)
        self.assertEqual(
            response.status_code,
            302,
            "Native metadata form must accept the test mutation",
        )
        self.review.refresh_from_db()
        self.assertEqual(self.review.title, "Corrected title")
        self.assertEqual(self.review.stage, sub.STAGE_UNDER_REVIEW)
        ops.save_group(self.req(), "workflow_review", ["workflow_review.view"], role.pk)
        data["title"] = "Unauthorized edit"
        with self.assertRaises(PermissionDenied):
            submission_views.edit_metadata(self.actor(role, data=data), self.review.pk)
        self.review.refresh_from_db()
        self.assertEqual(self.review.title, "Corrected title")

    def test_conflict_of_interest_and_no_unregistered_urls(self):
        role = self.role()
        self.grant(role, edit=True)
        self.review.owner = self.worker
        self.review.save()
        with self.assertRaises(PermissionDenied):
            submission_views.edit_metadata(self.actor(role), self.review.pk)
        client = self.client_for(role)
        self.assertEqual(
            client.get(
                reverse("review_in_review", kwargs={"article_id": self.review.pk})
            ).status_code,
            403,
        )
        self.assertEqual(
            client.get(reverse("core_manager_role_workflow")).status_code, 403
        )

    def test_unrelated_native_role_cannot_borrow_production_membership(self):
        production, _ = Role.objects.get_or_create(
            slug="production", defaults={"name": "Production"}
        )
        AccountRole.objects.get_or_create(
            user=self.worker, role=production, journal=self.one
        )
        with self.assertRaises(PermissionDenied):
            submission_views.edit_metadata(
                self.req(self.worker, "author"), self.review.pk
            )
        ops.save_group(self.req(), "workflow_review", [], production.pk)
        with self.assertRaises(PermissionDenied):
            submission_views.edit_metadata(
                self.req(self.worker, "production"), self.review.pk
            )
