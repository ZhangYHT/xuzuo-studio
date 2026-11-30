"""Protect editing and recovery rules through Store's semantic operations."""

from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from datetime import datetime, timedelta
import json
from pathlib import Path
import sqlite3
import tempfile
import threading
import unittest

from workbench.store import DomainError, LOCAL_TIMEZONE, Store


class ManagementStoreTests(unittest.TestCase):
    def setUp(self):
        root = Path(__file__).resolve().parents[1] / "output" / "tests"
        root.mkdir(parents=True, exist_ok=True)
        self.temp = tempfile.TemporaryDirectory(dir=root)
        self.directory = Path(self.temp.name)
        self.store = Store(self.directory)
        self.account = self.store.add_account({"name": "原账号名"})
        self.asset = {"id": "a" * 32, "file": "a" * 32 + ".png", "name": "测试图.png", "url": "/media/" + "a" * 32 + ".png", "mime": "image/png", "size": 1}
        self.store.register_assets([self.asset])

    def tearDown(self):
        self.temp.cleanup()

    def work(self, title="已确认作品"):
        return self.store.create_work({"title": title, "account_id": self.account, "asset_ids": [self.asset["id"]], "tags": ["旧标签"]})

    def queue(self, work, key="plan"):
        return self.store.create_plan({"work_id": work["id"], "expected_revision": work["revision"], "idempotency_key": key})

    def test_one_active_plan_is_enforced_across_store_instances(self):
        work = self.work()
        other = Store(self.directory)
        barrier = threading.Barrier(2)

        def queue(store, key):
            barrier.wait()
            try:
                return store.create_plan({"work_id": work["id"], "expected_revision": 1, "idempotency_key": key})
            except DomainError as exc:
                return exc.code

        with ThreadPoolExecutor(max_workers=2) as pool:
            futures = [pool.submit(queue, self.store, "a"), pool.submit(queue, other, "b")]
            results = [future.result() for future in futures]
        self.assertEqual(sum(isinstance(result, dict) for result in results), 1)
        self.assertIn("work_locked", results)
        self.assertEqual(len(self.store.state()["tasks"]), 1)

    def test_idempotency_survives_restart_and_rejects_changed_payload(self):
        work = self.work()
        payload = {"expected_revision": 1, "idempotency_key": "save-queue", "changes": {"title": "原子确认内容"}}
        first = self.store.save_and_queue(work["id"], payload)
        self.assertEqual(Store(self.directory).save_and_queue(work["id"], payload), first)
        with self.assertRaisesRegex(DomainError, "不同内容"):
            self.store.save_and_queue(work["id"], {**payload, "changes": {"title": "其他内容"}})
        self.assertEqual(self.store.state()["drafts"][0]["revision"], 2)

    def test_uncertain_cancellation_keeps_lock_and_cannot_be_trashed(self):
        work = self.work()
        plan = self.queue(work)
        # Fault injection models a persisted adapter submit with a lost response.
        with self.store.write() as db:
            db.execute("UPDATE tasks SET status='unknown' WHERE id=?", (plan["id"],))
        result = self.store.cancel_task(plan["id"], {"expected_revision": 1})
        self.assertEqual(result["status"], "reconciling")
        with self.assertRaisesRegex(DomainError, "锁定"):
            self.store.update_draft(work["id"], {"expected_revision": 1, "title": "不能改"})
        with self.assertRaises(DomainError):
            self.store.recycle("publication-plans", plan["id"], {"expected_revision": 2})
        self.assertTrue(Store(self.directory).state()["drafts"][0]["locked"])

    def test_expired_platform_plan_requires_cancel_and_rebuild_and_retains_history(self):
        arranged = datetime.now(LOCAL_TIMEZONE)
        work = self.store.create_work({"title": "预约稿件", "account_id": self.account, "asset_ids": [self.asset["id"]],
                                       "publication": {"mode": "platform_scheduled",
                                                       "date": (arranged + timedelta(days=1)).date().isoformat()}})
        plan = self.queue(work)
        with self.store.connect() as db:
            snapshot = json.loads(db.execute("SELECT snapshot FROM tasks WHERE id=?", (plan["id"],)).fetchone()[0])
        self.store.clock = lambda: arranged + timedelta(days=2)
        task = self.store.state()["tasks"][0]
        self.assertEqual(task["status"], "expired")
        with self.assertRaises(DomainError):
            self.store.task_action(plan["id"], "resume", {"expected_revision": task["control_revision"]})
        future = (self.store.clock() + timedelta(days=1)).isoformat(timespec="seconds")
        with self.assertRaises(DomainError) as removed:
            self.store.task_action(plan["id"], "reschedule", {"expected_revision": task["control_revision"], "planned_at": future})
        self.assertEqual(removed.exception.status, 410)
        self.assertTrue(self.store.state()["drafts"][0]["locked"])
        self.store.cancel_task(plan["id"], {"expected_revision": task["control_revision"]})
        updated = self.store.update_draft(work["id"], {"expected_revision": 1,
            "publication": {"mode": "platform_scheduled", "date": datetime.fromisoformat(future).date().isoformat()}})
        replacement = self.store.create_plan({"work_id": work["id"], "expected_revision": updated["revision"], "idempotency_key": "replacement-platform-day"})
        tasks = {item["id"]: item for item in self.store.state()["tasks"]}
        self.assertNotEqual(replacement["id"], plan["id"])
        self.assertEqual(tasks[plan["id"]]["status"], "cancelled")
        self.assertEqual(tasks[plan["id"]]["snapshot"], snapshot)
        self.assertIsNone(tasks[replacement["id"]]["planned_at"])

    def test_manual_not_submitted_resolution_requires_explicit_confirmation_and_audit(self):
        for uncertain in ("unknown", "reconciling"):
            work = self.work(uncertain)
            plan = self.queue(work, "resolve-" + uncertain)
            with self.store.write() as db:
                db.execute("UPDATE tasks SET status=? WHERE id=?", (uncertain, plan["id"]))
            current = next(item for item in self.store.state()["tasks"] if item["id"] == plan["id"])
            self.assertIn("resolve-not-submitted", current["allowed_actions"])
            for changes in ({"note": "只写备注不等于确认"}, {"confirmed": True, "note": "   "}, {"confirmed": 1, "note": "数值不能替代明确确认"}):
                with self.assertRaises(DomainError):
                    self.store.task_action(plan["id"], "resolve-not-submitted", {"expected_revision": 1, **changes})
            self.assertTrue(next(item for item in self.store.state()["drafts"] if item["id"] == work["id"])["locked"])
            result = self.store.task_action(plan["id"], "resolve-not-submitted", {"expected_revision": 1, "confirmed": True, "note": "已手工检查对应账号作品列表，没有对应投稿"})
            self.assertEqual(result["status"], "cancelled")
            self.assertFalse(next(item for item in self.store.state()["drafts"] if item["id"] == work["id"])["locked"])
            with self.store.connect() as db:
                history = json.loads(db.execute("SELECT content FROM changes WHERE entity='plan' AND entity_id=? ORDER BY id DESC LIMIT 1", (plan["id"],)).fetchone()[0])
            self.assertEqual(history["resolution"]["source"], "manual")
            self.assertEqual(history["resolution"]["outcome"], "not_submitted")

    def test_not_submitted_resolution_cannot_interrupt_a_submission_in_flight(self):
        work = self.work()
        plan = self.queue(work)
        with self.store.write() as db:
            db.execute("UPDATE tasks SET status='submitting' WHERE id=?", (plan["id"],))
        with self.assertRaises(DomainError):
            self.store.task_action(plan["id"], "resolve-not-submitted", {"expected_revision": 1, "confirmed": True, "note": "仍在提交不能认定未投稿"})
        self.assertTrue(self.store.state()["drafts"][0]["locked"])

    def test_partial_batch_persists_each_result_and_does_not_reapply_success(self):
        first, second = self.work("一"), self.work("二")
        preview = self.store.batch_preview({"items": [{"id": first["id"], "expected_revision": 1, "changes": {"title": "一的新标题"}}, {"id": second["id"], "expected_revision": 1}], "operations": {"tags": {"mode": "append", "value": ["新标签"]}}})
        self.queue(second)
        payload = {"preview_id": preview["preview_id"], "idempotency_key": "partial-batch"}
        result = self.store.batch_apply(payload)
        self.assertEqual((result["succeeded"], result["failed"]), (1, 1))
        self.assertEqual(Store(self.directory).batch_apply(payload), result)
        works = {work["id"]: work for work in self.store.state()["drafts"]}
        self.assertEqual(works[first["id"]]["revision"], 2)
        self.assertEqual(works[first["id"]]["tags"], ["旧标签", "新标签"])
        self.assertEqual(works[second["id"]]["revision"], 1)
        with self.assertRaises(DomainError):
            self.store.batch_apply({"preview_id": "nonexistent", "idempotency_key": "partial-batch"})

    def test_media_and_receipt_revisions_do_not_overwrite_each_other(self):
        work = self.work()
        plan = self.queue(work)
        receipt = self.store.save_receipt({"task_id": plan["id"], "url": "https://www.douyin.com/video/123", "status": "submitted", "published_at": "2026-11-06T10:00:00+08:00", "note": "原备注"})
        self.store.receipt_attachments(receipt["id"], {"expected_attachments_revision": 1}, [self.asset])
        self.store.update_receipt(receipt["id"], {"expected_revision": 1, "note": "新备注"})
        current = self.store.state()["receipts"][0]
        self.assertEqual(current["note"], "新备注")
        self.assertEqual(len(current["screenshots"]), 1)
        self.assertEqual((current["revision"], current["attachments_revision"]), (2, 2))
        with self.assertRaises(DomainError):
            self.store.receipt_attachments(receipt["id"], {"asset_ids": []})
        with self.assertRaises(DomainError):
            self.store.receipt_attachments(receipt["id"], {"expected_attachments_revision": 1, "asset_ids": []})
        self.store.receipt_attachments(receipt["id"], {"expected_attachments_revision": 2, "asset_ids": []})
        current = self.store.state()["receipts"][0]
        self.assertEqual(current["note"], "新备注")
        self.assertEqual(current["screenshots"], [])
        self.assertFalse(self.store.state()["drafts"][0]["locked"])

    def test_recycle_restore_keeps_cancelled_state_and_historical_account_name(self):
        work = self.work()
        plan = self.queue(work)
        self.store.update_account(self.account, {"expected_revision": 1, "note": "新的本机备注"})
        self.assertEqual(self.store.state()["tasks"][0]["account_name"], "原账号名")
        cancelled = self.store.cancel_task(plan["id"])
        trashed = self.store.recycle("publication-plans", plan["id"], {"expected_revision": cancelled["control_revision"]})
        self.store.recycle("publication-plans", plan["id"], {"expected_revision": trashed["control_revision"]}, True)
        self.assertEqual(self.store.state()["tasks"][0]["status"], "cancelled")
        recycled_work = self.store.recycle("works", work["id"], {"expected_revision": 1})
        self.assertEqual(self.store.state()["drafts"], [])
        self.store.recycle("works", work["id"], {"expected_revision": recycled_work["revision"]}, True)
        self.assertEqual(len(self.store.state()["drafts"][0]["assets"]), 1)

    def test_import_commit_is_persisted_before_preview_is_needed_again(self):
        calls = []

        def produce():
            calls.append(True)
            return [{"title": "导入作品", "kind": "image", "assets": [self.asset]}]

        result = self.store.commit_import("preview", None, produce)
        repeated = Store(self.directory).commit_import("preview", None, lambda: self.fail("已提交预览不能再次读取"))
        self.assertEqual(result, repeated)
        self.assertEqual(len(calls), 1)
        with self.assertRaises(DomainError):
            self.store.commit_import("preview", [], produce)

    def test_demo_assets_cannot_be_laundered_through_a_new_work(self):
        demo = {**self.asset, "id": "sample", "file": "sample.svg", "url": "/assets/sample.svg", "demo": True}
        self.store.register_assets([demo])
        work = self.store.create_work({"title": "新作品", "account_id": self.account, "asset_ids": ["sample"]})
        with self.assertRaisesRegex(DomainError, "示例"):
            self.queue(work)


class MigrationTests(unittest.TestCase):
    def test_legacy_tasks_are_preserved_and_ambiguous_migration_rolls_back(self):
        root = Path(__file__).resolve().parents[1] / "output" / "tests"
        root.mkdir(parents=True, exist_ok=True)
        with tempfile.TemporaryDirectory(dir=root) as temporary:
            directory = Path(temporary)
            path = directory / "workbench.sqlite3"
            with closing(sqlite3.connect(path)) as db, db:
                db.execute("CREATE TABLE tasks (id TEXT PRIMARY KEY,draft_id TEXT NOT NULL,revision INTEGER NOT NULL,account_id TEXT NOT NULL,snapshot TEXT NOT NULL,status TEXT NOT NULL,planned_at TEXT,created_at TEXT NOT NULL,UNIQUE(draft_id,revision,account_id))")
                for revision in (1, 2):
                    db.execute("INSERT INTO tasks VALUES (?,?,?,?,?,'ready',NULL,?)", (str(revision), "work", revision, "account", json.dumps({"assets": []}), "2026-11-06T10:00:00+08:00"))
            with self.assertRaisesRegex(DomainError, "多份活动计划"):
                Store(directory)
            with closing(sqlite3.connect(path)) as db, db:
                self.assertEqual(db.execute("SELECT COUNT(*) FROM tasks").fetchone()[0], 2)
                self.assertEqual(db.execute("SELECT COUNT(*) FROM sqlite_master WHERE name='tasks_legacy'").fetchone()[0], 0)
                db.execute("UPDATE tasks SET status='cancelled' WHERE id='1'")
            first = Store(directory).state()
            second = Store(directory).state()
            self.assertEqual(len(first["tasks"]), 2)
            self.assertEqual(first["tasks"], second["tasks"])


if __name__ == "__main__":
    unittest.main()
