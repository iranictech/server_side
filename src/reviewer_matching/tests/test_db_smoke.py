import os

from django.db import connection
from django.test import TestCase

from core.models import Account
from journal.models import Journal
from submission.models import Article


class ReviewerMatchingDatabaseSmokeTests(TestCase):
    """Ensure the test schema supports Janeway's core models."""

    def _assert_disposable_database(self):
        actual = str(connection.settings_dict["NAME"])
        if connection.vendor == "sqlite":
            # The Django test runner must use an in-memory database.
            self.assertIn("memory", actual.lower())
            return

        # The PostgreSQL matrix runs exclusively against a disposable
        # GitHub-hosted service. Fail closed for other database targets.
        self.assertEqual(connection.vendor, "postgresql")
        self.assertEqual(os.environ.get("GITHUB_ACTIONS"), "true")
        self.assertEqual(os.environ.get("DB_VENDOR"), "postgres")
        self.assertEqual(actual, "gold_ci_test")
        self.assertEqual(connection.settings_dict["HOST"], "127.0.0.1")
        self.assertEqual(str(connection.settings_dict["PORT"]), "5432")
        self.assertEqual(connection.settings_dict["USER"], "gold_ci")
        with connection.cursor() as cursor:
            cursor.execute("SELECT current_database(), current_user")
            self.assertEqual(cursor.fetchone(), ("gold_ci_test", "gold_ci"))

    def test_models_can_be_queried(self):
        self._assert_disposable_database()

        tables = set(connection.introspection.table_names())

        models = (Account, Journal, Article)

        for model in models:
            with self.subTest(model=model.__name__):
                self.assertIn(model._meta.db_table, tables)

                # Actual ORM query against the test database.
                count = model.objects.count()

                self.assertIsInstance(count, int)

    def test_database_is_not_production(self):
        self._assert_disposable_database()
