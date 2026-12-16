"""Exercise publication selection and serial ownership using isolated SQLite data."""

import base64
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta
import json
import os
from pathlib import Path
import tempfile
import unittest
from uuid import uuid4

from workbench.browser import BrowserManager
from workbench.errors import DomainError
from workbench.execution import ExecutionWorker
from workbench.publication import LOCAL_TIMEZONE
from workbench.publisher_types import PublicationPaused
from workbench.store import Store


PNG = base64.b64decode(
    "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mNk+A8AAQUBAScY42YAAAAASUVORK5CYII="
)
POST_ID = "7700000000000000011"


class NoCredentials:
    def get(self, target):
        raise AssertionError("Isolated publication tests have no credentials")

    def put(self, target, value):
        raise AssertionError("Isolated publication tests have no credentials")


class ExplorerAdversaryTests(unittest.TestCase):
    def setUp(self):
        root = Path(__file__).resolve().parents[1]
        temporary_root = root / "output/tests"
        temporary_root.mkdir(parents=True, exist_ok=True)
        temporary = tempfile.TemporaryDirectory(prefix="explorer-adversary-", dir=temporary_root)
        self.addCleanup(temporary.cleanup)
        self.directory = Path(temporary.name)
        self.store = Store(self.directory, credentials=NoCredentials())
        self.store.configure_execution({"post_delay_min_seconds": 0, "post_delay_max_seconds": 0})
        media = self.directory / "media"
        media.mkdir()
        self.assets = {}
        for kind, extension, mime, body in (
            ("image", ".png", "image/png", PNG),
            ("video", ".mp4", "video/mp4", (root / "tests/fixtures/native-preview.mp4").read_bytes()),
        ):
            identifier = uuid4().hex
            asset = {"id": identifier, "file": identifier + extension, "name": "生成素材" + extension,
                     "mime": mime, "url": "/media/" + identifier + extension}
            (media / asset["file"]).write_bytes(body)
            self.store.register_assets([asset])
            self.assets[kind] = identifier
        self.accounts = [self.account("甲"), self.account("乙"), self.account("丙")]

    def account(self, name, *, bound=True):
        identifier = self.store.add_account({"name": "生成账号" + name})
        if bound:
            self.store.integration.bind_account(identifier, {
                "expected_revision": 1, "handle": "fixture_explorer_" + identifier,
            })
        return identifier

    def work(self, title="生成图文", *, kind="image", path=None, account_id=None):
        return self.store.create_work({
            "title": title, "body": "源正文", "tags": ["源话题"], "kind": kind,
            "category_path": path or [], "account_id": account_id,
            "asset_ids": [self.assets[kind]], "music_category": "卡点",
        })

    def target(self, work, account_id, **values):
        return {"work_id": work["id"], "expected_revision": work["revision"],
                "account_id": account_id, **values}

    def batch(self, targets, *, start=True, key=None):
        return self.store.create_batch({"targets": targets, "start": start,
                                        "idempotency_key": key or uuid4().hex})

    def draft(self, identifier):
        return next(item for item in self.store.state()["drafts"] if item["id"] == identifier)

    def finish(self, attempt, *, post_id=""):
        self.store.advance_execution(attempt["id"], attempt["attempt_id"], "submitting")
        return self.store.complete_execution(attempt["id"], attempt["attempt_id"], {
            "evidence": {"kind": "success_toast", "text": "发布成功"},
            "platform_post_id": post_id,
        })

    def video_receipt(self, account_id):
        work = self.work("生成视频", kind="video", account_id=account_id)
        result = self.batch([self.target(work, account_id)])
        self.assertEqual(result["succeeded"], 1)
        attempt = self.store.claim_execution()
        self.assertIsNotNone(attempt)
        receipt = self.finish(attempt, post_id=POST_ID)
        return receipt["id"]

    def test_folder_recycle_reports_reserved_work_and_preserves_the_whole_tree_and_receipt(self):
        other = self.work("可回收稿", path=["一批"])
        locked = self.work("正在处理的稿件", path=["一批","待发"])
        batch = self.batch([self.target(locked, self.accounts[0])], start=False)
        self.assertEqual(batch["succeeded"], 1)
        before = self.store.state()
        root = next(f for f in before["library"]["folders"] if f["name"] == "一批")
        request = {"operation": "remove_folder", "id": root["id"], "idempotency_key": uuid4().hex,
                   "expected_revision": before["library"]["revision"]}
        with self.assertRaisesRegex(DomainError, "正在处理的稿件") as caught:
            self.store.library.command(request)
        self.assertEqual(caught.exception.code, "work_locked")
        self.assertEqual(caught.exception.details["category_path"], ["一批","待发"])
        self.assertEqual(self.store.state()["library"], before["library"])
        self.assertEqual(self.store.state()["trash"]["folders"], [])
        self.assertEqual(self.draft(other["id"])["revision"], 1)
        task, = before["tasks"]
        self.store.start_plan(task["id"], {"expected_revision": task["control_revision"]})
        self.finish(self.store.claim_execution())
        recorded = self.store.state()
        self.store.library.command(request)
        after = self.store.state()
        self.assertEqual(after["receipts"], recorded["receipts"])
        self.assertEqual(after["tasks"], recorded["tasks"])
        self.assertEqual(after["drafts"], [])
        self.assertEqual(after["trash"]["folders"][0]["work_count"], 2)

    def test_mapping_only_queues_explicit_work_account_pairs(self):
        first, second = self.work("源甲"), self.work("源乙")
        targets = [self.target(first, self.accounts[0]), self.target(first, self.accounts[2]),
                   self.target(second, self.accounts[1])]
        result = self.batch(targets)
        self.assertEqual((result["succeeded"], result["failed"]), (3, 0))
        actual = {(task["draft_id"], task["account_id"]) for task in self.store.state()["tasks"]}
        self.assertEqual(actual, {(target["work_id"], target["account_id"]) for target in targets})
        self.assertIsNone(self.draft(first["id"])["account_id"])
        self.assertIsNone(self.draft(second["id"])["account_id"])

    def test_saved_publication_settings_are_inherited_and_arrangement_edits_fail_per_target(self):
        work = self.work(path=["来源", "子目录"])
        day = (datetime.now(LOCAL_TIMEZONE) + timedelta(days=2)).date().isoformat()
        saved = {"music_category": "推荐",
                 "publication": {"mode": "platform_scheduled", "date": day}}
        work = self.store.update_draft(work["id"], {"expected_revision": work["revision"], "music_name": "生成旧曲目", **saved})
        result = self.batch([self.target(work, self.accounts[0]),
                             self.target(work, self.accounts[1]),
                             self.target(work, self.accounts[2], overrides={"body": "安排区不能编辑的正文"})],
                            start=False)
        self.assertEqual((result["succeeded"], result["failed"]), (2, 1))
        self.assertEqual(result["items"][2]["code"], "work_content_readonly")
        plans = {task["account_id"]: task for task in self.store.state()["tasks"]}
        for plan in plans.values():
            self.assertNotIn("music_name", plan["snapshot"])
            for field, value in saved.items():
                self.assertEqual(plan["snapshot"][field], value)
        self.assertEqual(plans[self.accounts[1]]["snapshot"]["body"], "源正文")
        self.assertEqual(plans[self.accounts[0]]["snapshot"]["body"], "源正文")
        self.assertEqual(plans[self.accounts[0]]["snapshot"]["tags"], ["源话题"])
        self.assertNotIn(self.accounts[2], plans)
        self.assertEqual(self.draft(work["id"])["body"], "源正文")
        self.assertEqual(self.draft(work["id"])["publication"], saved["publication"])
        for account_id, plan in plans.items():
            self.assertEqual(plan["snapshot"]["account_id"], account_id)
            self.assertEqual(plan["snapshot"]["publisher_identity"]["handle"], "fixture_explorer_" + account_id)

    def test_existing_pair_fails_individually_while_other_account_can_queue(self):
        work = self.work()
        self.batch([self.target(work, self.accounts[0])], start=False)
        result = self.batch([self.target(work, self.accounts[0]),
                             self.target(work, self.accounts[1])], start=False)
        self.assertEqual((result["succeeded"], result["failed"]), (1, 1))
        self.assertEqual(len(self.store.state()["tasks"]), 2)

    def test_single_plan_rejects_invalid_target_account_before_database_binding(self):
        work = self.work()
        for account_id in ([], {}):
            with self.subTest(account_id=account_id), self.assertRaises(DomainError):
                self.store.create_plan({"work_id": work["id"], "expected_revision": 1,
                                        "account_id": account_id, "idempotency_key": uuid4().hex})
        self.assertEqual(self.store.state()["tasks"], [])

    def test_lost_response_replays_exact_mapping_and_changed_mapping_conflicts(self):
        work = self.work()
        targets = [self.target(work, self.accounts[0]), self.target(work, self.accounts[2])]
        key = uuid4().hex
        first = self.batch(targets, start=False, key=key)
        other = Store(self.directory, credentials=NoCredentials())
        self.assertEqual(other.create_batch({"targets": targets, "start": False,
                                             "idempotency_key": key}), first)
        self.assertEqual(len(other.state()["tasks"]), 2)
        with self.assertRaises(DomainError) as error:
            self.batch(targets[:1], start=False, key=key)
        self.assertEqual(error.exception.code, "idempotency_conflict")
        self.assertEqual(len(self.store.state()["tasks"]), 2)

    def test_multiple_account_plans_survive_restart_and_last_cancel_unlocks(self):
        work = self.work()
        self.batch([self.target(work, account_id) for account_id in self.accounts[:2]], start=False)
        self.store = Store(self.directory, credentials=NoCredentials())
        self.assertEqual(self.draft(work["id"])["active_plan_count"], 2)
        plans = self.store.state()["tasks"]
        self.store.cancel_task(plans[0]["id"])
        self.assertTrue(self.draft(work["id"])["locked"])
        self.assertEqual(self.draft(work["id"])["active_plan_count"], 1)
        self.store.cancel_task(plans[1]["id"])
        self.assertFalse(self.draft(work["id"])["locked"])

    def test_unbound_account_can_save_unconfirmed_targets_without_starting_worker(self):
        account = self.account("未绑定", bound=False)
        work = self.work()
        result = self.batch([self.target(work, account)], start=False)
        self.assertEqual(result["succeeded"], 1)
        state = self.store.state()
        self.assertEqual(state["tasks"][0]["execution_authorized"], 0)
        self.assertFalse(state["executor"]["enabled"])
        self.store.configure_execution({"enabled": True})
        self.assertIsNone(self.store.claim_execution())

    def test_cross_account_concurrent_claim_has_one_global_owner(self):
        works = [self.work("并发甲"), self.work("并发乙")]
        self.batch([self.target(work, account) for work, account in zip(works, self.accounts)])
        other = Store(self.directory, credentials=NoCredentials())
        with ThreadPoolExecutor(max_workers=2) as pool:
            claims = list(pool.map(lambda store: store.claim_execution(), [self.store, other]))
        self.assertEqual(sum(attempt is not None for attempt in claims), 1)
        self.assertIsNone(self.store.claim_execution())

    def test_live_owner_with_old_heartbeat_does_not_release_serial_ownership(self):
        works = [self.work("恢复甲"), self.work("恢复乙")]
        self.batch([self.target(work, account) for work, account in zip(works, self.accounts)])
        attempt = self.store.claim_execution()
        stale = (datetime.now(LOCAL_TIMEZONE) - timedelta(minutes=10)).isoformat()
        with self.store.write() as db:
            db.execute("UPDATE execution_attempts SET owner_pid=?,heartbeat_at=? WHERE id=?",
                       (os.getpid(), stale, attempt["attempt_id"]))
        other = Store(self.directory, credentials=NoCredentials())
        other.recover_execution()
        self.assertIsNone(other.claim_execution())
        task = next(task for task in other.state()["tasks"] if task["id"] == attempt["id"])
        self.assertTrue(task["execution_active"])
        self.assertEqual(task["status"], "running")

    def test_dead_submit_owner_becomes_unknown_and_never_replays_same_target(self):
        work = self.work()
        self.batch([self.target(work, self.accounts[0])])
        attempt = self.store.claim_execution()
        self.store.advance_execution(attempt["id"], attempt["attempt_id"], "submitting")
        with self.store.write() as db:
            db.execute("UPDATE execution_attempts SET owner_pid=2147483647 WHERE id=?", (attempt["attempt_id"],))
        restarted = Store(self.directory, credentials=NoCredentials())
        restarted.recover_execution()
        self.assertIsNone(restarted.claim_execution())
        self.assertEqual(restarted.state()["tasks"][0]["status"], "unknown")
        self.assertTrue(restarted.state()["drafts"][0]["locked"])
        self.assertEqual(restarted.state()["receipts"], [])
        self.assertEqual(self.batch([self.target(work, self.accounts[0])])["failed"], 1)

    def test_running_capture_blocks_publication_for_another_account(self):
        self.video_receipt(self.accounts[0])
        capture = self.store.captures.claim()
        self.assertIsNotNone(capture)
        work = self.work("另号发布")
        self.batch([self.target(work, self.accounts[1])])
        self.assertIsNone(self.store.claim_execution())

    def test_running_publication_blocks_capture_for_another_account(self):
        self.video_receipt(self.accounts[0])
        work = self.work("另号发布")
        self.batch([self.target(work, self.accounts[1])])
        self.assertIsNotNone(self.store.claim_execution())
        self.assertIsNone(self.store.captures.claim())

    def test_captures_for_different_accounts_have_one_global_owner(self):
        self.video_receipt(self.accounts[0])
        self.video_receipt(self.accounts[1])
        self.assertIsNotNone(self.store.captures.claim())
        self.assertIsNone(self.store.captures.claim())

    def test_folder_rename_updates_all_stages_and_preserves_plan_origin(self):
        work = self.work(path=["原分类", "子分类"])
        self.batch([self.target(work, self.accounts[0])])
        self.finish(self.store.claim_execution())
        state = self.store.state()
        folder = next(folder for folder in state["library"]["folders"] if folder["name"] == "原分类")
        self.store.library.command({"operation": "rename_folder", "id": folder["id"], "name": "新分类",
                                    "expected_revision": state["library"]["revision"], "idempotency_key": uuid4().hex})
        state = self.store.state()
        for collection in ("drafts", "tasks", "receipts"):
            self.assertEqual(state[collection][0]["category_path"], ["新分类", "子分类"])
        for collection in ("tasks", "receipts"):
            self.assertEqual(state[collection][0]["snapshot"]["library_origin"]["category_path"], ["原分类", "子分类"])

    def test_purged_source_work_keeps_historical_classification_and_media(self):
        work = self.work(path=["保留历史"])
        self.batch([self.target(work, self.accounts[0])])
        self.finish(self.store.claim_execution())
        self.store.recycle("works", work["id"], {"expected_revision": 1})
        preview = self.store.deletions.preview("works", work["id"])
        self.store.deletions.purge("works", work["id"], {
            "expected_revision": 2, "confirmed": True, "preview_token": preview["preview_token"],
            "idempotency_key": uuid4().hex,
        })
        state = self.store.state()
        self.assertEqual(state["drafts"], [])
        self.assertEqual(state["tasks"][0]["category_path"], ["保留历史"])
        self.assertEqual(state["receipts"][0]["category_path"], ["保留历史"])
        retained = state["receipts"][0]["snapshot"]["assets"][0]["file"]
        self.assertTrue((self.directory / "media" / retained).is_file())

    def test_history_tracks_a_surviving_folder_after_source_purge_then_falls_back_if_removed(self):
        original_path = ["原始父目录", "子目录"]
        work = self.work(path=original_path)
        self.batch([self.target(work, self.accounts[0])])
        self.finish(self.store.claim_execution())
        folder_id = self.draft(work["id"])["folder_id"]
        self.store.recycle("works", work["id"], {"expected_revision": 1})
        preview = self.store.deletions.preview("works", work["id"])
        self.store.deletions.purge("works", work["id"], {
            "expected_revision": 2, "confirmed": True, "preview_token": preview["preview_token"],
            "idempotency_key": uuid4().hex,
        })

        def organize(operation, **values):
            return self.store.library.command({
                "operation": operation, "expected_revision": self.store.state()["library"]["revision"],
                "idempotency_key": uuid4().hex, **values,
            })

        organize("rename_folder", id=folder_id, name="已改名子目录")
        for collection in ("tasks", "receipts"):
            item = self.store.state()[collection][0]
            self.assertEqual(item["folder_id"], folder_id)
            self.assertEqual(item["category_path"], ["原始父目录", "已改名子目录"])
            self.assertEqual(item["snapshot"]["library_origin"]["category_path"], original_path)
        destination = organize("create_folder", name="目标父目录", parent_id=None)["id"]
        organize("move_folders", ids=[folder_id], parent_id=destination)
        self.store = Store(self.directory, credentials=NoCredentials())
        for collection in ("tasks", "receipts"):
            item = self.store.state()[collection][0]
            self.assertEqual(item["category_path"], ["目标父目录", "已改名子目录"])
            self.assertEqual(item["snapshot"]["library_origin"]["category_path"], original_path)
        organize("remove_folder", id=folder_id)
        for collection in ("tasks", "receipts"):
            item = self.store.state()[collection][0]
            self.assertEqual(item["category_path"], original_path)
            self.assertEqual(item["snapshot"]["library_origin"]["category_path"], original_path)

    def test_v4_index_and_legacy_plan_migrate_without_losing_classification(self):
        work = self.work(path=["迁移分类"], account_id=self.accounts[0])
        plan = self.store.create_plan({"work_id": work["id"], "expected_revision": 1,
                                       "idempotency_key": uuid4().hex})
        with self.store.write() as db:
            snapshot = json.loads(db.execute("SELECT snapshot FROM tasks WHERE id=?", (plan["id"],)).fetchone()[0])
            snapshot.pop("library_origin", None)
            db.execute("UPDATE tasks SET snapshot=? WHERE id=?", (json.dumps(snapshot), plan["id"]))
            db.execute("DROP INDEX IF EXISTS one_active_plan_per_work_account")
            db.execute("CREATE UNIQUE INDEX one_active_plan_per_work ON tasks(draft_id) WHERE status NOT IN ('cancelled','recorded') AND trashed_at IS NULL")
            db.execute("PRAGMA user_version=4")
            # A pre-6 workspace predates this in-generation marker; leaving it
            # behind would make the backfill look already applied.
            db.execute("DELETE FROM catalog_migrations")
        self.store = Store(self.directory, credentials=NoCredentials())
        migrated = self.store.state()["tasks"][0]
        self.assertEqual(migrated["id"], plan["id"])
        self.assertEqual(migrated["category_path"], ["迁移分类"])
        self.assertEqual(migrated["snapshot"]["library_origin"]["category_path"], ["迁移分类"])
        current = self.draft(work["id"])
        self.assertEqual(current["previous_local_title"], "生成图文")
        self.assertEqual(self.batch([self.target(current, self.accounts[1])], start=False)["succeeded"], 1)
        self.assertEqual(len(self.store.state()["tasks"]), 2)

    def test_page_structure_failure_stops_claiming_the_remaining_ready_targets(self):
        for error_code in ("page_changed", "page_ambiguous"):
            with self.subTest(error_code=error_code):
                first, second = self.work("结构检查甲"), self.work("结构检查乙")
                batch = self.batch([self.target(first, self.accounts[0]), self.target(second, self.accounts[1])])
                claimed = []

                class Publisher:
                    def publish(self, snapshot, **callbacks):
                        callbacks["on_stage"]("filling")
                        raise PublicationPaused(error_code, "生成的编辑器结构不匹配")

                def factory(plan):
                    claimed.append(plan["id"])
                    return Publisher()

                worker = ExecutionWorker(self.store, BrowserManager(self.directory), publisher_factory=factory)
                self.assertTrue(worker.tick())
                state = self.store.state()
                tasks = [task for task in state["tasks"] if task["batch_id"] == batch["batch_id"]]
                failed = next(task for task in tasks if task["draft_id"] == first["id"])
                waiting = next(task for task in tasks if task["draft_id"] == second["id"])
                self.assertEqual((failed["status"], waiting["status"]), ("paused", "ready"))
                self.assertFalse(state["executor"]["enabled"])
                self.assertIn("后续自动接领已暂停", failed["last_error"])
                self.assertEqual(worker.monitor.state()["events"][-1]["message"], failed["last_error"])
                self.assertFalse(worker.tick())
                self.assertEqual(len(claimed), 1)
                self.assertEqual(state["receipts"], [])
                restarted = Store(self.directory, credentials=NoCredentials())
                restarted.recover_execution()
                self.assertFalse(restarted.state()["executor"]["enabled"])
                self.assertIsNone(restarted.claim_execution())
                with self.store.connect() as database:
                    attempts = database.execute(
                        "SELECT e.submit_intent_at,e.status FROM execution_attempts e JOIN tasks t ON t.id=e.task_id WHERE t.batch_id=?",
                        (batch["batch_id"],),
                    ).fetchall()
                self.assertEqual(len(attempts), 1)
                self.assertIsNone(attempts[0]["submit_intent_at"])
                self.assertEqual(attempts[0]["status"], "stopped")
                for task in tasks:
                    self.store.cancel_task(task["id"])

    def test_missing_music_pauses_only_its_target_and_allows_the_next_one(self):
        for error_code in ("music_unavailable", "music_not_found"):
            with self.subTest(error_code=error_code):
                first, second = self.work("音乐检查甲"), self.work("音乐检查乙")
                before_receipts = len(self.store.state()["receipts"])
                batch = self.batch([self.target(first, self.accounts[0]), self.target(second, self.accounts[1])])
                calls = []

                class Publisher:
                    def publish(self, snapshot, **callbacks):
                        calls.append(snapshot["title"])
                        callbacks["on_stage"]("music")
                        if len(calls) == 1:
                            raise PublicationPaused(error_code, "生成的指定音乐不可用")
                        callbacks["on_stage"]("submitting")
                        return {"evidence": {"kind": "success_toast", "text": "发布成功"}}

                worker = ExecutionWorker(self.store, BrowserManager(self.directory),
                                         publisher_factory=lambda plan: Publisher())
                self.assertTrue(worker.tick())
                self.assertTrue(self.store.state()["executor"]["enabled"])
                self.assertTrue(worker.tick())
                state = self.store.state()
                tasks = [task for task in state["tasks"] if task["batch_id"] == batch["batch_id"]]
                self.assertEqual([task["status"] for task in tasks], ["paused", "recorded"])
                self.assertNotIn("后续自动接领已暂停", tasks[0]["last_error"])
                self.assertEqual(len(state["receipts"]), before_receipts + 1)
                self.assertEqual(calls, ["音乐检查甲", "音乐检查乙"])

    def test_structure_error_after_submit_intent_remains_an_uncertain_submission(self):
        first, second = self.work("提交检查甲"), self.work("提交检查乙")
        batch = self.batch([self.target(first, self.accounts[0]), self.target(second, self.accounts[1])])

        class Publisher:
            def publish(self, snapshot, **callbacks):
                callbacks["on_stage"]("submitting")
                raise PublicationPaused("page_changed", "生成的提交后页面变化")

        worker = ExecutionWorker(self.store, BrowserManager(self.directory), publisher_factory=lambda plan: Publisher())
        self.assertTrue(worker.tick())
        state = self.store.state()
        tasks = [task for task in state["tasks"] if task["batch_id"] == batch["batch_id"]]
        self.assertEqual([task["status"] for task in tasks], ["unknown", "ready"])
        self.assertTrue(state["executor"]["enabled"])
        self.assertNotIn("后续自动接领已暂停", tasks[0]["last_error"])
        self.assertTrue(self.draft(first["id"])["locked"])
        self.assertEqual(state["receipts"], [])
        self.assertEqual(worker.monitor.state()["status"], "uncertain")
        with self.store.connect() as database:
            attempt = database.execute("SELECT status,submit_intent_at FROM execution_attempts WHERE task_id=?",
                                       (tasks[0]["id"],)).fetchone()
        self.assertEqual(attempt["status"], "uncertain")
        self.assertTrue(attempt["submit_intent_at"])

    def test_twenty_two_target_recovery_preserves_existing_plans_and_rebuilds_only_cancelled_one(self):
        works = [self.work(f"恢复顺序{index:02d}") for index in range(22)]
        account = self.accounts[0]
        original = self.batch([self.target(work, account) for work in works])
        for _ in range(3):
            attempt = self.store.claim_execution()
            self.store.advance_execution(attempt["id"], attempt["attempt_id"], "filling")
            self.store.fail_execution(attempt["id"], attempt["attempt_id"], "模拟旧版本未找到输入框")
        attempt = self.store.claim_execution()
        self.store.advance_execution(attempt["id"], attempt["attempt_id"], "filling")
        self.store.cancel_task(attempt["id"])
        self.store.fail_execution(attempt["id"], attempt["attempt_id"], "生成的提交前取消", error_code="cancelled")
        self.store.configure_execution({"enabled": False})
        self.store = Store(self.directory, credentials=NoCredentials())
        self.store.recover_execution()
        before = self.store.state()
        self.assertEqual(Counter(task["status"] for task in before["tasks"]),
                         {"paused": 3, "cancelled": 1, "ready": 18})
        self.assertFalse(before["executor"]["enabled"])
        self.assertIsNone(self.store.claim_execution())
        cancelled = next(task for task in before["tasks"] if task["status"] == "cancelled")
        for task in before["tasks"]:
            if task["status"] == "paused":
                self.store.task_action(task["id"], "resume", {"expected_revision": task["control_revision"]})
        source = next(work for work in works if work["id"] == cancelled["draft_id"])
        rebuilt = self.batch([self.target(source, account)], start=False)
        after = self.store.state()
        self.assertEqual(rebuilt["succeeded"], 1)
        self.assertNotEqual(original["batch_id"], rebuilt["batch_id"])
        self.assertEqual(Counter(task["status"] for task in after["tasks"]), {"ready": 22, "cancelled": 1})
        self.assertEqual(len({task["id"] for task in after["tasks"] if task["batch_id"] == original["batch_id"]}), 22)
        self.assertTrue(all(work["active_plan_count"] == 1 for work in after["drafts"]))
        self.assertFalse(after["executor"]["enabled"])
        self.assertIsNone(self.store.claim_execution())
        self.assertEqual(after["receipts"], [])
        with self.store.connect() as database:
            attempts = database.execute("SELECT status,submit_intent_at FROM execution_attempts").fetchall()
        self.assertEqual(len(attempts), 4)
        self.assertTrue(all(row["status"] == "stopped" and row["submit_intent_at"] is None for row in attempts))

    def test_cancelled_uncertain_submission_cannot_resume_or_rebuild_without_explicit_resolution(self):
        work = self.work("生成的提交结果待核对")
        self.batch([self.target(work, self.accounts[0])])
        attempt = self.store.claim_execution()
        self.store.advance_execution(attempt["id"], attempt["attempt_id"], "submitting")
        self.store.cancel_task(attempt["id"])
        self.store.fail_execution(attempt["id"], attempt["attempt_id"], "生成的提交后页面变化", error_code="page_changed")
        task = self.store.state()["tasks"][0]
        self.assertEqual(task["status"], "reconciling")
        self.assertTrue(self.draft(work["id"])["locked"])
        self.assertEqual(self.batch([self.target(work, self.accounts[0])], start=False)["failed"], 1)
        with self.assertRaises(DomainError):
            self.store.task_action(task["id"], "resume", {"expected_revision": task["control_revision"]})
        with self.assertRaises(DomainError):
            self.store.task_action(task["id"], "resolve-not-submitted", {
                "expected_revision": task["control_revision"], "confirmed": False, "note": "生成的核对说明",
            })
        self.assertEqual(self.store.state()["tasks"][0]["status"], "reconciling")
        self.assertEqual(self.store.state()["receipts"], [])
        self.store.task_action(task["id"], "resolve-not-submitted", {
            "expected_revision": task["control_revision"], "confirmed": True, "note": "隔离模拟人工核对平台未收到投稿",
        })
        self.assertFalse(self.draft(work["id"])["locked"])
        self.assertEqual(self.batch([self.target(work, self.accounts[0])], start=False)["succeeded"], 1)
        self.assertEqual(len(self.store.state()["tasks"]), 2)


if __name__ == "__main__":
    unittest.main()
