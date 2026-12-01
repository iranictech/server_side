"""Assignment-facing role labels, without changes to persisted email settings."""

from unittest.mock import patch

from django.contrib import messages
from django.test import RequestFactory, TestCase
from django.contrib.contenttypes.models import ContentType

from review import logic, views
from review.models import EditorAssignment
from utils import setting_handler
from utils.testing import helpers


LEGACY_BODY = (
    "<p>You have been assigned as an editor to a manuscript.</p>"
    "<p>If you are unable to be the editor for this article, please reply.</p>"
)


class AssignmentLabelTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.press = helpers.create_press()
        cls.journal, _ = helpers.create_journals()
        cls.chief = helpers.create_user(
            "label-chief@example.com", ["editor-in-chief"], cls.journal, is_active=True
        )
        cls.section = helpers.create_user(
            "label-section@example.com", ["section-editor"], cls.journal, is_active=True
        )
        cls.article = helpers.create_article(cls.journal)

    def request(self, slug="editor-in-chief", write=False):
        req = RequestFactory().post("/") if write else RequestFactory().get("/")
        if write:
            req._dont_enforce_csrf_checks = True
        req.user = self.chief
        req.journal = self.journal
        req.active_role_slug = slug
        req.repository = None
        req.press = self.press
        req.site_type = self.journal
        req.model_content_type = ContentType.objects.get_for_model(self.journal)
        req.session = {}
        return req

    def make_assignment(self, slug):
        user = self.chief if slug == "editor" else self.section
        return EditorAssignment.objects.create(
            article=self.article, editor=user, editor_type=slug
        )

    def test_legacy_templates_display_correct_role_without_db_changes(self):
        setting_handler.save_setting(
            "email", "editor_assignment", self.journal, LEGACY_BODY
        )
        for slug, label in (
            ("editor", "Editor-in-Chief"),
            ("section-editor", "Section Editor"),
        ):
            with self.subTest(slug=slug):
                assignment = self.make_assignment(slug)
                form = logic.assignment_email_form(
                    self.request(), self.article, assignment.editor, assignment
                )
                self.assertIn(f"the role of {label}", form.fields["body"].initial)
                self.assertIn(f"serve as {label}", form.fields["body"].initial)
                self.assertNotIn("as an editor to", form.fields["body"].initial)
        self.assertEqual(
            setting_handler.get_setting(
                "email", "editor_assignment", self.journal
            ).value,
            LEGACY_BODY,
        )

    def test_custom_template_is_preserved(self):
        custom = "<p>Our journal's custom message for the editor.</p>"
        setting_handler.save_setting("email", "editor_assignment", self.journal, custom)
        assignment = self.make_assignment("editor")
        form = logic.assignment_email_form(
            self.request(), self.article, assignment.editor, assignment
        )
        self.assertEqual(form.fields["body"].initial, custom)

    def test_bound_email_text_is_not_rewritten(self):
        assignment = self.make_assignment("editor")
        body = "<p>Manually entered editor text.</p>"
        form = logic.assignment_email_form(
            self.request(),
            self.article,
            assignment.editor,
            assignment,
            {"subject": "Test", "body": body},
        )
        self.assertTrue(form.is_valid(), form.errors)
        self.assertEqual(form.cleaned_data["body"], body)

    def test_new_assignment_notification_uses_actual_role(self):
        for user, slug, label in (
            (self.chief, "editor-in-chief", "Editor-in-Chief"),
            (self.section, "section-editor", "Section Editor"),
        ):
            with (
                self.subTest(slug=slug),
                patch("review.views.messages.add_message") as msg,
            ):
                req = self.request(write=True)
                response = views.assign_editor(req, self.article.pk, user.pk, slug)
                self.assertEqual(response.status_code, 302)
                msg.assert_called_once_with(
                    req,
                    messages.SUCCESS,
                    f"{user.full_name()} added as {label}.",
                )

    def test_duplicate_is_warning_not_success(self):
        assignment = self.make_assignment("editor")
        with patch("review.views.messages.add_message") as msg:
            views.assign_editor(
                self.request(write=True),
                self.article.pk,
                assignment.editor_id,
                "editor-in-chief",
            )
            self.assertEqual(msg.call_count, 1)
            self.assertEqual(msg.call_args.args[1], messages.WARNING)
            self.assertIn("already assigned as Editor-in-Chief", msg.call_args.args[2])

    def test_fresh_default_template_uses_dynamic_role(self):
        assignment = self.make_assignment("section-editor")
        form = logic.assignment_email_form(
            self.request(), self.article, assignment.editor, assignment
        )
        self.assertIn("the role of Section Editor", form.fields["body"].initial)
