"""Object-scope access regression tests. Synthetic data only; no network, external email or DOI.

The intended denials are enforced acceptance criteria.
Mock only downstream draft event/notification, never the permission guard or DB.
"""

from pathlib import Path
from datetime import timedelta
from urllib.parse import urlsplit
from uuid import uuid4
from unittest.mock import patch

from django.conf import settings
from django.core.signals import request_finished
from django.db import close_old_connections
from django.test import TestCase, Client
from django.urls import reverse
from django.utils import timezone

from core.models import File, Role
from journal.models import Issue
from review.models import (
    DecisionDraft,
    EditorAssignment,
    ReviewAssignmentAnswer,
    ReviewAssignmentAnswerFile,
    ReviewRound,
)
from submission.models import Article, STAGE_UNDER_REVIEW, STAGE_PUBLISHED
from utils.testing import helpers
from utils import setting_handler
from utils.shared import clear_cache


def close_test_response(response):
    # Django's Client already closes ordinary responses, and its streaming
    # iterator closes consumed streams. Avoid sending request_finished twice.
    if response.closed:
        return
    # For unconsumed streams mirror Django's own test-client close path.
    # Otherwise request_finished can close the active TestCase transaction.
    was_connected = request_finished.disconnect(close_old_connections)
    try:
        response.close()
    finally:
        if was_connected:
            request_finished.connect(close_old_connections)


class ObjectScopeFixtures(TestCase):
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
        ):
            Role.objects.get_or_create(slug=slug, defaults={"name": slug})

        def user(label, roles, journal):
            return helpers.create_user(
                f"scope-{label}@example.com",
                roles,
                journal,
                is_active=True,
            )

        cls.chief = user("chief", ["editor-in-chief", "author"], cls.one)
        cls.manager = user("manager", ["journal-manager"], cls.one)
        cls.section = user("section", ["section-editor"], cls.one)
        cls.foreign_chief = user("foreign-chief", ["editor-in-chief"], cls.two)
        cls.foreign_section = user("foreign-section", ["section-editor"], cls.two)
        cls.reviewer = user("reviewer", ["reviewer", "author"], cls.one)
        cls.other_reviewer = user("other-reviewer", ["reviewer"], cls.one)
        cls.foreign_reviewer = user("foreign-reviewer", ["reviewer"], cls.two)
        cls.local = helpers.create_article(
            cls.one, title="Synthetic local", stage=STAGE_UNDER_REVIEW
        )
        cls.other = helpers.create_article(
            cls.one, title="Synthetic unrelated local", stage=STAGE_UNDER_REVIEW
        )
        cls.foreign = helpers.create_article(
            cls.two, title="Synthetic foreign", stage=STAGE_UNDER_REVIEW
        )
        # Explicit real author memberships; avoid helper-generated dummy-email accounts.
        for label, article in (
            ("local", cls.local),
            ("other", cls.other),
            ("foreign", cls.foreign),
        ):
            author = user(label + "-author", ["author"], article.journal)
            article.owner = author
            article.correspondence_author = author
            article.save()
            author.snapshot_as_author(article)
        for article, editor, section in (
            (cls.local, cls.chief, cls.section),
            (cls.other, cls.chief, None),
            (cls.foreign, cls.foreign_chief, cls.foreign_section),
        ):
            EditorAssignment.objects.create(
                article=article, editor=editor, editor_type="editor"
            )
            if section:
                EditorAssignment.objects.create(
                    article=article, editor=section, editor_type="section-editor"
                )
        cls.issue = helpers.create_issue(cls.one, vol=1, number=1, articles=[cls.local])
        cls.foreign_issue = helpers.create_issue(
            cls.two, vol=2, number=1, articles=[cls.foreign]
        )
        cls.local_draft = DecisionDraft.objects.create(
            article=cls.local,
            editor=cls.chief,
            section_editor=cls.section,
            decision="accept",
            email_message="synthetic local draft",
        )
        cls.other_draft = DecisionDraft.objects.create(
            article=cls.other,
            editor=cls.chief,
            section_editor=cls.section,
            decision="accept",
            email_message="synthetic unrelated draft",
        )
        cls.foreign_draft = DecisionDraft.objects.create(
            article=cls.foreign,
            editor=cls.foreign_chief,
            section_editor=cls.foreign_section,
            decision="accept",
            email_message="synthetic foreign draft",
        )
        cls.assignment = helpers.create_review_assignment(
            journal=cls.one,
            article=cls.local,
            reviewer=cls.reviewer,
            editor=cls.chief,
            is_complete=True,
        )
        cls.answer = ReviewAssignmentAnswer.objects.create(
            assignment=cls.assignment,
            answer="Synthetic private answer",
            author_can_see=False,
        )

    def login(self, user, slug, journal=None):
        journal = journal or self.one
        self.client.force_login(user)
        session = self.client.session
        session["janeway_active_roles"] = {str(journal.pk): slug}
        session.save()
        return self.client

    def assert_denied(self, response, anonymous=False):
        try:
            if anonymous and response.status_code == 302:
                self.assertEqual(
                    urlsplit(response["Location"]).path,
                    urlsplit(reverse("core_login")).path,
                )
            else:
                self.assertIn(
                    response.status_code,
                    (403, 404),
                    "Expected server-side denial (not an unrelated redirect)",
                )
        finally:
            close_test_response(response)


class IssueScopeValidation(ObjectScopeFixtures):
    def test_chief_cannot_open_foreign_issue(self):
        client = self.login(self.chief, "editor-in-chief")
        self.assert_denied(
            client.get(reverse("manage_issues_id", args=[self.foreign_issue.pk]))
        )

    def test_manager_cannot_open_foreign_issue(self):
        client = self.login(self.manager, "journal-manager")
        self.assert_denied(
            client.get(
                reverse("manage_issues_event", args=[self.foreign_issue.pk, "edit"])
            )
        )

    def test_foreign_issue_delete_rejected_without_mutation(self):
        client = self.login(self.chief, "editor-in-chief")
        response = client.post(
            reverse("manage_issues_id", args=[self.foreign_issue.pk]),
            {"delete_issue": "1"},
        )
        self.assertTrue(
            Issue.objects.filter(pk=self.foreign_issue.pk, journal=self.two).exists(),
            "Foreign issue deleted by local chief",
        )
        self.assert_denied(response)

    def test_foreign_issue_make_current_rejected_without_mutation(self):
        client = self.login(self.manager, "journal-manager")
        self.one.refresh_from_db()
        before = self.one.current_issue_id
        self.assertTrue(
            self.foreign_issue.is_published(), "Fixture must be a published issue"
        )
        response = client.post(
            reverse("manage_issues"), {"make_current": self.foreign_issue.pk}
        )
        self.one.refresh_from_db()
        self.assertEqual(
            self.one.current_issue_id, before, "Foreign issue set as current"
        )
        self.assert_denied(response)

    def test_foreign_remove_get_cannot_mutate_relationship(self):
        client = self.login(self.chief, "editor-in-chief")
        response = client.get(
            reverse("manage_issues_event", args=[self.foreign_issue.pk, "remove"]),
            {"article": self.foreign.pk},
        )
        self.assertTrue(
            self.foreign_issue.articles.filter(pk=self.foreign.pk).exists(),
            "Foreign article removed from issue using GET",
        )
        self.assertIn(response.status_code, (403, 404, 405))

    def test_local_remove_get_cannot_mutate_relationship(self):
        client = self.login(self.chief, "editor-in-chief")
        response = client.get(
            reverse("manage_issues_event", args=[self.issue.pk, "remove"]),
            {"article": self.local.pk},
        )
        self.assertTrue(
            self.issue.articles.filter(pk=self.local.pk).exists(),
            "GET removed a local article",
        )
        self.assertIn(response.status_code, (200, 403, 404, 405))

    def test_local_current_issue_still_allowed(self):
        client = self.login(self.manager, "journal-manager")
        response = client.post(
            reverse("manage_issues"), {"make_current": self.issue.pk}
        )
        self.assertEqual(response.status_code, 302)
        self.one.refresh_from_db()
        self.assertEqual(self.one.current_issue_id, self.issue.pk)

    def test_local_remove_post_works(self):
        client = self.login(self.chief, "editor-in-chief")
        response = client.post(
            reverse("manage_issues_event", args=[self.issue.pk, "remove"]),
            {"article": self.local.pk},
        )
        self.assertEqual(response.status_code, 302)
        self.assertFalse(self.issue.articles.filter(pk=self.local.pk).exists())

    def test_foreign_remove_post_denied_without_mutation(self):
        client = self.login(self.chief, "editor-in-chief")
        response = client.post(
            reverse("manage_issues_event", args=[self.foreign_issue.pk, "remove"]),
            {"article": self.foreign.pk},
        )
        self.assertTrue(self.foreign_issue.articles.filter(pk=self.foreign.pk).exists())
        self.assert_denied(response)

    def test_remove_post_requires_csrf(self):
        client = Client(enforce_csrf_checks=True)
        client.force_login(self.chief)
        session = client.session
        session["janeway_active_roles"] = {str(self.one.pk): "editor-in-chief"}
        session.save()
        response = client.post(
            reverse("manage_issues_event", args=[self.issue.pk, "remove"]),
            {"article": self.local.pk},
        )
        self.assertEqual(response.status_code, 403)
        self.assertTrue(self.issue.articles.filter(pk=self.local.pk).exists())

    def test_local_remove_form_uses_post(self):
        client = self.login(self.chief, "editor-in-chief")
        response = client.get(reverse("manage_issues_id", args=[self.issue.pk]))
        self.assertContains(
            response, reverse("manage_issues_event", args=[self.issue.pk, "remove"])
        )
        self.assertContains(response, 'name="article" value="%s"' % self.local.pk)

    def test_malformed_current_issue_id_denied(self):
        client = self.login(self.manager, "journal-manager")
        response = client.post(reverse("manage_issues"), {"make_current": "not-an-id"})
        self.assert_denied(response)


class DraftScopeValidation(ObjectScopeFixtures):
    def assert_untouched(self, draft, response, before, event):
        self.assertEqual(
            DecisionDraft.objects.values().get(pk=draft.pk),
            before,
            "Unrelated draft was modified",
        )
        self.local.refresh_from_db()
        self.assertEqual(self.local.stage, STAGE_UNDER_REVIEW)
        event.assert_not_called()
        self.assert_denied(response)

    def test_chief_cannot_edit_foreign_draft_get(self):
        client = self.login(self.chief, "editor-in-chief")
        self.assert_denied(
            client.get(
                reverse(
                    "review_edit_draft_decision",
                    args=[self.local.pk, self.foreign_draft.pk],
                )
            )
        )

    def test_chief_cannot_edit_unrelated_local_draft_get(self):
        client = self.login(self.chief, "editor-in-chief")
        self.assert_denied(
            client.get(
                reverse(
                    "review_edit_draft_decision",
                    args=[self.local.pk, self.other_draft.pk],
                )
            )
        )

    def test_chief_cannot_accept_foreign_draft(self):
        client = self.login(self.chief, "editor-in-chief")
        before = DecisionDraft.objects.values().get(pk=self.foreign_draft.pk)
        with patch(
            "review.views.logic.handle_decision_action", return_value=None
        ) as event:
            response = client.post(
                reverse(
                    "review_manage_draft", args=[self.local.pk, self.foreign_draft.pk]
                ),
                {"accept_draft": "1", "email_message": "Synthetic only"},
            )
            self.assert_untouched(self.foreign_draft, response, before, event)

    def test_section_editor_cannot_decline_unrelated_local_draft(self):
        # Section editor is genuinely assigned to the URL article, but not the draft's article.
        client = self.login(self.section, "section-editor")
        before = DecisionDraft.objects.values().get(pk=self.other_draft.pk)
        with patch("review.views.logic.handle_draft_declined") as event:
            response = client.post(
                reverse(
                    "review_manage_draft", args=[self.local.pk, self.other_draft.pk]
                ),
                {"decline_draft": "1"},
            )
            self.assert_untouched(self.other_draft, response, before, event)

    def test_chief_cannot_post_edit_foreign_draft(self):
        client = self.login(self.chief, "editor-in-chief")
        before = DecisionDraft.objects.values().get(pk=self.foreign_draft.pk)
        response = client.post(
            reverse(
                "review_edit_draft_decision",
                args=[self.local.pk, self.foreign_draft.pk],
            ),
            {
                "editor": self.chief.pk,
                "decision": "decline",
                "email_message": "Synthetic edited value",
                "message_to_editor": "Synthetic message",
            },
        )
        self.assertEqual(
            DecisionDraft.objects.values().get(pk=self.foreign_draft.pk), before
        )
        self.assert_denied(response)

    def test_chief_can_decline_own_journal_matching_draft(self):
        client = self.login(self.chief, "editor-in-chief")
        with patch("review.views.logic.handle_draft_declined") as event:
            response = client.post(
                reverse(
                    "review_manage_draft", args=[self.local.pk, self.local_draft.pk]
                ),
                {"decline_draft": "1"},
            )
        self.assertEqual(response.status_code, 302)
        self.local_draft.refresh_from_db()
        self.assertEqual(self.local_draft.editor_decision, "declined")
        event.assert_called_once()

    def test_section_editor_cannot_finalize_matching_draft(self):
        client = self.login(self.section, "section-editor")
        before = DecisionDraft.objects.values().get(pk=self.local_draft.pk)
        with patch(
            "review.views.logic.handle_decision_action", return_value=None
        ) as event:
            response = client.post(
                reverse(
                    "review_manage_draft", args=[self.local.pk, self.local_draft.pk]
                ),
                {"accept_draft": "1"},
            )
            self.assert_untouched(self.local_draft, response, before, event)

    def test_chief_can_accept_matching_draft(self):
        client = self.login(self.chief, "editor-in-chief")
        with patch(
            "review.views.logic.handle_decision_action", return_value=None
        ) as event:
            response = client.post(
                reverse(
                    "review_manage_draft", args=[self.local.pk, self.local_draft.pk]
                ),
                {"accept_draft": "1", "email_message": "Synthetic"},
            )
            self.assertEqual(response.status_code, 302)
            event.assert_called_once()
            self.assertEqual(event.call_args.args[0].pk, self.local.pk)
            self.assertEqual(event.call_args.args[1].pk, self.local_draft.pk)
        self.local_draft.refresh_from_db()
        self.assertEqual(self.local_draft.editor_decision, "accept")

    def test_manager_can_finalize_matching_draft(self):
        client = self.login(self.manager, "journal-manager")
        with patch("review.views.logic.handle_draft_declined") as event:
            response = client.post(
                reverse(
                    "review_manage_draft", args=[self.local.pk, self.local_draft.pk]
                ),
                {"decline_draft": "1"},
            )
            self.assertEqual(response.status_code, 302)
            event.assert_called_once()
        self.local_draft.refresh_from_db()
        self.assertEqual(self.local_draft.editor_decision, "declined")

    def test_draft_finalization_get_is_not_action(self):
        client = self.login(self.chief, "editor-in-chief")
        response = client.get(
            reverse("review_manage_draft", args=[self.local.pk, self.local_draft.pk])
        )
        self.assertEqual(response.status_code, 405)
        self.local_draft.refresh_from_db()
        self.assertIsNone(self.local_draft.editor_decision)

    def second_section_editor(self):
        second = helpers.create_user(
            "scope-second-section@example.com",
            ["section-editor"],
            self.one,
            is_active=True,
        )
        EditorAssignment.objects.create(
            article=self.local,
            editor=second,
            editor_type="section-editor",
        )
        return second

    def proposal_data(self, decision="accept"):
        return {
            "editor": self.chief.pk,
            "decision": decision,
            "email_message": "Synthetic author message",
            "message_to_editor": "Synthetic recommendation",
            "revision_request_due_date": (timezone.now() + timedelta(days=14)).strftime(
                "%Y-%m-%d"
            ),
        }

    def test_multiple_independent_recommendations_and_real_chief_final_decision(self):
        second = self.second_section_editor()
        setting_handler.save_setting("general", "draft_decisions", self.one, False)
        clear_cache()
        url = reverse("review_draft_decision", args=[self.local.pk])
        # Do not mock authorizations, forms, persistence or decision transition.
        # The external event dispatch is isolated; article state changes for real.
        with patch(
            "review.views.event_logic.Events.raise_event", return_value=None
        ) as events:
            for user, choice in ((self.section, "accept"), (second, "decline")):
                response = self.login(user, "section-editor").post(
                    url, self.proposal_data(choice)
                )
                self.assertEqual(response.status_code, 302)
            self.local.refresh_from_db()
            self.assertEqual(self.local.stage, STAGE_UNDER_REVIEW)
            self.assertIsNone(self.local.date_accepted)
            self.assertIsNone(self.local.date_declined)
            self.assertEqual(events.call_count, 2)
            records = DecisionDraft.objects.filter(article=self.local)
            chosen = records.get(section_editor=second)
            self.assertEqual(chosen.decision, "decline")
            self.assertTrue(
                records.filter(section_editor=self.section, decision="accept").exists()
            )
            response = self.login(self.chief, "editor-in-chief").post(
                reverse("review_manage_draft", args=[self.local.pk, chosen.pk]),
                {"accept_draft": "1", "email_message": "Chief final decision"},
            )
            self.assertEqual(response.status_code, 302)
            self.local.refresh_from_db()
            self.assertEqual(self.local.stage, "Rejected")
            self.assertIsNotNone(self.local.date_declined)
            self.assertEqual(events.call_count, 3)
        chosen.refresh_from_db()
        self.assertEqual(chosen.editor_decision, "accept")
        self.local_draft.refresh_from_db()
        self.assertIsNone(self.local_draft.editor_decision)

    def test_peer_section_editor_cannot_open_anothers_proposal(self):
        second = self.second_section_editor()
        self.assert_denied(
            self.login(second, "section-editor").get(
                reverse(
                    "review_edit_draft_decision",
                    args=[self.local.pk, self.local_draft.pk],
                )
            )
        )

    def test_peer_section_editor_cannot_edit_anothers_proposal(self):
        second = self.second_section_editor()
        before = DecisionDraft.objects.values().get(pk=self.local_draft.pk)
        response = self.login(second, "section-editor").post(
            reverse(
                "review_edit_draft_decision", args=[self.local.pk, self.local_draft.pk]
            ),
            self.proposal_data("decline"),
        )
        self.assert_denied(response)
        self.assertEqual(
            DecisionDraft.objects.values().get(pk=self.local_draft.pk), before
        )

    def test_peer_section_editor_cannot_delete_anothers_proposal(self):
        second = self.second_section_editor()
        response = self.login(second, "section-editor").post(
            reverse("review_draft_decision", args=[self.local.pk]),
            {"delete": self.local_draft.pk},
        )
        self.assert_denied(response)
        self.assertTrue(DecisionDraft.objects.filter(pk=self.local_draft.pk).exists())

    def test_section_editor_can_change_own_pending_proposal(self):
        response = self.login(self.section, "section-editor").post(
            reverse(
                "review_edit_draft_decision", args=[self.local.pk, self.local_draft.pk]
            ),
            self.proposal_data("minor_revisions"),
        )
        self.assertEqual(response.status_code, 302)
        self.local_draft.refresh_from_db()
        self.assertEqual(self.local_draft.decision, "minor_revisions")
        self.assertEqual(self.local_draft.section_editor_id, self.section.pk)

    def test_section_editor_can_withdraw_own_pending_proposal(self):
        response = self.login(self.section, "section-editor").post(
            reverse("review_draft_decision", args=[self.local.pk]),
            {"delete": self.local_draft.pk},
        )
        self.assertEqual(response.status_code, 302)
        self.assertFalse(DecisionDraft.objects.filter(pk=self.local_draft.pk).exists())

    def test_reviewed_proposal_cannot_be_edited_or_deleted(self):
        self.local_draft.editor_decision = "declined"
        self.local_draft.save()
        client = self.login(self.section, "section-editor")
        self.assert_denied(
            client.post(
                reverse(
                    "review_edit_draft_decision",
                    args=[self.local.pk, self.local_draft.pk],
                ),
                self.proposal_data("decline"),
            )
        )
        self.assert_denied(
            client.post(
                reverse("review_draft_decision", args=[self.local.pk]),
                {"delete": self.local_draft.pk},
            )
        )
        self.local_draft.refresh_from_db()
        self.assertEqual(self.local_draft.editor_decision, "declined")

    def test_section_editor_cannot_make_direct_accept_reject_even_if_old_switch_off(
        self,
    ):
        for enabled in (False, True):
            setting_handler.save_setting(
                "general", "draft_decisions", self.one, enabled
            )
            clear_cache()
            for decision in ("accept", "decline", "undecline"):
                with self.subTest(draft_setting=enabled, decision=decision):
                    response = self.login(self.section, "section-editor").post(
                        reverse("review_decision", args=[self.local.pk, decision]),
                        {"skip": "skip"},
                    )
                    self.assert_denied(response)
                    self.local.refresh_from_db()
                    self.assertEqual(self.local.stage, STAGE_UNDER_REVIEW)
                    self.assertIsNone(self.local.date_accepted)
                    self.assertIsNone(self.local.date_declined)

    def test_section_editor_cannot_issue_official_revision_request(self):
        client = self.login(self.section, "section-editor")
        before = self.local.revisionrequest_set.count()
        for method in (client.get, client.post):
            self.assert_denied(
                method(reverse("review_request_revisions", args=[self.local.pk]))
            )
        self.local.refresh_from_db()
        self.assertEqual(self.local.stage, STAGE_UNDER_REVIEW)
        self.assertEqual(self.local.revisionrequest_set.count(), before)

    def test_section_editor_cannot_send_official_revision_notification(self):
        revision = helpers.create_revision_request(self.local, self.chief)
        client = self.login(self.section, "section-editor")
        with patch(
            "review.views.event_logic.Events.raise_event", return_value=None
        ) as event:
            self.assert_denied(
                client.post(
                    reverse(
                        "request_revisions_notification",
                        args=[self.local.pk, revision.pk],
                    ),
                    {"skip": "skip"},
                )
            )
            event.assert_not_called()

    def test_chief_cannot_notify_revision_belonging_to_other_article(self):
        revision = helpers.create_revision_request(self.foreign, self.foreign_chief)
        client = self.login(self.chief, "editor-in-chief")
        with patch(
            "review.views.event_logic.Events.raise_event", return_value=None
        ) as event:
            self.assert_denied(
                client.post(
                    reverse(
                        "request_revisions_notification",
                        args=[self.local.pk, revision.pk],
                    ),
                    {"skip": "skip"},
                )
            )
            event.assert_not_called()

    def test_chief_cannot_finalize_a_processed_proposal_twice(self):
        self.local_draft.editor_decision = "accept"
        self.local_draft.save()
        client = self.login(self.chief, "editor-in-chief")
        with patch(
            "review.views.logic.handle_decision_action", return_value=None
        ) as event:
            self.assert_denied(
                client.post(
                    reverse(
                        "review_manage_draft", args=[self.local.pk, self.local_draft.pk]
                    ),
                    {"accept_draft": "1"},
                )
            )
            event.assert_not_called()

    def test_another_proposal_cannot_change_finalized_article(self):
        self.local.decline_article()
        client = self.login(self.chief, "editor-in-chief")
        with patch(
            "review.views.logic.handle_decision_action", return_value=None
        ) as event:
            self.assert_denied(
                client.post(
                    reverse(
                        "review_manage_draft", args=[self.local.pk, self.local_draft.pk]
                    ),
                    {"accept_draft": "1"},
                )
            )
            event.assert_not_called()
        self.local.refresh_from_db()
        self.assertEqual(self.local.stage, "Rejected")

    def test_ambiguous_draft_action_is_rejected(self):
        client = self.login(self.chief, "editor-in-chief")
        response = client.post(
            reverse("review_manage_draft", args=[self.local.pk, self.local_draft.pk]),
            {"accept_draft": "1", "decline_draft": "1"},
        )
        self.assertEqual(response.status_code, 400)
        self.local_draft.refresh_from_db()
        self.assertIsNone(self.local_draft.editor_decision)

    def test_section_editor_ui_contains_draft_not_official_decision(self):
        setting_handler.save_setting("general", "draft_decisions", self.one, False)
        clear_cache()
        response = self.login(self.section, "section-editor").get(
            reverse("decision_helper", args=[self.local.pk])
        )
        self.assertContains(
            response, reverse("review_draft_decision", args=[self.local.pk])
        )
        self.assertNotContains(
            response, reverse("review_decision", args=[self.local.pk, "accept"])
        )
        self.assertNotContains(
            response, reverse("review_request_revisions", args=[self.local.pk])
        )

    def test_chief_ui_shows_draft_and_official_decision(self):
        response = self.login(self.chief, "editor-in-chief").get(
            reverse("decision_helper", args=[self.local.pk])
        )
        self.assertContains(
            response, reverse("review_draft_decision", args=[self.local.pk])
        )
        self.assertContains(
            response, reverse("review_decision", args=[self.local.pk, "accept"])
        )
        self.assertContains(
            response, reverse("review_request_revisions", args=[self.local.pk])
        )

    def test_multi_role_editor_must_switch_to_senior_authority_to_finalize(self):
        self.section.add_account_role("editor-in-chief", self.one)
        url = reverse("review_manage_draft", args=[self.local.pk, self.local_draft.pk])
        with patch(
            "review.views.logic.handle_decision_action", return_value=None
        ) as event:
            response = self.login(self.section, "section-editor").post(
                url, {"accept_draft": "1"}
            )
            self.assert_denied(response)
            event.assert_not_called()
            response = self.login(self.section, "editor-in-chief").post(
                url, {"accept_draft": "1"}
            )
            self.assertEqual(response.status_code, 302)
            event.assert_called_once()

    def test_proposer_cannot_forge_senior_rationale_or_processed_status(self):
        data = self.proposal_data("minor_revisions")
        data.update(
            {
                "editor_decision": "accept",
                "editor_decline_rationale": "Forged senior text",
            }
        )
        response = self.login(self.section, "section-editor").post(
            reverse(
                "review_edit_draft_decision", args=[self.local.pk, self.local_draft.pk]
            ),
            data,
        )
        self.assertEqual(response.status_code, 302)
        self.local_draft.refresh_from_db()
        self.assertIsNone(self.local_draft.editor_decision)
        self.assertNotEqual(
            self.local_draft.editor_decline_rationale, "Forged senior text"
        )


class AttachmentScopeValidation(ObjectScopeFixtures):
    payload = b"synthetic confidential test attachment only"

    def setUp(self):
        super().setUp()
        f = File.objects.create(
            article_id=self.local.pk,
            mime_type="application/octet-stream",
            original_filename="synthetic.txt",
            uuid_filename=f"{uuid4()}.txt",
            label="Reviewer Attachment",
            owner=self.reviewer,
            privacy="owner",
        )
        attachment = ReviewAssignmentAnswerFile.objects.create(
            answer=self.answer, file=f, edited=False
        )
        self.attachment = attachment
        path = Path(attachment.file_path).resolve()
        self.assertTrue(path.is_relative_to(Path(settings.BASE_DIR).resolve()))
        path.parent.mkdir(parents=True, exist_ok=True)
        with path.open("xb") as stream:
            stream.write(self.payload)
        self.addCleanup(path.unlink, missing_ok=True)
        self.url = reverse(
            "review_attachment_download", args=[self.assignment.pk, f.uuid_filename]
        )

    def assert_private_file_not_returned(self, response, anonymous=False):
        # Explicitly check http status; no need to consume a leaked response.
        self.assert_denied(response, anonymous=anonymous)

    def assert_attachment(self, response):
        try:
            self.assertEqual(response.status_code, 200)
            data = (
                b"".join(response.streaming_content)
                if response.streaming
                else response.content
            )
            self.assertEqual(data, self.payload)
        finally:
            close_test_response(response)

    def test_anonymous_cannot_get_private_attachment_with_valid_link(self):
        self.assert_private_file_not_returned(self.client.get(self.url), anonymous=True)

    def test_unrelated_local_reviewer_cannot_get_private_attachment(self):
        client = self.login(self.other_reviewer, "reviewer")
        self.assert_private_file_not_returned(client.get(self.url))

    def test_author_cannot_get_hidden_original_attachment(self):
        client = self.login(self.local.owner, "author")
        self.assert_private_file_not_returned(client.get(self.url))

    def test_assigned_reviewer_using_author_role_cannot_get_private_attachment(self):
        client = self.login(self.reviewer, "author")
        self.assert_private_file_not_returned(client.get(self.url))

    def test_foreign_journal_context_cannot_get_private_attachment(self):
        # Same authorized account, with a valid membership in the second journal.
        self.reviewer.add_account_role("reviewer", self.two)
        client = self.login(self.reviewer, "reviewer", self.two)
        self.assert_private_file_not_returned(
            client.get(self.url, HTTP_HOST=self.two.domain)
        )

    def test_assigned_reviewer_can_get_attachment(self):
        self.assert_attachment(self.login(self.reviewer, "reviewer").get(self.url))

    def test_chief_can_get_attachment(self):
        self.assert_attachment(self.login(self.chief, "editor-in-chief").get(self.url))

    def release_to_author(self):
        self.assignment.for_author_consumption = True
        self.assignment.save()
        self.answer.author_can_see = True
        self.answer.save()

    def publish_review(self):
        self.release_to_author()
        self.assignment.permission_to_make_public = True
        self.assignment.display_public = True
        self.assignment.save()
        self.local.stage = STAGE_PUBLISHED
        self.local.date_published = timezone.now() - timedelta(days=1)
        self.local.save()

    def test_released_answer_visible_to_author(self):
        self.release_to_author()
        self.assert_attachment(self.login(self.local.owner, "author").get(self.url))

    def test_withheld_review_not_visible_even_when_answer_visible(self):
        self.answer.author_can_see = True
        self.answer.save()
        self.assert_private_file_not_returned(
            self.login(self.local.owner, "author").get(self.url)
        )

    def test_edited_answer_hides_original_and_allows_edited_file(self):
        self.release_to_author()
        self.answer.edited_answer = "Edited answer"
        self.answer.save()
        f = File.objects.create(
            article_id=self.local.pk,
            mime_type="application/octet-stream",
            original_filename="edited.txt",
            uuid_filename=f"{uuid4()}.txt",
            owner=self.chief,
            privacy="owner",
        )
        edited = ReviewAssignmentAnswerFile.objects.create(
            answer=self.answer, file=f, edited=True
        )
        path = Path(edited.file_path).resolve()
        self.assertTrue(path.is_relative_to(Path(settings.BASE_DIR).resolve()))
        with path.open("xb") as stream:
            stream.write(self.payload)
        self.addCleanup(path.unlink, missing_ok=True)
        url = reverse(
            "review_attachment_download", args=[self.assignment.pk, f.uuid_filename]
        )
        client = self.login(self.local.owner, "author")
        self.assert_private_file_not_returned(client.get(self.url))
        self.assert_attachment(client.get(url))

    def test_public_review_with_consent_and_explicit_release(self):
        self.publish_review()
        self.assert_attachment(self.client.get(self.url))

    def test_public_review_requires_consent(self):
        self.publish_review()
        self.assignment.permission_to_make_public = False
        self.assignment.save()
        self.assert_private_file_not_returned(self.client.get(self.url), anonymous=True)

    def test_release_of_public_review_does_not_publish_hidden_answer(self):
        self.publish_review()
        self.answer.author_can_see = False
        self.answer.save()
        self.assert_private_file_not_returned(self.client.get(self.url), anonymous=True)

    def test_public_review_requires_published_article(self):
        self.publish_review()
        self.local.stage = STAGE_UNDER_REVIEW
        self.local.date_published = None
        self.local.save()
        self.assert_private_file_not_returned(self.client.get(self.url), anonymous=True)

    def test_assigned_section_editor_can_download(self):
        self.assert_attachment(self.login(self.section, "section-editor").get(self.url))

    def test_unassigned_section_editor_cannot_download(self):
        EditorAssignment.objects.filter(
            article=self.local, editor=self.section
        ).delete()
        self.assert_private_file_not_returned(
            self.login(self.section, "section-editor").get(self.url)
        )

    def test_manager_can_download(self):
        self.assert_attachment(
            self.login(self.manager, "journal-manager").get(self.url)
        )

    def test_file_relationship_must_match_article(self):
        self.attachment.file.article_id = self.other.pk
        self.attachment.file.save()
        self.assert_private_file_not_returned(
            self.login(self.chief, "editor-in-chief").get(self.url)
        )

    def test_valid_one_click_token_for_anonymous_assigned_reviewer(self):
        setting_handler.save_setting(
            "general", "enable_one_click_access", self.one, True
        )
        clear_cache()
        self.assert_attachment(
            self.client.get(self.url, {"access_code": self.assignment.access_code})
        )

    def test_one_click_disabled(self):
        setting_handler.save_setting(
            "general", "enable_one_click_access", self.one, False
        )
        clear_cache()
        self.assert_private_file_not_returned(
            self.client.get(self.url, {"access_code": self.assignment.access_code}),
            anonymous=True,
        )

    def test_wrong_one_click_token_not_a_file_credential(self):
        setting_handler.save_setting(
            "general", "enable_one_click_access", self.one, True
        )
        clear_cache()
        self.assert_private_file_not_returned(
            self.client.get(self.url, {"access_code": str(uuid4())}), anonymous=True
        )

    def test_valid_token_does_not_override_signed_in_author_role(self):
        setting_handler.save_setting(
            "general", "enable_one_click_access", self.one, True
        )
        clear_cache()
        client = self.login(self.reviewer, "author")
        self.assert_private_file_not_returned(
            client.get(self.url, {"access_code": self.assignment.access_code})
        )

    def test_review_answer_link_preserves_one_click_token_only_when_passed(self):
        plain = str(self.answer.render_answer())
        tokenized = str(
            self.answer.render_answer(access_code=self.assignment.access_code)
        )
        self.assertIn(self.url, plain)
        self.assertNotIn("access_code=", plain)
        self.assertIn("access_code=" + str(self.assignment.access_code), tokenized)

    def add_current_reviewer(self):
        round_obj = ReviewRound.objects.create(
            article=self.local,
            round_number=self.assignment.review_round.round_number + 1,
        )
        return helpers.create_review_assignment(
            journal=self.one,
            article=self.local,
            reviewer=self.other_reviewer,
            editor=self.chief,
            review_round=round_obj,
            is_complete=False,
        )

    def test_previous_round_sharing_preserved(self):
        self.add_current_reviewer()
        self.release_to_author()
        setting_handler.save_setting(
            "general",
            "display_completed_reviews_in_additional_rounds",
            self.one,
            True,
        )
        clear_cache()
        self.assert_attachment(
            self.login(self.other_reviewer, "reviewer").get(self.url)
        )

    def test_previous_round_sharing_via_current_one_click_token(self):
        current = self.add_current_reviewer()
        self.release_to_author()
        setting_handler.save_setting(
            "general", "enable_one_click_access", self.one, True
        )
        setting_handler.save_setting(
            "general",
            "display_completed_reviews_in_additional_rounds",
            self.one,
            True,
        )
        clear_cache()
        self.assert_attachment(
            self.client.get(self.url, {"access_code": current.access_code})
        )

    def test_explicit_shared_completed_review_preserved(self):
        current = self.add_current_reviewer()
        current.is_complete = True
        current.date_complete = timezone.now()
        current.save()
        self.release_to_author()
        self.local.reviews_shared = True
        self.local.save()
        setting_handler.save_setting(
            "general", "enable_share_reviews_decision", self.one, True
        )
        clear_cache()
        self.assert_attachment(
            self.login(self.other_reviewer, "reviewer").get(self.url)
        )

    def test_private_attachment_is_not_cacheable(self):
        response = self.login(self.reviewer, "reviewer").get(self.url)
        try:
            self.assertEqual(response.status_code, 200)
            self.assertIn("no-store", response.headers.get("Cache-Control", ""))
            self.assertIn("private", response.headers.get("Cache-Control", ""))
        finally:
            close_test_response(response)
