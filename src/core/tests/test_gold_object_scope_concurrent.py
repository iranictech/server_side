"""Verify actual concurrent draft approvals with separate PostgreSQL transactions."""

import queue
import threading
import time
from unittest.mock import patch

from django.db import connection, connections
from django.test import Client, TransactionTestCase, skipUnlessDBFeature
from django.urls import reverse

from core.tests.test_gold_object_scope_validation import (
    ObjectScopeFixtures,
    close_test_response,
)
from review.models import DecisionDraft, EditorAssignment
from utils.testing import helpers
from utils.shared import clear_cache


@skipUnlessDBFeature("has_select_for_update")
class ConcurrentDecisionApproval(TransactionTestCase):
    def setUp(self):
        super().setUp()
        self.assertEqual(connection.vendor, "postgresql")
        clear_cache()
        # The existing synthetic fixture is reused outside TestCase's outer
        # transaction, so both independent HTTP requests see committed rows.
        ObjectScopeFixtures.setUpTestData.__func__(type(self))

    def client_as(self, user, role):
        client = Client()
        client.force_login(user)
        session = client.session
        session["janeway_active_roles"] = {str(self.one.pk): role}
        session.save()
        return client

    def test_competing_final_decisions_serialize_on_the_article(self):
        self.local_draft.decision = "decline"
        self.local_draft.save()
        second_editor = helpers.create_user(
            "scope-concurrent-section@example.com",
            ["section-editor"],
            self.one,
            is_active=True,
        )
        EditorAssignment.objects.create(
            article=self.local,
            editor=second_editor,
            editor_type="section-editor",
        )
        competing = DecisionDraft.objects.create(
            article=self.local,
            editor=self.chief,
            section_editor=second_editor,
            decision="accept",
            email_message="Synthetic competing proposal",
        )
        chief = self.client_as(self.chief, "editor-in-chief")
        manager = self.client_as(self.manager, "journal-manager")
        first_url = reverse(
            "review_manage_draft", args=[self.local.pk, self.local_draft.pk]
        )
        second_url = reverse("review_manage_draft", args=[self.local.pk, competing.pk])
        emitted = threading.Event()
        release = threading.Event()
        outputs = queue.Queue()
        errors = queue.Queue()
        lock_pid = {}
        lock_sql_size = {}
        lock_attempt = {"first": threading.Event(), "second": threading.Event()}

        def dispatch(*args, **kwargs):
            # Real decision action has already updated the article in the
            # first transaction. Delay only external event delivery.
            if not emitted.is_set():
                emitted.set()
                if not release.wait(35):
                    raise RuntimeError("Timed out waiting to release first decision")
            return None

        def approve(label, client, url):
            def observe(execute, sql, params, many, context):
                # Observe the actual query without changing the execution or
                # using pg_stat_activity's possibly truncated query text.
                if "FOR UPDATE" in sql.upper() and "submission_article" in sql.lower():
                    raw = context["connection"].connection
                    pid = (
                        raw.get_backend_pid()
                        if hasattr(raw, "get_backend_pid")
                        else raw.info.backend_pid
                    )
                    lock_pid[label] = pid
                    lock_sql_size[label] = len(sql.encode("utf-8"))
                    lock_attempt[label].set()
                return execute(sql, params, many, context)

            try:
                with connections["default"].execute_wrapper(observe):
                    response = client.post(
                        url,
                        {
                            "accept_draft": "1",
                            "email_message": "Synthetic concurrency test",
                        },
                    )
                outputs.put((label, response.status_code))
                close_test_response(response)
            except BaseException as exc:
                errors.put((label, repr(exc)))
            finally:
                connections.close_all()

        one = threading.Thread(
            target=approve, args=("first", chief, first_url), daemon=True
        )
        two = threading.Thread(
            target=approve, args=("second", manager, second_url), daemon=True
        )
        lock_observed = False
        with patch(
            "review.views.event_logic.Events.raise_event", side_effect=dispatch
        ) as event:
            one.start()
            try:
                self.assertTrue(
                    emitted.wait(15), "First real decision did not reach event dispatch"
                )
                self.assertTrue(
                    lock_attempt["first"].is_set(),
                    "First approval did not issue an article row lock",
                )
                two.start()
                # Wait until the second HTTP request actually reaches the
                # row-lock query, or returns without reaching it.
                deadline = time.monotonic() + 8
                while not lock_attempt["second"].wait(0.05):
                    if not two.is_alive() or time.monotonic() >= deadline:
                        break
                if lock_attempt["second"].is_set():
                    self.assertNotEqual(lock_pid["first"], lock_pid["second"])
                    deadline = time.monotonic() + 8
                    while time.monotonic() < deadline:
                        with connection.cursor() as cursor:
                            cursor.execute(
                                "SELECT %s = ANY(pg_blocking_pids(%s))",
                                [lock_pid["first"], lock_pid["second"]],
                            )
                            lock_observed = cursor.fetchone()[0]
                        if lock_observed or not two.is_alive():
                            break
                        time.sleep(0.05)
            finally:
                release.set()
                one.join(30)
                if two.ident is not None:
                    two.join(30)
            result = dict(outputs.queue)
            print(
                "CONCURRENCY:",
                "backend_pids=",
                lock_pid,
                "sql_bytes=",
                lock_sql_size,
                "first_blocks_second=",
                lock_observed,
                "http_status=",
                result,
                "errors=",
                list(errors.queue),
                flush=True,
            )
            self.assertFalse(
                one.is_alive() or two.is_alive(), "Requests did not finish"
            )
            self.assertTrue(errors.empty(), list(errors.queue))
            self.assertTrue(
                lock_observed, "No actual competing article lock from first backend"
            )
            self.assertEqual(result.get("first"), 302)
            self.assertIn(result.get("second"), (403, 404))
            self.assertEqual(event.call_count, 1)

        self.local.refresh_from_db()
        self.local_draft.refresh_from_db()
        competing.refresh_from_db()
        self.assertEqual(self.local.stage, "Rejected")
        self.assertIsNotNone(self.local.date_declined)
        self.assertIsNone(self.local.date_accepted)
        self.assertEqual(self.local_draft.editor_decision, "accept")
        self.assertIsNone(competing.editor_decision)
