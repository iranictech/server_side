"""Diagnostic acceptance tests for the agreed policy. Failures are findings.
Never run against Production. Fixtures are synthetic and writes use the test DB.
"""

from django.contrib.contenttypes.models import ContentType
from django.core.exceptions import PermissionDenied
from django.http import Http404, HttpResponse
from django.test import RequestFactory, TestCase
from django.urls import reverse
from django.utils import timezone
from unittest.mock import patch

from core import (
    gold_custom_roles as custom,
    gold_operation_permissions as ops,
    workflow as wf,
)
from core.models import AccountRole, Role, WorkflowLog
from review import models as review_models
from security import decorators as security
from security.journal_management import can_manage_journal
from submission import models as sub
from utils.testing import helpers
from workflow import logic as workflow_logic


class AgreedPermissionAudit(TestCase):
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
            "reviewer",
            "author",
            "copyeditor",
            "reader",
            "production",
            "typesetter",
            "proofing-manager",
            "proofreader",
            "editorial-board-member",
        ):
            Role.objects.get_or_create(slug=slug, defaults={"name": slug})

        def user(name, roles, journal=None, **kwargs):
            return helpers.create_user(
                f"audit-{name}@example.com",
                roles,
                journal or cls.one,
                is_active=True,
                **kwargs,
            )

        cls.manager = user("manager", ["journal-manager", "author"])
        cls.chief = user("chief", ["editor-in-chief", "author"])
        cls.se = user("se", ["section-editor", "author"])
        cls.worker = user(
            "worker",
            [
                "author",
                "copyeditor",
                "reviewer",
                "typesetter",
                "proofreader",
                "production",
                "proofing-manager",
            ],
        )
        cls.staff = user("staff", ["author"], is_staff=True)
        cls.board = user("board", ["editorial-board-member"])
        cls.foreign_reviewer = user("foreign-reviewer", ["reviewer"], cls.two)
        cls.local = helpers.create_article(
            cls.one, title="AUDIT local", stage=sub.STAGE_UNDER_REVIEW
        )
        cls.other = helpers.create_article(
            cls.one, title="AUDIT other manuscript", stage=sub.STAGE_UNDER_REVIEW
        )
        cls.foreign = helpers.create_article(
            cls.two, title="AUDIT foreign", stage=sub.STAGE_UNDER_REVIEW
        )
        cls.foreign_assignment = helpers.create_review_assignment(
            journal=cls.two,
            article=cls.foreign,
            reviewer=cls.foreign_reviewer,
            editor=cls.chief,
            is_complete=True,
            decision="withdrawn",
        )
        cls.local_assignment = helpers.create_review_assignment(
            journal=cls.one,
            article=cls.local,
            reviewer=cls.worker,
            editor=cls.chief,
            is_complete=False,
        )
        review_models.EditorAssignment.objects.create(
            article=cls.local, editor=cls.se, editor_type="section-editor"
        )

    def req(self, user, slug, journal=None, data=None):
        req = (
            RequestFactory().get("/")
            if data is None
            else RequestFactory().post("/", data)
        )
        req._dont_enforce_csrf_checks = True
        req.user, req.journal, req.press, req.repository = (
            user,
            journal or self.one,
            self.press,
            None,
        )
        req.site_type = req.journal
        req.model_content_type = ContentType.objects.get_for_model(req.journal)
        req.active_role_slug = slug
        req.active_role = Role.objects.get(slug=slug)
        req.journal_roles = list(
            AccountRole.objects.filter(user=user, journal=req.journal).select_related(
                "role"
            )
        )
        req.session = {}
        return req

    def login(self, user, slug):
        self.client.force_login(user)
        session = self.client.session
        session["janeway_active_roles"] = {str(self.one.pk): slug}
        session.save()
        return self.client

    def test_all_25_codes_individual_grant_revoke_and_role_switch(self):
        manager = self.req(self.manager, "journal-manager")
        role = custom.create_role(manager, "Audit role")
        custom.change_membership(manager, role, self.worker, "assign")
        active = self.req(self.worker, role.slug)
        self.assertEqual(len(ops.CODES), 25)
        for group, actions in ops.GROUPS.items():
            for action in actions:
                with self.subTest(code=group + "." + action):
                    code = f"{group}.{action}"
                    self.assertFalse(ops.can_operation(active, code))
                    desired = sorted({group + ".view", code})
                    ops.save_group(manager, group, desired, role.pk)
                    self.assertEqual(
                        ops.allowed_operations(active, group), set(desired)
                    )
                    self.assertFalse(
                        ops.can_operation(self.req(self.worker, "author"), code)
                    )
                    self.assertFalse(
                        ops.can_operation(
                            self.req(self.worker, role.slug, self.two), code
                        )
                    )
                    ops.save_group(manager, group, [], role.pk)
                    self.assertFalse(ops.can_operation(active, code))

    def test_protected_manager_staff_and_board_operations(self):
        for group in ops.GROUPS:
            self.assertEqual(
                ops.allowed_operations(
                    self.req(self.manager, "journal-manager"), group
                ),
                ops.group_codes(group),
            )
            self.assertEqual(
                ops.allowed_operations(self.req(self.staff, "author"), group),
                ops.group_codes(group),
            )
            self.assertEqual(
                ops.allowed_operations(
                    self.req(self.board, "editorial-board-member"), group
                ),
                set(),
            )

    def test_staff_press_wide_can_manage_journal_settings(self):
        # Agreed Staff authority; actual settings guard is checked.
        self.assertTrue(
            can_manage_journal(self.req(self.staff, "author")),
            "Staff has matrix authority but journal settings guard denies it without active Journal Manager",
        )

    def test_legacy_role_checks_respect_active_role(self):
        # Test real account role predicates; Author is active despite other memberships.
        request = self.req(self.worker, "author")
        for name in (
            "is_copyeditor",
            "is_reviewer",
            "is_production",
            "is_typesetter",
            "is_proofreader",
            "is_proofing_manager",
        ):
            with self.subTest(predicate=name):
                self.assertFalse(
                    getattr(self.worker, name)(request),
                    "Legacy membership is accepted while Author active",
                )

    def test_journal_manager_author_context_does_not_get_legacy_editor_authority(self):
        request = self.req(self.manager, "author")

        @security.editor_user_required
        def guarded(req, article_id):
            return HttpResponse("editor access")

        try:
            response = guarded(request, article_id=self.local.pk)
        except (PermissionDenied, Http404):
            return
        self.assertNotEqual(
            response.status_code,
            200,
            "Legacy decorator accepted non-active manager membership",
        )

    def test_section_editor_default_assignment_scope(self):
        client = self.login(self.se, "section-editor")
        response = client.get(reverse("review_in_review", args=[self.other.pk]))
        self.assertIn(response.status_code, (403, 404))

    def test_section_editor_configured_queue_retains_assigned_article_scope(self):
        role = Role.objects.get(slug="section-editor")
        ops.save_group(
            self.req(self.manager, "journal-manager"),
            "workflow_review",
            ["workflow_review.view"],
            role.pk,
        )
        client = self.login(self.se, "section-editor")
        response = client.get(
            reverse("core_gold_workflow_queue", kwargs={"stage": "workflow_review"})
        )
        self.assertContains(response, "AUDIT local")
        self.assertNotContains(
            response,
            "AUDIT other manuscript",
            msg_prefix="Grant expanded article scope beyond assignment",
        )
        self.assertNotContains(response, "AUDIT foreign")

    def test_review_reset_checks_article_and_journal_relationship(self):
        # Ensure actual write goes through HTTP, with no mutation of another journal.
        client = self.login(self.chief, "editor-in-chief")
        assignment = self.foreign_assignment
        before = (assignment.is_complete, assignment.date_complete, assignment.decision)
        response = client.post(
            reverse("review_reset_review", args=[self.local.pk, assignment.pk]),
            {"reset": "1"},
        )
        assignment.refresh_from_db()
        self.assertEqual(
            (assignment.is_complete, assignment.date_complete, assignment.decision),
            before,
            "Foreign review assignment was modified via a local article",
        )
        self.assertIn(response.status_code, (403, 404))

    def test_reviewer_assignment_guard_checks_journal_context(self):
        # Same account really owns the task in journal one; journal two request must not see it.
        self.worker.add_account_role("reviewer", self.two)
        req = self.req(self.worker, "reviewer", self.two)

        @security.reviewer_user_for_assignment_required
        def guarded(request, assignment_id):
            return HttpResponse("review access")

        try:
            response = guarded(req, assignment_id=self.local_assignment.pk)
        except (PermissionDenied, Http404):
            return
        self.assertNotEqual(
            response.status_code, 200, "Review task accepted in wrong journal context"
        )

    def test_review_endpoints_reject_mismatched_article_or_journal(self):
        # Both the same-journal boundary and the cross-journal boundary matter.
        client = self.login(self.chief, "editor-in-chief")
        for url_name in (
            "review_view_review",
            "review_edit_review",
            "review_delete_review",
            "review_withdraw_review",
            "review_reset_review",
        ):
            for assignment in (self.local_assignment, self.foreign_assignment):
                with self.subTest(url=url_name, assignment=assignment.pk):
                    article = (
                        self.other
                        if assignment == self.local_assignment
                        else self.local
                    )
                    url = reverse(url_name, args=[article.pk, assignment.pk])
                    response = client.get(url)
                    self.assertIn(response.status_code, (403, 404))
        self.assertTrue(
            review_models.ReviewAssignment.objects.filter(
                pk=self.foreign_assignment.pk
            ).exists()
        )

    def test_review_reset_works_for_matching_article(self):
        assignment = self.local_assignment
        assignment.is_complete = True
        assignment.date_complete = timezone.now()
        assignment.decision = "withdrawn"
        assignment.save()
        client = self.login(self.chief, "editor-in-chief")
        response = client.post(
            reverse("review_reset_review", args=[self.local.pk, assignment.pk]),
            {"reset": "1"},
        )
        self.assertEqual(response.status_code, 302)
        assignment.refresh_from_db()
        self.assertFalse(assignment.is_complete)
        self.assertIsNone(assignment.date_complete)
        self.assertIsNone(assignment.decision)

    def test_review_answer_must_belong_to_requested_review(self):
        answer = review_models.ReviewAssignmentAnswer.objects.create(
            assignment=self.foreign_assignment, answer="Synthetic answer"
        )
        client = self.login(self.chief, "editor-in-chief")
        url = reverse(
            "review_edit_review_answer",
            args=[self.local.pk, self.local_assignment.pk, answer.pk],
        )
        self.assertIn(client.get(url).status_code, (403, 404))
        answer.refresh_from_db()
        self.assertEqual(answer.answer, "Synthetic answer")

    def test_review_round_rejects_mismatched_article(self):
        round_obj = self.foreign_assignment.review_round
        self.assertIsNotNone(round_obj)
        client = self.login(self.chief, "editor-in-chief")
        for name in ("review_delete_review_round", "review_add_files"):
            with self.subTest(view=name):
                url = reverse(name, args=[self.local.pk, round_obj.pk])
                self.assertIn(client.get(url).status_code, (403, 404))
        self.assertTrue(
            review_models.ReviewRound.objects.filter(pk=round_obj.pk).exists()
        )

    def test_active_worker_and_manager_keep_valid_authority(self):
        for predicate, slug in (
            ("is_copyeditor", "copyeditor"),
            ("is_reviewer", "reviewer"),
            ("is_production", "production"),
            ("is_typesetter", "typesetter"),
            ("is_proofreader", "proofreader"),
            ("is_proofing_manager", "proofing-manager"),
        ):
            with self.subTest(role=slug):
                self.assertTrue(
                    getattr(self.worker, predicate)(self.req(self.worker, slug))
                )
                self.assertTrue(
                    getattr(self.staff, predicate)(self.req(self.staff, "author"))
                )

        @security.editor_user_required
        def guarded(request, article_id):
            return HttpResponse("permitted")

        response = guarded(
            self.req(self.manager, "journal-manager"), article_id=self.local.pk
        )
        self.assertEqual(response.status_code, 200)

    def test_one_click_review_link_checks_journal_even_with_valid_code(self):
        @security.reviewer_user_for_assignment_required
        def guarded(request, assignment_id):
            return HttpResponse("review access")

        for journal, allowed in ((self.one, True), (self.two, False)):
            request = self.req(self.worker, "reviewer", journal)
            request.GET = request.GET.copy()
            request.GET["access_code"] = self.local_assignment.access_code
            if allowed:
                self.assertEqual(
                    guarded(
                        request, assignment_id=self.local_assignment.pk
                    ).status_code,
                    200,
                )
            else:
                with self.assertRaises(PermissionDenied):
                    guarded(request, assignment_id=self.local_assignment.pk)

    def test_section_scope_applies_to_direct_matrix_operations(self):
        from core.gold_workflow_operations import article_scope_allows
        from core.gold_editor_assignment_permissions import editor_action_allowed
        from submission import views as submission_views

        role = Role.objects.get(slug="section-editor")
        ops.save_group(
            self.req(self.manager, "journal-manager"),
            "workflow_review",
            [
                "workflow_review.view",
                "workflow_review.edit_metadata",
                "workflow_review.assign_editor",
            ],
            role.pk,
        )
        request = self.req(self.se, "section-editor")
        self.assertTrue(article_scope_allows(request, self.local))
        self.assertFalse(article_scope_allows(request, self.other))
        self.assertFalse(editor_action_allowed(request, self.other, "assign_editor"))
        with self.assertRaises(PermissionDenied):
            submission_views.edit_metadata(request, self.other.pk)


class WorkflowTransitionAudit(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.press = helpers.create_press()
        cls.one, cls.two = helpers.create_journals()
        cls.one.workflow()
        cls.two.workflow()
        Role.objects.get_or_create(
            slug="editor-in-chief", defaults={"name": "Editor-in-Chief"}
        )
        cls.chief = helpers.create_user(
            "audit-transition-chief@example.com",
            ["editor-in-chief"],
            cls.one,
            is_active=True,
        )
        cls.article = helpers.create_article(
            cls.one, title="AUDIT transition", stage=sub.STAGE_UNSUBMITTED
        )

    def req(self):
        req = RequestFactory().get("/")
        req.user, req.journal, req.press, req.repository = (
            self.chief,
            self.one,
            self.press,
            None,
        )
        req.active_role_slug = "editor-in-chief"
        req.session = {}
        return req

    def client_for_chief(self):
        self.client.force_login(self.chief)
        session = self.client.session
        session["janeway_active_roles"] = {str(self.one.pk): "editor-in-chief"}
        session.save()
        return self.client

    def test_default_workflow_transition_routing_and_logs(self):
        # Core transition smoke only: completion of tasks is covered by the separate native suites.
        article = self.article
        request = self.req()
        wf.set_stage(article)
        article.refresh_from_db()
        self.assertEqual(article.stage, sub.STAGE_UNASSIGNED)
        article.stage = sub.STAGE_ACCEPTED
        article.date_accepted = timezone.now()
        article.save()
        with patch("core.workflow.messages.add_message"):
            for handshake, stage in (
                ("review_home", sub.STAGE_EDITOR_COPYEDITING),
                ("copyediting", sub.STAGE_TYPESETTING_PLUGIN),
                ("typesetting_articles", sub.STAGE_READY_FOR_PUBLICATION),
            ):
                response = wf.workflow_next(
                    handshake, request, article, switch_stage=True
                )
                article.refresh_from_db()
                self.assertEqual(article.stage, stage)
                self.assertEqual(response.status_code, 302)
                self.assertTrue(
                    WorkflowLog.objects.filter(
                        article=article, element__stage=stage
                    ).exists()
                )

    def test_stale_transition_is_not_applied(self):
        self.article.stage = sub.STAGE_UNDER_REVIEW
        self.article.save()
        response = self.client_for_chief().post(
            reverse("move_to_next_workflow_element", args=[self.article.pk]),
            {"current_stage": sub.STAGE_ASSIGNED},
        )
        self.article.refresh_from_db()
        self.assertEqual(self.article.stage, sub.STAGE_UNDER_REVIEW)
        self.assertIn(response.status_code, (302, 400, 403, 409))

    def test_under_review_cannot_advance_without_editorial_decision(self):
        self.article.stage = sub.STAGE_UNDER_REVIEW
        self.article.date_accepted = None
        self.article.save()
        response = self.client_for_chief().post(
            reverse("move_to_next_workflow_element", args=[self.article.pk]),
            {"current_stage": sub.STAGE_UNDER_REVIEW},
        )
        self.article.refresh_from_db()
        self.assertEqual(
            self.article.stage,
            sub.STAGE_UNDER_REVIEW,
            "Stage advanced before an acceptance decision (review manual-override policy)",
        )
        self.assertIn(response.status_code, (302, 400, 403, 409))

    def test_accepted_article_can_advance_manually(self):
        self.article.stage = sub.STAGE_ACCEPTED
        self.article.date_accepted = timezone.now()
        self.article.save()
        response = self.client_for_chief().post(
            reverse("move_to_next_workflow_element", args=[self.article.pk]),
            {"current_stage": sub.STAGE_ACCEPTED},
        )
        self.article.refresh_from_db()
        self.assertEqual(response.status_code, 302)
        self.assertEqual(self.article.stage, sub.STAGE_EDITOR_COPYEDITING)

    def test_rollback_to_typesetting_plugin_updates_actual_stage(self):
        article = self.article
        elements = {e.element_name: e for e in self.one.workflow().elements.all()}
        for name in ("review", "copyediting", "typesetting", "prepublication"):
            wf.log_stage_change(article, elements[name], user=self.chief)
        article.stage = sub.STAGE_READY_FOR_PUBLICATION
        article.save()
        workflow_logic.move_to_stage(
            article.stage, sub.STAGE_TYPESETTING_PLUGIN, article
        )
        article.refresh_from_db()
        self.assertEqual(
            article.stage,
            sub.STAGE_TYPESETTING_PLUGIN,
            "Rollback removed workflow history but did not enter typesetting plugin stage",
        )
