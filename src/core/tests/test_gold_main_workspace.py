from django.core.exceptions import PermissionDenied
from django.http import Http404
from django.test import TestCase, RequestFactory
from django.urls import reverse
from django.utils import timezone

from core import gold_main_workspace as main
from core.models import AccountRole
from copyediting.models import CopyeditAssignment
from typesetting.models import TypesettingAssignment, TypesettingRound, GalleyProofing
from review.models import EditorAssignment, ReviewAssignment, ReviewRound
from submission import models as sub
from utils.testing import helpers


class MainWorkspaceTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.press = helpers.create_press()
        cls.journal, cls.foreign = helpers.create_journals()
        cls.journal.workflow()
        cls.user = helpers.create_user(
            "main-user@example.org",
            [
                "editor-in-chief",
                "section-editor",
                "author",
                "reviewer",
                "copyeditor",
                "typesetter",
                "proofreader",
            ],
            cls.journal,
            is_active=True,
        )
        cls.other = helpers.create_user(
            "main-other@example.org", ["reviewer"], cls.journal, is_active=True
        )
        cls.a = helpers.create_article(
            cls.journal, title="Own manuscript Alpha", stage=sub.STAGE_UNDER_REVIEW
        )
        cls.b = helpers.create_article(
            cls.journal, title="Unrelated manuscript Beta", stage=sub.STAGE_UNDER_REVIEW
        )
        cls.c = helpers.create_article(
            cls.foreign, title="Foreign manuscript Gamma", stage=sub.STAGE_UNDER_REVIEW
        )
        cls.draft = helpers.create_article(
            cls.journal, title="Own draft", stage=sub.STAGE_UNSUBMITTED, owner=cls.user
        )
        cls.foreign_draft = helpers.create_article(
            cls.foreign,
            title="Foreign draft",
            stage=sub.STAGE_UNSUBMITTED,
            owner=cls.user,
        )
        for article, who, kind in [
            (cls.b, cls.user, "editor"),
            (cls.a, cls.user, "section-editor"),
            (cls.c, cls.user, "section-editor"),
        ]:
            EditorAssignment.objects.create(
                article=article, editor=who, editor_type=kind
            )
        for article, who in [(cls.a, cls.user), (cls.b, cls.other), (cls.c, cls.user)]:
            rr = ReviewRound.objects.create(article=article, round_number=1)
            ReviewAssignment.objects.create(
                article=article,
                reviewer=who,
                review_round=rr,
                date_due=timezone.now().date(),
                date_accepted=None,
            )
        cls.other.snapshot_as_author(cls.a)
        for article, assignee in [
            (cls.a, cls.user),
            (cls.b, cls.other),
            (cls.c, cls.user),
        ]:
            CopyeditAssignment.objects.create(
                article=article, copyeditor=assignee, editor=cls.user
            )
            row = TypesettingRound.objects.create(article=article)
            TypesettingAssignment.objects.create(
                round=row,
                manager=cls.user,
                typesetter=assignee,
                due=timezone.now().date(),
            )
            GalleyProofing.objects.create(
                round=row, manager=cls.user, proofreader=assignee, due=timezone.now()
            )

    def request(self, slug, **params):
        r = RequestFactory().get(reverse("core_dashboard"), params)
        r.user, r.journal, r.press = self.user, self.journal, self.press
        r.active_role_slug = slug
        r.journal_roles = list(
            AccountRole.objects.filter(
                user=self.user, journal=self.journal
            ).select_related("role")
        )
        r.session = {}
        return r

    def ids(self, context):
        return {row["article"].pk for row in context["article_rows"]}

    def test_search_is_intersection_not_union_with_authorized_articles(self):
        self.assertEqual(
            self.ids(main.editorial_context(self.request("section-editor", q="Alpha"))),
            {self.a.pk},
        )
        for q in ("Beta", "Gamma", str(self.c.pk)):
            self.assertEqual(
                self.ids(main.editorial_context(self.request("section-editor", q=q))),
                set(),
            )

    def test_charts_aggregate_is_journal_scoped_and_section_editor_denied(self):
        c = main.editorial_context(
            self.request("editor-in-chief", scope="journal", queue="all-stages")
        )
        self.assertEqual(c["workflow_total"], c["selected_queue"].count)
        self.assertIn(self.a.pk, self.ids(c))
        self.assertIn(self.b.pk, self.ids(c))
        self.assertNotIn(self.c.pk, self.ids(c))
        self.assertNotIn(self.draft.pk, self.ids(c))
        with self.assertRaises(PermissionDenied):
            main.editorial_context(
                self.request("section-editor", scope="journal", queue="all-stages")
            )

    def test_author_drafts_include_only_owned_in_current_journal(self):
        req = self.request("author", work="incomplete")
        c = main.personal_context(req, "author")
        self.assertEqual(self.ids(c), {self.draft.pk})
        self.assertFalse(c["can_oversee"])
        self.assertEqual(c["article_rows"][0]["action_label"], "Continue")

    def test_reviewer_has_no_author_identity_and_no_foreign_or_unassigned_articles(
        self,
    ):
        req = self.request("reviewer", work="new")
        c = main.personal_context(req, "reviewer")
        self.assertEqual(self.ids(c), {self.a.pk})
        self.assertFalse(c["show_author"])
        self.assertEqual(c["article_rows"][0]["author"], "")
        self.assertEqual(c["article_rows"][0]["action_url"], reverse("review_requests"))
        self.assertFalse(c["journal_queues"])

    def test_personal_role_requires_exact_membership(self):
        req = self.request("reviewer")
        AccountRole.objects.filter(
            user=self.user, journal=self.journal, role__slug="reviewer"
        ).delete()
        self.assertIsNone(main.active_personal_role(req))
        with self.assertRaises(PermissionDenied):
            main.personal_context(req, "reviewer")

    def test_invalid_sort_page_size_and_queue(self):
        c = main.editorial_context(
            self.request(
                "editor-in-chief", size="10000", sort="invalid", direction="bad"
            )
        )
        self.assertEqual(c["page_size"], 10)
        self.assertEqual(c["sort_key"], "date")
        self.assertEqual(c["sort_direction"], "desc")
        with self.assertRaises(Http404):
            main.personal_context(self.request("author", work="foreign"), "author")

    def test_remaining_personal_roles_only_render_personal_queues(self):
        for role in ("copyeditor", "typesetter", "proofreader"):
            with self.subTest(role=role):
                k = {
                    "copyeditor": "new",
                    "typesetter": "ts-active",
                    "proofreader": "galley-active",
                }[role]
                c = main.personal_context(self.request(role, work=k), role)
                self.assertFalse(c["can_oversee"])
                self.assertFalse(c["journal_queues"])
                self.assertEqual(self.ids(c), {self.a.pk})
                self.assertFalse(c["show_author"])
                self.assertTrue(c["article_rows"][0]["action_url"])
