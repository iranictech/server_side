"""Regression tests for the four protected managerial sections."""

from unittest.mock import patch

from django.core.exceptions import PermissionDenied
from django.contrib.contenttypes.models import ContentType
from django.http import Http404, HttpResponse
from django.test import RequestFactory, TestCase

from core import views, models, logic
from cms import views as cms_views
from comms import views as news_views, models as news_models
from cron import views as cron_views
from journal import views as journal_views, metrics_views
from security.journal_management import (
    can_manage_journal,
    journal_management_required,
    require_manager_role_change,
    require_protected_account_admin,
)
from security.templatetags.securitytags import can_manage_journal_settings
from core.homepage_elements.featured import views as featured
from core.homepage_elements.news import views as home_news
from utils.testing import helpers


class JournalManagementTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        helpers.create_press()
        cls.one, cls.two = helpers.create_journals()
        for role in ("journal-manager", "editor", "editor-in-chief", "reviewer"):
            models.Role.objects.get_or_create(
                slug=role, defaults={"name": role.replace("-", " ").title()}
            )
        cls.manager = helpers.create_user(
            "boundary-manager@example.com",
            roles=["journal-manager", "editor-in-chief"],
            journal=cls.one,
            is_active=True,
        )
        cls.chief = helpers.create_user(
            "boundary-chief@example.com",
            roles=["editor-in-chief"],
            journal=cls.one,
            is_active=True,
        )
        cls.editor = helpers.create_user(
            "boundary-editor@example.com",
            roles=["editor"],
            journal=cls.one,
            is_active=True,
        )
        cls.reviewer = helpers.create_user(
            "boundary-reviewer@example.com",
            roles=["reviewer"],
            journal=cls.one,
            is_active=True,
        )
        cls.staff = helpers.create_user(
            "boundary-staff@example.com",
            roles=["editor-in-chief"],
            journal=cls.one,
            is_staff=True,
            is_active=True,
        )
        cls.manager_role = models.Role.objects.get(slug="journal-manager")

    def request(self, actor, slug, method="get", journal=None, data=None):
        request = getattr(RequestFactory(), method)("/manage/", data or {})
        request.user = actor
        request.journal = self.one if journal is None else journal
        request.active_role_slug = slug
        request.site_type = request.journal
        request.model_content_type = ContentType.objects.get_for_model(request.journal)
        return request

    def test_role_and_journal_are_both_required(self):
        self.assertTrue(
            can_manage_journal(self.request(self.manager, "journal-manager"))
        )
        for actor, role, journal in [
            (self.manager, "editor-in-chief", self.one),
            (self.manager, None, self.one),
            (self.manager, "journal-manager", self.two),
            (self.chief, "journal-manager", self.one),
            (self.editor, "editor", self.one),
            (self.reviewer, "reviewer", self.one),
        ]:
            with self.subTest(role=role, actor=actor.pk, journal=journal.pk):
                request = self.request(actor, role, journal=journal)
                self.assertFalse(can_manage_journal(request))
                self.assertFalse(can_manage_journal_settings({"request": request}))

    @patch("core.views.render", return_value=HttpResponse("OK"))
    def test_staff_retains_press_wide_journal_management(self, mocked_render):
        for journal in (self.one, self.two):
            request = self.request(self.staff, "editor-in-chief", journal=journal)
            self.assertTrue(can_manage_journal(request))
            self.assertTrue(can_manage_journal_settings({"request": request}))
            self.assertEqual(views.settings_index(request).status_code, 200)

    def test_manager_guard_preserves_press_authorization(self):
        @journal_management_required
        def existing_view(request):
            return HttpResponse("legacy")

        request = self.request(self.staff, None)
        request.journal = None
        self.assertEqual(existing_view(request).status_code, 200)

    def test_management_views_deny_get_and_post_for_other_roles(self):
        protected = (
            (views.settings_index, {}),
            (views.edit_setting, {"setting_group": "email", "setting_name": "sample"}),
            (views.edit_settings_group, {"display_group": "journal"}),
            (views.edit_settings_group, {"display_group": "news"}),
            (views.edit_settings_group, {"display_group": "styling"}),
            (views.edit_settings_group, {"display_group": "images"}),
            (views.edit_settings_group, {"display_group": "editorial"}),
            (views.settings_home, {}),
            (views.journal_home_order, {}),
            (views.contacts, {}),
            (views.edit_contacts, {"contact_id": 99}),
            (views.contacts_order, {}),
            (views.editorial_team, {}),
            (views.edit_editorial_group, {"group_id": 99}),
            (views.add_member_to_group, {"group_id": 99}),
            (views.editorial_ordering, {"type_to_order": "group"}),
            (views.editorial_ordering, {"type_to_order": "member", "group_id": 99}),
            (views.email_templates, {}),
            (cms_views.index, {}),
            (cms_views.page_manage, {"page_id": 99}),
            (cms_views.nav, {"nav_id": 99}),
            (cms_views.file_list, {}),
            (cms_views.file_upload, {}),
            (cms_views.submission_items, {}),
            (cms_views.order_submission_items, {}),
            (cms_views.edit_or_create_submission_item, {"item_id": 99}),
            (news_views.manage_news_list, {}),
            (news_views.manage_news, {"news_pk": 99}),
            (cron_views.reminders_index, {}),
            (cron_views.manage_reminder, {"reminder_id": 99}),
            (
                cron_views.create_template,
                {"reminder_id": 99, "template_name": "example"},
            ),
            (cron_views.readers_index, {}),
            (journal_views.journal_footer_settings, {}),
            (metrics_views.journal_metrics_manager, {}),
            (featured.featured_articles_order, {}),
            (home_news.news_config, {}),
        )
        for actor, role in (
            (self.chief, "editor-in-chief"),
            (self.editor, "editor"),
            (self.manager, "editor-in-chief"),
            (self.reviewer, "reviewer"),
        ):
            for method in ("get", "post"):
                for view, kwargs in protected:
                    with self.subTest(
                        actor=actor.pk, method=method, view=view.__name__, kwargs=kwargs
                    ):
                        with self.assertRaises(PermissionDenied):
                            view(self.request(actor, role, method), **kwargs)

    @patch("core.views.render", return_value=HttpResponse("OK"))
    def test_active_manager_can_use_email_templates_and_advanced_settings(
        self, mocked_render
    ):
        request = self.request(self.manager, "journal-manager")
        self.assertEqual(views.email_templates(request).status_code, 200)
        self.assertEqual(views.settings_index(request).status_code, 200)
        self.assertTrue(can_manage_journal_settings({"request": request}))

    def test_only_staff_may_change_manager_membership(self):
        for actor in (self.chief, self.editor, self.manager):
            with self.assertRaises(PermissionDenied):
                require_manager_role_change(actor, "journal-manager")
            require_manager_role_change(actor, "reviewer")
        require_manager_role_change(self.staff, "journal-manager")
        request = self.request(self.editor, "editor")
        with self.assertRaises(PermissionDenied):
            views.role_action(request, "journal-manager", self.editor.pk, "add")
        with self.assertRaises(PermissionDenied):
            logic.handle_add_users_to_role(
                [self.editor.pk], self.manager_role.pk, request
            )
        self.assertFalse(self.editor.is_journal_manager(self.one))

    def test_nonstaff_cannot_modify_privileged_account(self):
        with self.assertRaises(PermissionDenied):
            require_protected_account_admin(self.editor, self.manager)
        with self.assertRaises(PermissionDenied):
            require_protected_account_admin(self.editor, self.staff)
        require_protected_account_admin(self.editor, self.reviewer)
        require_protected_account_admin(self.staff, self.manager)

    def test_manager_cannot_edit_news_belonging_to_other_journal(self):
        news = news_models.NewsItem.objects.create(
            content_type=ContentType.objects.get_for_model(self.two),
            object_id=self.two.pk,
            posted_by=self.manager,
            title="Other journal",
            body="Other journal news",
        )
        with self.assertRaises(Http404):
            news_views.manage_news(
                self.request(self.manager, "journal-manager"), news_pk=news.pk
            )

    def test_featured_scientific_note_access_not_home_configuration(self):
        request = self.request(
            self.chief, "editor-in-chief", "post", data={"article_id": 99}
        )
        with self.assertRaises(PermissionDenied):
            featured.featured_articles(request)
        request = self.request(
            self.chief, "editor-in-chief", "post", data={"save_note": "invalid"}
        )
        with self.assertRaises(Http404):
            featured.featured_articles(request)
        request = self.request(
            self.chief,
            "editor-in-chief",
            "post",
            data={"save_note": "99", "delete": "99"},
        )
        with self.assertRaises(PermissionDenied):
            featured.featured_articles(request)

    @patch("core.views.render", return_value=HttpResponse("OK"))
    @patch("core.views.logic.get_settings_to_edit", return_value=([], "general"))
    def test_review_settings_still_reach_original_view(self, get_settings, render):
        # No global ban was applied to the Review settings route.
        with self.assertRaises(Http404):
            views.edit_settings_group(self.request(self.editor, "editor"), "review")
        get_settings.assert_called_once()

    @patch("core.views.cache.clear")
    def test_nonstaff_manager_does_not_gain_global_cache_control(self, clear):
        # Existing Django staff decorator retained, even for active manager.
        response = views.flush_cache(self.request(self.manager, "journal-manager"))
        self.assertEqual(response.status_code, 302)
        clear.assert_not_called()
