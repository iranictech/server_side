"""Journal and active-role isolation for the read-only dashboard queues."""

from datetime import timedelta
from unittest.mock import patch

from django.contrib.contenttypes.models import ContentType
from django.core.exceptions import PermissionDenied
from django.http import Http404
from django.test import RequestFactory, TestCase
from django.urls import reverse
from django.utils import timezone

from core import editorial_dashboard as dashboard, views
from core.models import AccountRole, Workflow
from review.models import DecisionDraft, EditorAssignment, ReviewAssignment, ReviewRound
from submission import models as sub
from utils.testing import helpers


class EditorialDashboardTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.press = helpers.create_press()
        cls.one, cls.two = helpers.create_journals()
        cls.workflow = cls.one.workflow()
        cls.two.workflow()
        cls.chief = helpers.create_user(
            "dashboard-chief@example.com",
            ["editor-in-chief", "section-editor", "author"],
            cls.one,
            is_active=True,
        )
        cls.section = helpers.create_user(
            "dashboard-section@example.com",
            ["section-editor"],
            cls.one,
            is_active=True,
        )
        cls.other_chief = helpers.create_user(
            "dashboard-other@example.com",
            ["editor-in-chief"],
            cls.one,
            is_active=True,
        )
        cls.staff = helpers.create_user(
            "dashboard-staff@example.com",
            ["author"],
            cls.one,
            is_active=True,
            is_staff=True,
        )
        cls.other_journal = helpers.create_user(
            "dashboard-foreign@example.com",
            ["editor-in-chief"],
            cls.two,
            is_active=True,
        )

        def article(title, stage, journal=cls.one):
            return helpers.create_article(journal, title=title, stage=stage)

        cls.awaiting = article("Awaiting assigned manuscript", sub.STAGE_UNASSIGNED)
        cls.review = article("Chief review manuscript", sub.STAGE_UNDER_REVIEW)
        cls.closed = article("Chief accepted publication", sub.STAGE_PUBLISHED)
        cls.section_work = article("Section-only assignment", sub.STAGE_UNDER_REVIEW)
        cls.other = article("Other chief manuscript", sub.STAGE_UNDER_REVIEW)
        cls.draft_only = article("Draft recipient only", sub.STAGE_UNDER_REVIEW)
        cls.production = article(
            "Chief typesetting manuscript", sub.STAGE_TYPESETTING_PLUGIN
        )
        cls.unsubmitted = article("Unsubmitted private draft", sub.STAGE_UNSUBMITTED)
        cls.foreign = article(
            "Foreign journal manuscript", sub.STAGE_UNDER_REVIEW, cls.two
        )
        cls.section_other = article("Other section manuscript", sub.STAGE_UNDER_REVIEW)

        for target, user, kind in (
            (cls.awaiting, cls.chief, "editor"),
            (cls.review, cls.chief, "editor"),
            (cls.closed, cls.chief, "editor"),
            (cls.production, cls.chief, "editor"),
            (cls.section_work, cls.chief, "section-editor"),
            (cls.other, cls.other_chief, "editor"),
            (cls.section_other, cls.section, "section-editor"),
            (cls.unsubmitted, cls.chief, "editor"),
            # A retained old assignment is not membership in another journal.
            (cls.foreign, cls.chief, "editor"),
        ):
            EditorAssignment.objects.create(
                article=target, editor=user, editor_type=kind
            )

        today = timezone.now().date()
        old_round = ReviewRound.objects.create(article=cls.review, round_number=1)
        current = ReviewRound.objects.create(article=cls.review, round_number=2)
        foreign_round = ReviewRound.objects.create(article=cls.foreign, round_number=1)
        section_round = ReviewRound.objects.create(
            article=cls.section_work, round_number=1
        )
        other_round = ReviewRound.objects.create(article=cls.other, round_number=1)

        def review_assignment(target, round_obj, **kwargs):
            return ReviewAssignment.objects.create(
                article=target,
                review_round=round_obj,
                reviewer=cls.staff,
                editor=cls.chief,
                date_due=kwargs.pop("date_due", today),
                **kwargs,
            )

        # Multiple overdue reviews must count as one manuscript.
        review_assignment(cls.review, current)
        review_assignment(cls.review, current)
        review_assignment(cls.review, old_round)
        review_assignment(cls.other, other_round, is_complete=True)
        review_assignment(cls.other, other_round, decision="withdrawn")
        review_assignment(cls.other, other_round, date_declined=timezone.now())
        review_assignment(cls.other, other_round, date_due=today + timedelta(days=2))
        review_assignment(cls.section_work, section_round)
        review_assignment(cls.foreign, foreign_round)
        # A past-round overdue review must not count for a manuscript with a later round.
        pending_round1 = ReviewRound.objects.create(
            article=cls.draft_only, round_number=1
        )
        ReviewRound.objects.create(article=cls.draft_only, round_number=2)
        review_assignment(cls.draft_only, pending_round1)

        DecisionDraft.objects.create(
            article=cls.draft_only,
            editor=cls.chief,
            section_editor=cls.section,
            decision="accept",
        )
        DecisionDraft.objects.create(
            article=cls.section_work,
            editor=cls.other_chief,
            section_editor=cls.chief,
            decision="accept",
            editor_decision="",
        )
        DecisionDraft.objects.create(
            article=cls.other,
            editor=cls.chief,
            section_editor=cls.section,
            decision="accept",
            editor_decision="accept",
        )
        DecisionDraft.objects.create(
            article=cls.closed,
            editor=cls.chief,
            section_editor=cls.section,
            decision="accept",
        )
        DecisionDraft.objects.create(
            article=cls.foreign,
            editor=cls.chief,
            section_editor=cls.section,
            decision="accept",
        )

    def request(self, role="editor-in-chief", user=None, journal=None, **params):
        req = RequestFactory().get("/", params)
        req.user = user or self.chief
        req.journal = journal or self.one
        req.press = self.press
        req.repository = None
        req.site_type = req.journal
        req.model_content_type = ContentType.objects.get_for_model(req.journal)
        req.active_role_slug = role
        req.journal_roles = list(
            AccountRole.objects.filter(
                user=req.user, journal=req.journal
            ).select_related("role")
        )
        req.session = {}
        return req

    def context(self, **kwargs):
        return dashboard.dashboard_context(self.request(**kwargs))

    def ids(self, ctx):
        return {row["article"].pk for row in ctx["article_rows"]}

    def queues(self, ctx, group):
        return {q.key: q for q in ctx[group]}

    def test_personal_assignments_use_exact_active_role_and_journal(self):
        c = self.context()
        self.assertTrue(c["can_oversee"])
        self.assertEqual(
            self.ids(c), {self.awaiting.pk, self.review.pk, self.production.pk}
        )
        self.assertEqual(self.queues(c, "personal_queues")["active"].count, 3)
        self.assertEqual(
            self.context(queue="awaiting-review")["selected_queue"].count, 1
        )
        self.assertEqual(
            self.ids(self.context(queue="awaiting-review")), {self.awaiting.pk}
        )
        self.assertEqual(self.ids(self.context(queue="closed")), {self.closed.pk})
        c = self.context(role="section-editor")
        self.assertFalse(c["can_oversee"])
        self.assertEqual(self.ids(c), {self.section_work.pk})
        self.assertEqual(c["journal_queues"], [])
        self.assertEqual(c["journal_attention"], [])

    def test_chief_journal_workflow_uses_configured_stage_counts(self):
        c = self.context(scope="journal", queue="unassigned")
        self.assertEqual(self.ids(c), {self.awaiting.pk})
        review_element = self.workflow.elements.get(element_name="review")
        c = self.context(scope="journal", queue=f"stage-{review_element.pk}")
        self.assertEqual(
            self.ids(c),
            {
                self.review.pk,
                self.section_work.pk,
                self.other.pk,
                self.draft_only.pk,
                self.section_other.pk,
            },
        )
        self.assertEqual(c["selected_queue"].count, review_element.articles.count())
        typeset = self.workflow.elements.get(element_name="typesetting")
        self.assertEqual(
            self.ids(self.context(scope="journal", queue=f"stage-{typeset.pk}")),
            {self.production.pk},
        )
        self.assertNotIn(self.foreign.pk, self.ids(c))

    def test_overdue_latest_round_only_and_distinct_manuscripts(self):
        self.assertEqual(self.ids(self.context(queue="overdue")), {self.review.pk})
        self.assertEqual(
            self.ids(self.context(scope="journal", queue="overdue")),
            {self.review.pk, self.section_work.pk},
        )
        self.assertEqual(
            self.ids(self.context(role="section-editor", queue="overdue")),
            {self.section_work.pk},
        )

    def test_pending_drafts_are_tasks_and_not_final_stages(self):
        self.assertEqual(
            self.ids(self.context(queue="decision-drafts")), {self.draft_only.pk}
        )
        self.assertEqual(
            self.ids(self.context(role="section-editor", queue="decision-drafts")),
            {self.section_work.pk},
        )
        self.assertEqual(
            self.ids(self.context(scope="journal", queue="decision-drafts")),
            {self.draft_only.pk, self.section_work.pk},
        )

    def test_section_editor_cannot_request_journal_scope(self):
        with self.assertRaises(PermissionDenied):
            self.context(role="section-editor", scope="journal", queue="unassigned")
        with self.assertRaises(PermissionDenied):
            views.dashboard(self.request(role="section-editor", scope="journal"))

    def test_non_editorial_role_forged_membership_and_staff_do_not_grant_workspace(
        self,
    ):
        for params in (
            {"role": "author"},
            {"role": "editor-in-chief", "user": self.staff},
            {"role": "editor-in-chief", "journal": self.two},
            {"role": "editor-in-chief", "user": self.section},
        ):
            with self.subTest(params=params):
                req = self.request(**params, scope="mine", queue="active")
                self.assertIsNone(dashboard.active_editorial_role(req))
                with self.assertRaises(PermissionDenied):
                    dashboard.dashboard_context(req)
                with self.assertRaises(PermissionDenied):
                    views.dashboard(req)

    def test_invalid_scope_and_queue_are_refused(self):
        with self.assertRaises(Http404):
            self.context(scope="not-a-scope")
        with self.assertRaises(Http404):
            self.context(queue="untrusted-input")

    def test_missing_workflow_does_not_create_records(self):
        Workflow.objects.filter(journal=self.one).delete()
        before = Workflow.objects.count()
        c = self.context()
        self.assertEqual(Workflow.objects.count(), before)
        self.assertEqual(self.queues(c, "personal_queues")["other-stage"].count, 1)

    def test_paginated_counts_match_data_grid(self):
        with patch.object(dashboard, "PAGE_SIZE", 2):
            first = self.context()
            second = self.context(page=2)
        self.assertEqual(first["selected_queue"].count, 3)
        self.assertEqual(len(self.ids(first)), 2)
        self.assertEqual(len(self.ids(second)), 1)
        self.assertFalse(self.ids(first) & self.ids(second))
        self.assertTrue(first["next_page_url"])
        self.assertTrue(second["previous_page_url"])

    def test_main_view_renders_new_workspace_without_other_role_dashboard(self):
        response = views.dashboard(self.request())
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "My Assignments")
        self.assertContains(response, "Journal Workflow")
        self.assertContains(response, self.review.title)
        self.assertNotContains(response, self.foreign.title)
        response = views.dashboard(self.request(role="section-editor"))
        self.assertContains(response, "My Assignments")
        self.assertNotContains(response, "Journal Workflow")
        self.assertContains(response, 'class="gold-queue-details"', count=1)
        self.assertContains(response, 'data-gold-dashboard-theme="v1"')
        self.assertContains(response, self.section_work.title)
        self.assertNotContains(response, self.review.title)

    def test_common_header_uses_current_journal_and_real_role_membership(self):
        req = self.request()
        response = views.dashboard(req)
        self.assertContains(response, 'data-gold-workspace-topbar="v1"')
        self.assertContains(response, "data-gold-sidebar-account")
        self.assertContains(response, req.journal.name)
        self.assertContains(response, 'aria-label="Active role"')
        for slug in ("editor-in-chief", "section-editor", "author"):
            switch_url = reverse("core_switch_active_role", kwargs={"role_slug": slug})
            self.assertContains(response, 'value="%s"' % switch_url)
        switch_url = reverse(
            "core_switch_active_role", kwargs={"role_slug": "editor-in-chief"}
        )
        self.assertContains(response, 'value="%s" selected' % switch_url)
        self.assertNotContains(
            response,
            'value="%s"'
            % reverse(
                "core_switch_active_role", kwargs={"role_slug": "journal-manager"}
            ),
        )
        self.assertContains(
            response,
            'action="%s" class="gold-global-search"'
            % reverse("core_active_submissions"),
        )
        self.assertContains(response, 'class="gold-task-alerts"')
        self.assertContains(response, 'class="gold-heading-actions"')
        other = views.dashboard(self.request(role="author"))
        self.assertContains(other, 'aria-label="Search this assignment queue"')
        self.assertNotContains(other, 'aria-label="Search active submissions"')
        self.assertNotContains(other, 'class="gold-task-alerts"')
        self.assertNotContains(other, "Journal Workflow")

    def test_native_submissions_search_header_passes_escaped_query(self):
        from django.template.loader import render_to_string

        req = self.request(q='Alpha < Beta & "quote"')
        html = render_to_string(
            "admin/core/active_submissions.html",
            {"request": req, "active_submissions": [], "sections": []},
            request=req,
        )
        self.assertIn('id="gold-submission-search"', html)
        self.assertIn('value="Alpha &lt; Beta &amp; &quot;quote&quot;"', html)
        self.assertIn(
            "submission_list.search(headerSearchInput.value.slice(0, 100))", html
        )

    def test_role_switch_resets_dashboard_queue_selection(self):
        base = reverse("core_dashboard")
        req = RequestFactory().post(
            base, {"next": base + "?scope=journal&queue=unassigned"}
        )
        req.user = self.chief
        req.journal = self.one
        req.session = {}
        response = views.switch_active_role(req, "section-editor")
        self.assertEqual(response.status_code, 302)
        self.assertEqual(response.url, base)
        self.assertEqual(
            req.session["janeway_active_roles"][str(self.one.pk)], "section-editor"
        )

    def test_role_switch_clears_personal_queue_and_search(self):
        base = reverse("core_dashboard")
        req = RequestFactory().post(base, {"next": base + "?work=incomplete&q=private"})
        req.user = self.chief
        req.journal = self.one
        req.session = {}
        response = views.switch_active_role(req, "section-editor")
        self.assertEqual(response.status_code, 302)
        self.assertEqual(response.url, base)

    def test_author_role_gets_personal_workspace_without_editorial_authority(self):
        with patch("core.views.render") as render:
            views.dashboard(self.request(role="author"))
            self.assertEqual(
                render.call_args.args[1], "admin/core/editorial_dashboard.html"
            )
            context = render.call_args.args[2]
            self.assertEqual(context["workspace_label"], "My Submissions")
            self.assertFalse(context["can_oversee"])
            self.assertFalse(context["journal_queues"])
            self.assertNotIn(self.review.pk, self.ids(context))

    def test_sidebar_is_single_menu_and_preserves_original_workflow_tools(self):
        url = reverse("core_dashboard")
        response = views.dashboard(self.request(queue="under-review"))
        self.assertContains(response, 'id="offCanvas"', count=1)
        # Both Main and adjacent pages use the same native expandable sidebar.
        self.assertContains(response, 'class="gold-queue-details"', count=2)
        self.assertContains(response, "gold-admin-theme")
        self.assertContains(response, 'data-gold-dashboard-theme="v1"')
        self.assertContains(response, 'id="main-assignments"', count=1)
        self.assertContains(response, 'id="main-workflow"', count=1)
        self.assertNotContains(response, 'class="ed-queues"')
        self.assertNotContains(response, 'class="ed-workspace"')
        # One queue link in the native sidebar and one in the workspace summary.
        self.assertContains(
            response, 'href="%s?scope=mine&amp;queue=under-review"' % url, count=2
        )
        # Only the selected queue is marked as the current page in the sidebar.
        import re

        selected_links = re.findall(
            r'<a\b[^>]*\baria-current="page"[^>]*>', response.content.decode()
        )
        self.assertEqual(len(selected_links), 1)
        self.assertNotContains(response, 'href="#">Workflow</a>')
        self.assertContains(response, "Workflow tools")
        self.assertContains(response, reverse("review_home"))

    def test_sidebar_on_other_pages_uses_same_counts_without_query_selection(self):
        from django.template.loader import render_to_string
        from core.templatetags.editorial_workspace import editorial_sidebar

        req = self.request(scope="unrelated-search", queue="other-view")
        sidebar = editorial_sidebar({"request": req})
        self.assertEqual(self.queues(sidebar, "personal_queues")["active"].count, 3)
        self.assertEqual(self.queues(sidebar, "personal_attention")["overdue"].count, 1)
        self.assertTrue(all(not q.selected for q in sidebar["personal_queues"]))
        html = render_to_string("admin/core/nav.html", {"request": req}, request=req)
        self.assertIn("My Assignments", html)
        self.assertIn("Journal Workflow", html)
        self.assertIn("scope=mine&amp;queue=active", html)
        self.assertNotIn('href="#">Workflow</a>', html)
        self.assertNotIn(self.foreign.title, html)
        req = self.request(role="section-editor", scope="journal")
        sidebar = editorial_sidebar({"request": req})
        self.assertEqual(self.queues(sidebar, "personal_queues")["active"].count, 1)
        self.assertEqual(sidebar["journal_queues"], [])
        html = render_to_string("admin/core/nav.html", {"request": req}, request=req)
        self.assertIn("My Assignments", html)
        self.assertNotIn("Journal Workflow", html)

    def test_sidebar_does_not_build_for_wrong_active_role_or_foreign_journal(self):
        from core.templatetags.editorial_workspace import editorial_sidebar

        for params in (
            {"role": "author"},
            {"role": "editor-in-chief", "journal": self.two},
            {"role": "editor-in-chief", "user": self.staff},
        ):
            with self.subTest(params=params):
                req = self.request(**params)
                with patch(
                    "core.templatetags.editorial_workspace.build_editorial_queues"
                ) as build:
                    self.assertIsNone(editorial_sidebar({"request": req}))
                    build.assert_not_called()

    def test_workflow_editor_remains_staff_only_and_not_duplicated(self):
        edit_url = reverse("core_journal_workflow")
        response = views.dashboard(self.request())
        self.assertNotContains(response, 'href="%s"' % edit_url)
        self.assertEqual(views.journal_workflow(self.request()).status_code, 302)
        self.assertEqual(views.order_workflow_elements(self.request()).status_code, 302)

        self.chief.is_staff = True
        self.chief.save(update_fields=["is_staff"])
        response = views.dashboard(self.request())
        self.assertContains(response, 'href="%s"' % edit_url, count=1)
        self.assertContains(response, "Edit Workflow")
        # Staff access is also retained when the active role is Section Editor.
        response = views.dashboard(self.request(role="section-editor"))
        self.assertContains(response, 'href="%s"' % edit_url, count=1)
        self.assertNotContains(response, "Journal Workflow")

    def test_configured_workflow_reorder_is_reflected_in_sidebar(self):
        self.chief.is_staff = True
        self.chief.save(update_fields=["is_staff"])
        before = list(
            self.workflow.elements.order_by("order", "element_name", "pk").values_list(
                "pk", flat=True
            )
        )
        self.assertGreater(len(before), 1)
        desired = list(reversed(before))
        req = self.request()
        req.method = "POST"
        req.POST = RequestFactory().post("/", {"element[]": desired}).POST
        response = views.order_workflow_elements(req)
        self.assertEqual(response.status_code, 200)
        self.assertEqual(
            list(
                self.workflow.elements.order_by(
                    "order", "element_name", "pk"
                ).values_list("pk", flat=True)
            ),
            desired,
        )
        sidebar = dashboard.build_editorial_queues(self.request())
        self.assertEqual(
            [q.key for q in sidebar["journal_queues"] if q.key.startswith("stage-")],
            ["stage-%s" % pk for pk in desired],
        )

    def test_publication_tools_moved_out_of_main_sidebar(self):
        response = views.dashboard(self.request())
        self.assertContains(response, "My Assignments")
        self.assertContains(response, "Journal Workflow")
        self.assertContains(response, 'href="%s"' % reverse("core_manager_index"))
        self.assertNotContains(response, "Back Content")
        for name in (
            "manage_issues",
            "manage_archive",
            "manage_rejected_archived_archive",
            "publication_schedule",
        ):
            self.assertNotContains(response, 'href="%s"' % reverse(name))

    def test_publication_archive_group_visible_for_authorized_manager_users(self):
        manager = helpers.create_user(
            "publication-manager@example.com",
            ["journal-manager"],
            self.one,
            is_active=True,
        )
        actors = [
            (self.chief, "editor-in-chief"),
            (manager, "journal-manager"),
            (self.staff, "author"),
        ]
        for actor, role in actors:
            with self.subTest(role=role):
                req = self.request(role=role, user=actor)
                # Unrelated optional support-message setting is not needed.
                with patch("core.views.logic.render_nested_setting", return_value=""):
                    response = views.manager_index(req)
                self.assertEqual(response.status_code, 200)
                self.assertContains(response, 'data-gold-dashboard-theme="v1"')
                self.assertContains(response, "gold-admin-theme")
                self.assertContains(
                    response, "<h2>Publication &amp; Archive</h2>", count=1
                )
                self.assertContains(response, "<h2>Article Settings</h2>", count=1)
                self.assertNotContains(response, "Back Content")
                for name in (
                    "manage_issues",
                    "manage_archive",
                    "manage_rejected_archived_archive",
                    "publication_schedule",
                ):
                    self.assertContains(response, 'href="%s"' % reverse(name), count=1)
                self.assertContains(response, "Rejected &amp; Archived")

    def test_publication_navigation_does_not_grant_unprivileged_roles(self):
        from journal import views as journal_views

        for actor, role in (
            (self.chief, "author"),
            (self.section, "section-editor"),
        ):
            for protected in (
                views.manager_index,
                journal_views.manage_issues,
                journal_views.published_article_archive,
                journal_views.rejected_archived_article_archive,
                journal_views.publication_schedule,
            ):
                with self.subTest(role=role, view=protected.__name__):
                    with self.assertRaises(PermissionDenied):
                        protected(self.request(role=role, user=actor))
