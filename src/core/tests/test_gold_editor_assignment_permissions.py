from unittest.mock import patch

from django.contrib.contenttypes.models import ContentType
from django.core.exceptions import PermissionDenied
from django.http import Http404
from django.test import Client, RequestFactory, TestCase
from django.urls import reverse

from core import gold_custom_roles as custom, gold_operation_permissions as ops
from core import gold_editor_assignment_permissions as actions
from core.models import AccountRole, JournalRolePermission, Role
from review import models as review, views
from submission import models as sub
from utils.testing import helpers


class EditorAssignmentPermissionTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.press = helpers.create_press()
        cls.one, cls.two = helpers.create_journals()
        cls.one.workflow()
        cls.two.workflow()
        for slug in (
            "journal-manager",
            "editor-in-chief",
            "section-editor",
            "author",
            "reviewer",
        ):
            Role.objects.get_or_create(slug=slug, defaults={"name": slug})
        cls.manager = helpers.create_user(
            "assign-manager@example.com", ["journal-manager"], cls.one, is_active=True
        )
        cls.chief = helpers.create_user(
            "assign-chief@example.com",
            ["editor-in-chief", "author"],
            cls.one,
            is_active=True,
        )
        cls.section = helpers.create_user(
            "assign-section@example.com", ["section-editor"], cls.one, is_active=True
        )
        cls.worker = helpers.create_user(
            "assign-worker@example.com", ["author", "reviewer"], cls.one, is_active=True
        )
        cls.foreign_editor = helpers.create_user(
            "foreign-editor@example.com", ["editor-in-chief"], cls.two, is_active=True
        )
        cls.unassigned = helpers.create_article(
            cls.one, title="Local editorial workflow", stage=sub.STAGE_UNASSIGNED
        )
        cls.review_article = helpers.create_article(
            cls.one, title="Review editorial workflow", stage=sub.STAGE_UNDER_REVIEW
        )
        cls.foreign = helpers.create_article(cls.two, stage=sub.STAGE_UNASSIGNED)
        cls.closed = helpers.create_article(cls.one, stage=sub.STAGE_PUBLISHED)

    def req(self, user=None, slug="journal-manager", journal=None, data=None):
        req = (
            RequestFactory().get("/")
            if data is None
            else RequestFactory().post("/", data)
        )
        req._dont_enforce_csrf_checks = True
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
        return req

    def make_role(self):
        role = custom.create_role(self.req(), "Editorial workflow coordinator")
        custom.change_membership(self.req(), role, self.worker, "assign")
        return role

    def actor(self, role, data=None):
        return self.req(self.worker, role.slug, data=data)

    def grant(self, role, *permissions, group="workflow_submission"):
        ops.save_group(
            self.req(),
            group,
            [group + ".view", *(group + "." + p for p in permissions)],
            role.pk,
        )

    def assign(self, role, article=None, target=None, kind="section-editor"):
        article = article or self.unassigned
        target = target or self.section
        with patch("review.views.messages.add_message"):
            return views.assign_editor(
                self.actor(role, data={}), article.pk, target.pk, kind
            )

    def assignment(self, article=None, user=None):
        return review.EditorAssignment.objects.create(
            article=article or self.unassigned,
            editor=user or self.section,
            editor_type="section-editor",
        )

    def test_custom_assignment_real_write_and_independent_permissions(self):
        role = self.make_role()
        with self.assertRaises(PermissionDenied):
            self.assign(role)
        self.grant(role, "assign_editor")
        response = self.assign(role)
        self.assertEqual(response.status_code, 302)
        self.assertIn(
            reverse(
                "core_gold_editor_assignments",
                kwargs={"article_id": self.unassigned.pk},
            ),
            response.url,
        )
        assignment = review.EditorAssignment.objects.get(
            article=self.unassigned, editor=self.section
        )
        self.assertEqual(assignment.editor_type, "section-editor")
        self.assertFalse(assignment.notified)
        with self.assertRaises(PermissionDenied):
            views.assignment_notification(
                self.actor(role), self.unassigned.pk, self.section.pk
            )
        with self.assertRaises(PermissionDenied):
            views.unassign_editor(self.actor(role), self.unassigned.pk, self.section.pk)
        self.grant(role)
        with self.assertRaises(PermissionDenied):
            self.assign(role, target=self.chief, kind="editor-in-chief")

    def test_same_account_cannot_receive_duplicate_editorial_assignments(self):
        role = self.make_role()
        self.grant(role, "assign_editor")
        AccountRole.objects.get_or_create(
            journal=self.one,
            user=self.section,
            role=Role.objects.get(slug="editor-in-chief"),
        )
        self.assign(role, kind="section-editor")
        self.assign(role, kind="editor-in-chief")
        self.assertEqual(
            review.EditorAssignment.objects.filter(
                article=self.unassigned, editor=self.section
            ).count(),
            1,
        )

    def test_stage_and_journal_boundary_and_actual_target_role(self):
        role = self.make_role()
        self.grant(role, "assign_editor")
        with self.assertRaises(Http404):
            self.assign(role, article=self.foreign)
        with self.assertRaises(PermissionDenied):
            self.assign(role, article=self.review_article)
        with self.assertRaises(PermissionDenied):
            self.assign(role, article=self.closed)
        self.assign(role, target=self.foreign_editor, kind="editor-in-chief")
        self.assign(role, target=self.chief, kind="section-editor")
        self.assertFalse(review.EditorAssignment.objects.exists())
        self.grant(role, "assign_editor", group="workflow_review")
        self.assertEqual(
            self.assign(role, article=self.review_article).status_code, 302
        )
        self.assertTrue(
            review.EditorAssignment.objects.filter(
                article=self.review_article, editor=self.section
            ).exists()
        )

    def test_coi_actor_and_target_blocked(self):
        role = self.make_role()
        self.grant(role, "assign_editor")
        self.unassigned.owner = self.worker
        self.unassigned.save()
        with self.assertRaises(PermissionDenied):
            self.assign(role)
        self.unassigned.owner = self.section
        self.unassigned.save()
        with self.assertRaises(PermissionDenied):
            self.assign(role)

    def test_notify_uses_native_event_only_with_grant(self):
        role = self.make_role()
        assignment = self.assignment()
        data = {"subject": "Test notification", "body": "<p>Lab only</p>"}
        with self.assertRaises(PermissionDenied):
            views.assignment_notification(
                self.actor(role, data=data), self.unassigned.pk, self.section.pk
            )
        self.grant(role, "notify_editor")
        with patch("review.views.event_logic.Events.raise_event") as event:
            response = views.assignment_notification(
                self.actor(role, data=data), self.unassigned.pk, self.section.pk
            )
        self.assertEqual(response.status_code, 302)
        event.assert_called_once()
        self.assertEqual(event.call_args.kwargs["editor_assignment"], assignment)
        self.assertEqual(
            event.call_args.args[0],
            views.event_logic.Events.ON_EDITOR_MANUALLY_ASSIGNED,
        )

    def test_remove_uses_actual_assignment_and_native_event(self):
        role = self.make_role()
        assignment = self.assignment()
        data = {"subject": "Remove test", "body": "<p>Lab only</p>", "skip": "1"}
        with self.assertRaises(PermissionDenied):
            views.unassign_editor(
                self.actor(role, data=data), self.unassigned.pk, self.section.pk
            )
        self.grant(role, "remove_editor")
        with patch("review.views.event_logic.Events.raise_event") as event:
            response = views.unassign_editor(
                self.actor(role, data=data), self.unassigned.pk, self.section.pk
            )
        self.assertEqual(response.status_code, 302)
        event.assert_called_once()
        self.assertFalse(
            review.EditorAssignment.objects.filter(pk=assignment.pk).exists()
        )

    def test_previous_queue_grant_does_not_silently_revoke_native_editors(self):
        role = Role.objects.get(slug="editor-in-chief")
        # Exact previous release data: no editor action activation marker.
        for code in (ops.marker("workflow_submission"), "workflow_submission.view"):
            JournalRolePermission.objects.create(journal=self.one, role=role, code=code)
        actor = self.req(self.chief, role.slug)
        self.assertTrue(
            actions.editor_action_allowed(actor, self.unassigned, "assign_editor")
        )
        self.assertTrue(
            ops.legacy_editor_actions(self.one, role, "workflow_submission")
        )
        self.grant(role)
        self.assertFalse(
            actions.editor_action_allowed(actor, self.unassigned, "assign_editor")
        )
        self.assertFalse(
            ops.legacy_editor_actions(self.one, role, "workflow_submission")
        )
        self.assertFalse(
            actions.editor_action_allowed(
                self.req(self.chief, "author"), self.unassigned, "assign_editor"
            )
        )

    def test_role_stage_toggle_revokes_only_configured_actions(self):
        role = self.make_role()
        self.grant(role, "assign_editor", "remove_editor", "notify_editor")
        self.grant(role, "assign_editor", group="workflow_review")
        req = self.req(
            data={
                "action": "save_stage_visibility",
                "role_id": role.pk,
                "stage_group": "workflow_submission",
            }
        )
        self.assertEqual(ops.operation_matrix(req).status_code, 302)
        self.assertFalse(
            actions.editor_action_allowed(
                self.actor(role), self.unassigned, "assign_editor"
            )
        )
        self.assertTrue(
            actions.editor_action_allowed(
                self.actor(role), self.review_article, "assign_editor"
            )
        )

    def test_real_http_post_and_active_role_and_csrf(self):
        role = self.make_role()
        self.grant(role, "assign_editor")
        self.client.force_login(self.worker)
        session = self.client.session
        session["janeway_active_roles"] = {str(self.one.pk): role.slug}
        session.save()
        url = reverse(
            "review_assign_editor",
            args=[self.unassigned.pk, self.section.pk, "section-editor"],
        )
        self.assertEqual(self.client.get(url).status_code, 405)
        self.assertContains(
            self.client.get(
                reverse(
                    "core_gold_editor_assignments",
                    kwargs={"article_id": self.unassigned.pk},
                )
            ),
            "Assign an editor",
        )
        csrf_client = Client(enforce_csrf_checks=True)
        csrf_client.cookies.update(self.client.cookies)
        self.assertEqual(csrf_client.post(url, {}).status_code, 403)
        self.assertEqual(self.client.post(url, {}).status_code, 302)
        self.assertTrue(
            review.EditorAssignment.objects.filter(
                article=self.unassigned, editor=self.section
            ).exists()
        )
        session = self.client.session
        session["janeway_active_roles"] = {str(self.one.pk): "reviewer"}
        session.save()
        self.assertEqual(self.client.post(url, {}).status_code, 403)

    def test_custom_role_cannot_use_unintegrated_transition_or_review_actions(self):
        role = self.make_role()
        self.grant(role, "assign_editor")
        self.client.force_login(self.worker)
        session = self.client.session
        session["janeway_active_roles"] = {str(self.one.pk): role.slug}
        session.save()
        url = reverse(
            "review_assign_editor_and_move_to_review",
            args=[self.unassigned.pk, self.section.pk, "section-editor"],
        )
        self.assertEqual(self.client.post(url).status_code, 403)
        self.assertEqual(
            self.client.get(
                reverse("review_move_to_review", args=[self.unassigned.pk])
            ).status_code,
            403,
        )
        self.unassigned.refresh_from_db()
        self.assertEqual(self.unassigned.stage, sub.STAGE_UNASSIGNED)
        self.assertFalse(review.EditorAssignment.objects.exists())
