"""Keep a user-chosen platform minute fixed, and keep submit resilient to upload time."""

import base64
from datetime import datetime, timedelta
from pathlib import Path
import tempfile
import unittest
from unittest.mock import Mock, patch

from workbench.douyin import DouyinPublisher
from workbench.publisher_types import PublicationPaused
from workbench.publication import LOCAL_TIMEZONE, publication_intent, resolve_platform_time
from workbench.store import Store


PNG = base64.b64decode('iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mP8/x8AAwMCAO+jF1kAAAAASUVORK5CYII=')
ASSET = {"id": "c" * 32, "file": "c" * 32 + ".png", "name": "f.png", "mime": "image/png", "url": "/media/" + "c" * 32 + ".png"}


class FixedMinuteRuleTests(unittest.TestCase):
    def test_intent_keeps_a_valid_fixed_minute_and_ignores_it_for_immediate(self):
        intent = publication_intent({"mode": "platform_scheduled", "date": "2031-03-04", "time": "20:00"},
                                    current=datetime(2031, 3, 1, 9, 0, tzinfo=LOCAL_TIMEZONE))
        self.assertEqual(intent, {"mode": "platform_scheduled", "date": "2031-03-04", "time": "20:00"})
        self.assertEqual(publication_intent({"mode": "immediate", "time": "20:00"}),
                         {"mode": "immediate"})
        day_only = publication_intent({"mode": "platform_scheduled", "date": "2031-03-04"},
                                      current=datetime(2031, 3, 1, 9, 0, tzinfo=LOCAL_TIMEZONE))
        self.assertNotIn("time", day_only)

    def test_invalid_or_out_of_window_minutes_are_rejected(self):
        current = datetime(2031, 3, 4, 10, 0, 30, tzinfo=LOCAL_TIMEZONE)
        for value in ("24:00", "7:00", "20:0", "20:60", "", 1200, True):
            with self.subTest(value=value):
                with self.assertRaises(ValueError):
                    publication_intent({"mode": "platform_scheduled", "date": "2031-03-04", "time": value},
                                       current=current)
        with self.assertRaisesRegex(ValueError, "2 小时至 14 天"):
            publication_intent({"mode": "platform_scheduled", "date": "2031-03-04", "time": "11:00"},
                               current=current)
        with self.assertRaisesRegex(ValueError, "2 小时至 14 天"):
            publication_intent({"mode": "platform_scheduled", "date": "2031-03-20", "time": "12:00"},
                               current=current)

    def test_resolution_returns_the_chosen_minute_exactly(self):
        current = datetime(2031, 3, 4, 10, 0, 30, tzinfo=LOCAL_TIMEZONE)
        chosen = resolve_platform_time({"date": "2031-03-04", "time": "12:30"}, current=current)
        self.assertEqual(chosen, "2031-03-04T12:30:00+08:00")
        self.assertEqual(resolve_platform_time({"date": "2031-03-04", "time": "20:00"}, current=current),
                         "2031-03-04T20:00:00+08:00")


class FixedMinuteStoreTests(unittest.TestCase):
    def setUp(self):
        root = Path(__file__).resolve().parents[1] / "output" / "tests"
        root.mkdir(parents=True, exist_ok=True)
        self.temporary = tempfile.TemporaryDirectory(dir=root)
        self.directory = Path(self.temporary.name)
        (self.directory / "media").mkdir()
        (self.directory / "media" / ASSET["file"]).write_bytes(PNG)
        self.now = datetime(2031, 3, 4, 10, 0, 30, tzinfo=LOCAL_TIMEZONE)
        self.store = Store(self.directory, clock=lambda: self.now, browser_available=True)
        self.store.configure_execution({"enabled": True, "post_delay_min_seconds": 0, "post_delay_max_seconds": 0})
        self.store.register_assets([ASSET])
        self.account = self.store.add_account({"name": "固定时刻账号"})
        self.store.integration.bind_account(self.account, {"expected_revision": 1, "handle": "fixed-minute"})

    def tearDown(self):
        self.temporary.cleanup()

    def plan(self, publication):
        work = self.store.create_work({"title": "固定时刻", "kind": "image", "account_id": self.account,
                                       "asset_ids": [ASSET["id"]], "publication": publication})
        plan = self.store.create_plan({"work_id": work["id"], "expected_revision": 1,
                                       "idempotency_key": "fixed"})
        self.store.start_plan(plan["id"], {"expected_revision": 1})
        return plan["id"]

    def test_upload_delay_does_not_expire_a_plan_that_crossed_the_selection_floor(self):
        plan = self.plan({"mode": "platform_scheduled", "date": "2031-03-04", "time": "12:01"})
        attempt = self.store.claim_execution()
        self.assertEqual(attempt["platform_publish_at"], "2031-03-04T12:01:00+08:00")
        self.store.advance_execution(plan, attempt["attempt_id"], "scheduling")
        self.now = self.now + timedelta(minutes=2)      # the editor upload took two minutes
        self.store.advance_execution(plan, attempt["attempt_id"], "submitting")
        with self.store.connect() as db:
            row = db.execute("SELECT status FROM tasks WHERE id=?", (plan,)).fetchone()
            chosen = db.execute("SELECT platform_publish_at FROM execution_attempts WHERE task_id=?", (plan,)).fetchone()[0]
        self.assertEqual(row["status"], "submitting")
        self.assertEqual(chosen, "2031-03-04T12:01:00+08:00")

    def test_adapter_fills_claimed_fixed_minute_after_upload_and_checks_platform_readback(self):
        intent = {"mode": "platform_scheduled", "date": "2031-03-04", "time": "12:01"}
        plan = self.plan(intent)
        attempt = self.store.claim_execution()
        minute = datetime.fromisoformat(attempt["platform_publish_at"])
        self.now += timedelta(minutes=2)
        publisher = DouyinPublisher(self.directory)
        page, toggle, control = Mock(), Mock(), Mock()
        notice = Mock()
        notice.count.return_value = 0
        notice.first.text_content.return_value = "发布成功"
        page.get_by_text.return_value.filter.return_value = notice
        toggle.get_attribute.return_value = "radio"
        toggle.is_checked.return_value = True
        control.get_attribute.return_value = "datetime-local"
        control.input_value.return_value = "2031-03-04T12:01"
        control.evaluate.return_value = False
        publisher._one = Mock(return_value=toggle)
        publisher._schedule_control = Mock(return_value=control)
        publisher._pause = Mock()
        stage = lambda phase: self.store.advance_execution(plan, attempt["attempt_id"], phase)
        clock = Mock(wraps=datetime)
        clock.now.return_value = self.now
        with patch("workbench.douyin.datetime", clock):
            self.assertEqual(publisher._prepare_schedule(page, intent, minute, stage), minute)
            control.fill.assert_called_once_with("2031-03-04T12:01")
            page.evaluate.return_value = False
            control.input_value.return_value = "2031-03-04T12:02"
            with self.assertRaises(PublicationPaused) as rejected:
                publisher._submit(page, stage, minute, {}, fixed_minute=True)
            self.assertEqual(rejected.exception.code, "schedule_unconfirmed")
            with self.store.connect() as db:
                self.assertIsNone(db.execute("SELECT submit_intent_at FROM execution_attempts").fetchone()[0])
            control.input_value.return_value = "2031-03-04T12:01"
            def click(*, trial=False):
                if not trial:
                    notice.count.return_value = 1
            toggle.click.side_effect = click
            result = publisher._submit(page, stage, minute, {}, fixed_minute=True)
            self.assertEqual(result["platform_publish_at"], minute.isoformat())

    def test_a_minute_that_is_already_past_still_expires_the_plan(self):
        plan = self.plan({"mode": "platform_scheduled", "date": "2031-03-04", "time": "12:01"})
        self.now = datetime(2031, 3, 4, 12, 2, 0, tzinfo=LOCAL_TIMEZONE)
        self.assertIsNone(self.store.claim_execution())
        with self.store.connect() as db:
            row = db.execute("SELECT status,last_error_code FROM tasks WHERE id=?", (plan,)).fetchone()
        self.assertEqual((row["status"], row["last_error_code"]), ("expired", "schedule_expired"))

    def test_future_day_keeps_the_exact_chosen_minute_through_the_receipt(self):
        plan = self.plan({"mode": "platform_scheduled", "date": "2031-03-06", "time": "20:00"})
        attempt = self.store.claim_execution()
        self.assertEqual(attempt["platform_publish_at"], "2031-03-06T20:00:00+08:00")
        self.store.advance_execution(plan, attempt["attempt_id"], "scheduling")
        self.now = self.now + timedelta(minutes=5)
        self.store.advance_execution(plan, attempt["attempt_id"], "submitting")
        self.store.complete_execution(plan, attempt["attempt_id"],
                                      {"evidence": {"kind": "success_toast", "text": "发布成功"}})
        self.assertEqual(self.store.state()["receipts"][0]["platform_publish_at"],
                         "2031-03-06T20:00:00+08:00")
        self.assertEqual(self.store.state()["receipts"][0]["requested_publish_date"], "2031-03-06")

    def test_day_only_intent_keeps_the_automatic_minute_behaviour(self):
        plan = self.plan({"mode": "platform_scheduled", "date": "2031-03-04"})
        attempt = self.store.claim_execution()
        self.assertEqual(attempt["platform_publish_at"], "2031-03-04T12:01:00+08:00")
        self.now = self.now + timedelta(minutes=2)
        applied = self.store.advance_execution(plan, attempt["attempt_id"], "scheduling")
        self.assertEqual(applied["platform_publish_at"], "2031-03-04T12:03:00+08:00")
        self.store.advance_execution(plan, attempt["attempt_id"], "submitting")


if __name__ == "__main__":
    unittest.main()
