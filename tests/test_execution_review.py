"""Regression cases found by independent execution review, using fictitious data."""

from datetime import datetime, timedelta
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from workbench.browser import BrowserManager
from workbench.execution import ExecutionWorker
from workbench.store import LOCAL_TIMEZONE, Store


class ExecutionReviewTests(unittest.TestCase):
    def setUp(self):
        directory = Path(__file__).resolve().parents[1] / "output" / "tests"
        directory.mkdir(parents=True, exist_ok=True)
        self.temp = tempfile.TemporaryDirectory(dir=directory)
        self.directory = Path(self.temp.name)
        self.store = Store(self.directory)
        account = self.store.add_account({"name": "虚构审查账号"})
        self.store.integration.bind_account(account, {"expected_revision": 1, "handle": "fixture_execution_review"})
        asset = {"id": "b" * 32, "file": "b" * 32 + ".png", "name": "fictional-review.png",
                 "mime": "image/png", "url": "/media/" + "b" * 32 + ".png"}
        self.store.register_assets([asset])
        self.work = self.store.create_work({"title": "虚构审查作品", "account_id": account, "asset_ids": [asset["id"]]})

    def tearDown(self):
        self.temp.cleanup()

    def authorize_plan(self, planned_at=None):
        plan = self.store.create_plan({"work_id": self.work["id"], "expected_revision": 1,
                                      "idempotency_key": "review-plan", "planned_at": planned_at})
        self.store.start_plan(plan["id"], {"expected_revision": 1})
        return plan

    def test_a_resume_gap_must_not_auto_submit_an_expired_platform_day(self):
        plan = self.authorize_plan()
        with self.store.write() as db:
            snapshot = json.loads(db.execute("SELECT snapshot FROM tasks WHERE id=?", (plan["id"],)).fetchone()[0])
            snapshot["publication"] = {"mode": "platform_scheduled", "date": "2020-01-01"}
            db.execute("UPDATE tasks SET snapshot=? WHERE id=?", (json.dumps(snapshot), plan["id"]))
        self.store.expire_missed_execution()
        self.assertIsNone(self.store.claim_execution(), "An expired platform day requires cancellation and a new plan")

    def test_worker_tick_expires_a_short_sleep_gap_before_claiming(self):
        plan = self.authorize_plan()
        with patch("workbench.execution.time.time", return_value=1000):
            worker = ExecutionWorker(self.store, BrowserManager(self.directory),
                                     publisher_factory=lambda plan: self.fail("An expired platform day must not reach its publisher"))
        with self.store.write() as db:
            snapshot = json.loads(db.execute("SELECT snapshot FROM tasks WHERE id=?", (plan["id"],)).fetchone()[0])
            snapshot["publication"] = {"mode": "platform_scheduled", "date": "2020-01-01"}
            db.execute("UPDATE tasks SET snapshot=? WHERE id=?", (json.dumps(snapshot), plan["id"]))
        with patch("workbench.execution.time.time", return_value=1040):
            self.assertFalse(worker.tick())
        task = next(item for item in self.store.state()["tasks"] if item["id"] == plan["id"])
        self.assertEqual(task["status"], "expired")

    def test_an_old_debug_port_cannot_select_a_different_browser_identity(self):
        manager = BrowserManager(self.directory)
        profile = manager.directory / "fixture-profile"
        profile.mkdir(parents=True)
        (profile / "DevToolsActivePort").write_text("43210\n/devtools/browser/fixture-owned-id\n", encoding="utf-8")
        response = {"Browser": "Chrome/fixture", "webSocketDebuggerUrl":
                    "ws://127.0.0.1:43210/devtools/browser/a-different-browser-id"}
        with patch("workbench.browser.HTTPConnection") as connection:
            connection.return_value.getresponse.return_value.status = 200
            connection.return_value.getresponse.return_value.read.return_value = json.dumps(response).encode("utf-8")
            self.assertIsNone(manager.endpoint("fixture-profile"), "A reused port does not prove profile ownership")

    def test_an_unrelated_json_service_on_the_debug_port_is_not_a_browser(self):
        manager = BrowserManager(self.directory)
        profile = manager.directory / "fixture-profile"
        profile.mkdir(parents=True)
        (profile / "DevToolsActivePort").write_text("43210\n/devtools/browser/fixture-owned-id\n", encoding="utf-8")
        with patch("workbench.browser.HTTPConnection") as connection:
            connection.return_value.getresponse.return_value.status = 200
            connection.return_value.getresponse.return_value.read.return_value = b"[]"
            self.assertIsNone(manager.endpoint("fixture-profile"))

    def test_receipt_keeps_the_observed_submission_date_when_persisted_after_midnight(self):
        plan = self.authorize_plan()
        attempt = self.store.claim_execution()
        self.store.advance_execution(plan["id"], attempt["attempt_id"], "submitting")
        observed = "2026-11-10T23:59:58+08:00"
        persisted = "2026-11-11T00:00:02+08:00"
        with patch("workbench.store.now", return_value=persisted):
            self.store.complete_execution(plan["id"], attempt["attempt_id"], {
                "submitted_at": observed,
                "evidence": {"kind": "success_toast", "text": "发布成功", "observed_at": observed},
            })
        receipt = self.store.state()["receipts"][0]
        self.assertEqual(receipt["submitted_at"], observed)
        self.assertEqual(receipt["submission_evidence"]["observed_at"], observed)


if __name__ == "__main__":
    unittest.main()
