from django.test import TestCase
from django.urls import reverse
from utils.testing import helpers


class ManagerUITest(TestCase):
    def test_active_role_switch(self):
        helpers.create_press()
        journal, _ = helpers.create_journals()

        user = helpers.create_user(
            "manager-ui@example.com",
            roles=["journal-manager", "editor-in-chief", "editor"],
            journal=journal,
            is_active=True,
        )

        self.client.force_login(user)

        headings = [
            "Journal Settings",
            "News",
            "Content",
            "Cache, Cron &amp; Emails",
        ]

        for role in ["journal-manager", "editor-in-chief", "editor"]:
            session = self.client.session
            session["janeway_active_roles"] = {str(journal.pk): role}
            session.save()

            response = self.client.get(reverse("core_manager_index"))
            self.assertEqual(response.status_code, 200)

            for heading in headings:
                if role == "journal-manager":
                    self.assertContains(response, f"<h2>{heading}</h2>", html=True)
                else:
                    self.assertNotContains(response, f"<h2>{heading}</h2>", html=True)

            if role != "journal-manager":
                for name in [
                    "core_settings_index",
                    "core_manager_news",
                    "cms_index",
                    "core_email_templates",
                    "cron_reminders",
                ]:
                    self.assertEqual(
                        self.client.get(reverse(name)).status_code,
                        403,
                    )

            print("UI VERIFIED:", role)
