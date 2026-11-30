"""Check screenshot/publication boundaries using isolated fake browser adapters."""

import base64
from datetime import timedelta
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from server import WorkbenchServer


POST_ID = "7700000000000000001"
OTHER_ID = "7700000000000000002"
PNG = base64.b64decode("iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mNk+A8AAQUBAScY42YAAAAASUVORK5CYII=")


class MemoryCredentials:
    def get(self, target):
        raise AssertionError("capture boundary tests have no credentials")

    def put(self, target, value):
        raise AssertionError("capture boundary tests have no credentials")


class EvidenceBoundaryTests(unittest.TestCase):
    def setUp(self):
        root = Path(__file__).resolve().parents[1] / "output" / "tests"
        root.mkdir(parents=True, exist_ok=True)
        temporary = tempfile.TemporaryDirectory(prefix="evidence-review-", dir=root)
        self.addCleanup(temporary.cleanup)
        self.directory = Path(temporary.name)
        vault = patch("workbench.credentials.WindowsCredentials._api", side_effect=AssertionError("no Windows Vault in capture boundary tests"))
        vault.start()
        self.addCleanup(vault.stop)
        self.published = 0
        owner = self

        class Publisher:
            def publish(self, snapshot, **callbacks):
                owner.published += 1
                callbacks["on_stage"]("submitting")
                return {"platform_post_id": POST_ID, "evidence": {"kind": "success_toast", "text": "投稿成功"}}

        self.server = WorkbenchServer(("127.0.0.1", 0), self.directory, credentials=MemoryCredentials(),
                                      publisher_factory=lambda plan: Publisher(), capture_factory=lambda job: None,
                                      start_workers=False)
        self.addCleanup(self.server.server_close)
        self.store = self.server.store
        self.store.configure_execution({"post_delay_min_seconds": 0, "post_delay_max_seconds": 0})
        self.account = self.store.add_account({"name": "自造截图边界账号"})
        self.store.integration.bind_account(self.account, {"expected_revision": 1, "handle": "fixture-review-handle"})
        self.asset = {"id": "f" * 32, "file": "f" * 32 + ".mp4", "mime": "video/mp4", "name": "fixture-video.mp4"}
        (self.directory / "media" / self.asset["file"]).write_bytes(b"fixture-container-not-for-upload")
        self.store.register_assets([self.asset])
        self.create_work_and_start("首条虚构作品")
        self.assertTrue(self.server.worker.tick())
        self.receipt_id = self.store.state()["receipts"][0]["id"]

    def create_work_and_start(self, title):
        work = self.store.create_work({"title": title, "kind": "video", "account_id": self.account, "asset_ids": [self.asset["id"]]})
        self.store.create_batch({"items": [{"id": work["id"], "expected_revision": work["revision"]}], "idempotency_key": "fixture-" + work["id"]})
        return work

    def current_receipt(self):
        return next(item for item in self.server.state()["receipts"] if item["id"] == self.receipt_id)

    def files(self):
        return sorted(path.name for path in (self.directory / "media").iterdir())

    def test_adapter_result_for_other_publication_cannot_become_receipt_evidence(self):
        class WrongPublication:
            def capture(self, job, path):
                path.write_bytes(PNG)
                return {"path": str(path), "platform_post_id": OTHER_ID, "observed_at": "2026-11-11T12:30:00+08:00"}

        before = self.files()
        self.server.evidence_worker.factory = lambda job: WrongPublication()
        self.assertTrue(self.server.evidence_worker.tick())
        receipt = self.current_receipt()
        self.assertEqual(receipt["screenshots"], [])
        self.assertTrue(receipt["receipt_complete"])
        self.assertEqual(self.store.state()["captures"][0]["state"], "needs_attention")
        self.assertEqual(self.files(), before)
        self.assertEqual(self.published, 1)

    def test_running_capture_blocks_publication_and_running_publication_blocks_capture(self):
        capture = self.store.captures.claim()
        self.assertIsNotNone(capture)
        self.create_work_and_start("另一条虚构作品")
        self.assertIsNone(self.store.claim_execution())
        self.store.captures.fail(capture, "fixture stop", terminal=True)
        plan = self.store.claim_execution()
        self.assertIsNotNone(plan)
        self.store.captures.schedule(self.receipt_id)
        self.assertIsNone(self.store.captures.claim())
        self.assertTrue(self.current_receipt()["receipt_complete"])
        self.assertEqual(self.published, 1)

    def test_authorized_immediate_work_has_priority_over_queued_screenshot(self):
        work = self.create_work_and_start("立即投稿排在截图前")
        with self.store.connect() as db:
            plan = db.execute("SELECT * FROM tasks WHERE draft_id=?", (work["id"],)).fetchone()
        self.assertTrue(plan["execution_authorized"])
        self.assertIsNone(plan["local_due_at"])
        self.assertEqual(self.store.state()["captures"][0]["state"], "queued")
        self.assertIsNone(self.store.captures.claim())
        self.assertEqual(self.store.claim_execution()["id"], plan["id"])

    def test_due_publication_keeps_priority_through_cooldown_until_executor_paused(self):
        self.create_work_and_start("间隔结束后继续投稿")
        cooldown_end = (self.store.clock() + timedelta(minutes=1)).isoformat()
        with self.store.write() as db:
            db.execute("UPDATE execution_settings SET content=json_set(content,'$.next_start_at',?) WHERE id=1",
                       (cooldown_end,))
        self.assertIsNone(self.store.claim_execution())
        self.assertIsNone(self.store.captures.claim())
        self.store.configure_execution({"enabled": False})
        self.assertEqual(self.store.captures.claim()["receipt_id"], self.receipt_id)

    def test_unavailable_publisher_runtime_allows_screenshot(self):
        self.create_work_and_start("缺少组件的投稿")
        with patch.object(self.store, "browser_runtime_available", return_value=False):
            self.assertIsNone(self.store.claim_execution())
            self.assertEqual(self.store.captures.claim()["receipt_id"], self.receipt_id)

    def test_another_devices_plan_allows_screenshot_and_still_pauses_when_claimed(self):
        work = self.create_work_and_start("由另一台电脑执行")
        with self.store.write() as db:
            db.execute("UPDATE accounts SET execution_device=? WHERE id=?", ("fixture-other-machine", self.account))
        capture = self.store.captures.claim()
        self.assertEqual(capture["receipt_id"], self.receipt_id)
        self.store.captures.fail(capture, "fixture stop", terminal=True)
        self.assertIsNone(self.store.claim_execution())
        with self.store.connect() as db:
            plan = db.execute("SELECT status,execution_authorized,last_error_code FROM tasks WHERE draft_id=?", (work["id"],)).fetchone()
        self.assertEqual(tuple(plan), ("paused", 0, "device_mismatch"))

    def test_future_or_unclaimable_plans_do_not_reserve_the_slot(self):
        future = self.create_work_and_start("未来由本机投稿")
        incomplete = self.create_work_and_start("批次尚未登记完整")
        uncertain = self.create_work_and_start("提交证据待核对")
        current = self.store.clock()
        with self.store.write() as db:
            db.execute("UPDATE tasks SET local_due_at=?,execution_device=? WHERE draft_id=?",
                       ((current + timedelta(hours=1)).isoformat(timespec="seconds"), self.store.device, future["id"]))
            db.execute("""INSERT INTO publication_batch_intents(id,expected,start,atomic_start,registration_complete)
                SELECT batch_id,2,1,1,0 FROM tasks WHERE draft_id=?""", (incomplete["id"],))
            stamp = current.isoformat(timespec="seconds")
            db.execute("""INSERT INTO execution_attempts(id,task_id,account_id,status,phase,owner_pid,heartbeat_at,started_at,submit_intent_at)
                SELECT ?,id,account_id,'uncertain','submitting',0,?,?,? FROM tasks WHERE draft_id=?""",
                       ("0" * 32, stamp, stamp, stamp, uncertain["id"]))
        self.assertIsNone(self.store.claim_execution())
        self.assertEqual(self.store.captures.claim()["receipt_id"], self.receipt_id)

    def test_stale_capture_result_removes_created_media_and_preserves_replacement_lease(self):
        owner = self
        replacement = {}

        class RecoveredDuringCapture:
            def capture(self, job, path):
                queue = owner.store.captures
                with patch.object(queue, "process_alive", return_value=False):
                    owner.assertEqual(queue.recover(), [job["receipt_id"]])
                queue.schedule(job["receipt_id"])
                replacement.update(queue.claim())
                path.write_bytes(PNG)
                return {"path": str(path), "platform_post_id": POST_ID, "observed_at": "2026-11-11T12:30:00+08:00"}

        before = self.files()
        self.server.evidence_worker.factory = lambda job: RecoveredDuringCapture()
        self.assertTrue(self.server.evidence_worker.tick())
        job = self.store.state()["captures"][0]
        self.assertEqual(job["state"], "running")
        self.assertEqual(job["lease_id"], replacement["lease_id"])
        self.assertEqual(self.current_receipt()["screenshots"], [])
        self.assertEqual(self.files(), before)
        self.assertFalse(list((self.directory / "capture-staging").iterdir()))
        self.assertEqual(self.published, 1)


if __name__ == "__main__":
    unittest.main()
