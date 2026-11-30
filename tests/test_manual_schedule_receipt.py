"""Manual receipts retain the minute chosen at the actual submission boundary."""

from datetime import datetime, timedelta
import unittest
from unittest.mock import patch
from uuid import uuid4

import test_integration as integration_fixture
from workbench.errors import DomainError
from workbench.publication import LOCAL_TIMEZONE


class ManualScheduleReceiptTests(unittest.TestCase):
    def setUp(self):
        self.fixture = integration_fixture.IntegrationTests("runTest")
        self.fixture.setUp()
        self.addCleanup(self.fixture.doCleanups)
        self.addCleanup(self.fixture.tearDown)
        self.fixture.connect_and_bind()
        self.store = self.fixture.store
        self.store.configure_execution({"post_delay_min_seconds": 0, "post_delay_max_seconds": 0})
        tomorrow = datetime.now(LOCAL_TIMEZONE).date() + timedelta(days=1)
        self.claim_time = f"{tomorrow.isoformat()}T12:00:00+08:00"
        self.actual_time = f"{tomorrow.isoformat()}T17:43:00+08:00"
        self.override_time = f"{tomorrow.isoformat()}T18:21:00+08:00"
        self.plan = self.fixture.plan(publication={"mode": "platform_scheduled", "date": tomorrow.isoformat()})
        task = self.task()
        self.store.start_plan(task["id"], {"expected_revision": task["control_revision"]})

    def task(self):
        return next(item for item in self.store.state()["tasks"] if item["id"] == self.plan["id"])

    def attempt(self, *, submit=True):
        with patch("workbench.publication.resolve_platform_time", return_value=self.claim_time):
            attempt = self.store.claim_execution()
        self.assertIsNotNone(attempt)
        self.assertEqual(attempt["platform_publish_at"], self.claim_time)
        with patch("workbench.publication.resolve_platform_time", return_value=self.actual_time):
            scheduled = self.store.advance_execution(attempt["id"], attempt["attempt_id"], "scheduling")
        self.assertEqual(scheduled["platform_publish_at"], self.actual_time)
        if submit:
            self.store.advance_execution(attempt["id"], attempt["attempt_id"], "submitting")
        self.store.fail_execution(attempt["id"], attempt["attempt_id"], "生成的未确认结果", uncertain=submit)
        return attempt

    def save(self, **overrides):
        data = {"task_id": self.plan["id"], "submitted_at": datetime.now(LOCAL_TIMEZONE).isoformat(timespec="seconds"),
                "status": "submitted", "idempotency_key": uuid4().hex, **overrides}
        saved = self.store.save_receipt(data)
        return next(item for item in self.store.state()["receipts"] if item["id"] == saved["id"])

    def test_manual_receipt_uses_scheduling_minute_and_not_initial_claim_choice(self):
        self.attempt()
        self.assertEqual(self.task()["platform_publish_at"], self.actual_time)
        self.assertEqual(self.task()["status"], "unknown")
        receipt = self.save()
        self.assertEqual(receipt["source"], "manual")
        self.assertEqual(receipt["platform_publish_at"], self.actual_time)
        self.assertEqual(receipt["requested_publish_date"], self.actual_time[:10])
        self.assertTrue(self.store.integration.tick())
        sent = next(call["payload"] for call in self.fixture.bridge.calls if call["payload"] is not None)
        self.assertEqual(sent["expected_publish_at"], self.actual_time)
        self.assertEqual(sent["source"], "manual")
        self.assertEqual(sent["accepted_count"], 1)

    def test_failed_attempt_without_submit_intent_does_not_supply_a_time(self):
        self.attempt(submit=False)
        self.assertIsNone(self.task()["platform_publish_at"])
        receipt = self.save()
        self.assertNotIn("platform_publish_at", receipt)
        self.assertTrue(self.store.integration.tick())
        sent = next(call["payload"] for call in self.fixture.bridge.calls if call["payload"] is not None)
        self.assertNotIn("expected_publish_at", sent)

    def test_later_submitted_attempt_supersedes_a_failed_unsubmitted_attempt(self):
        self.attempt(submit=False)
        task = self.task()
        self.store.task_action(task["id"], "resume", {"expected_revision": task["control_revision"]})
        self.actual_time = self.override_time
        self.attempt()
        self.assertEqual(self.task()["platform_publish_at"], self.override_time)
        self.assertEqual(self.save()["platform_publish_at"], self.override_time)

    def test_explicit_minute_overrides_the_inferred_minute(self):
        self.attempt()
        receipt = self.save(platform_publish_at=self.override_time)
        self.assertEqual(receipt["platform_publish_at"], self.override_time)
        self.assertTrue(self.store.integration.tick())
        sent = next(call["payload"] for call in self.fixture.bridge.calls if call["payload"] is not None)
        self.assertEqual(sent["expected_publish_at"], self.override_time)

    def test_explicit_clear_overrides_the_inferred_minute(self):
        self.attempt()
        receipt = self.save(platform_publish_at=None)
        self.assertIsNone(receipt["platform_publish_at"])
        self.assertTrue(self.store.integration.tick())
        sent = next(call["payload"] for call in self.fixture.bridge.calls if call["payload"] is not None)
        self.assertNotIn("expected_publish_at", sent)

    def test_an_explicit_time_on_another_requested_day_is_rejected_atomically(self):
        self.attempt()
        with self.assertRaises(DomainError) as raised:
            self.save(platform_publish_at="2099-01-01T12:00:00+08:00")
        self.assertEqual(raised.exception.field, "platform_publish_at")
        self.assertFalse(self.store.state()["receipts"])
        self.assertEqual(self.task()["status"], "unknown")


if __name__ == "__main__":
    unittest.main()
