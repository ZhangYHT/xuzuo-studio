"""Exercise lifecycle contracts with new fictitious workspaces only."""

from pathlib import Path
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
import json
import sqlite3
import tempfile
import threading
import unittest
from datetime import datetime, timedelta
from unittest.mock import Mock, patch
from urllib.error import HTTPError
from urllib.request import Request, urlopen

from server import WorkbenchServer
from workbench.errors import DomainError
from workbench.store import LOCAL_TIMEZONE, Store


class BackendConsistencyTests(unittest.TestCase):
    def setUp(self):
        root = Path(__file__).resolve().parents[1] / "output" / "tests"
        root.mkdir(parents=True, exist_ok=True)
        self.temp = tempfile.TemporaryDirectory(prefix="backend-consistency-", dir=root)
        self.store = Store(Path(self.temp.name))
        self.account = self.store.add_account({"name": "虚构一致性账号"})
        self.store.integration.bind_account(self.account, {"expected_revision": 1, "handle": "fixture_consistency"})
        asset = {"id": "c" * 32, "file": "c" * 32 + ".png", "mime": "image/png",
                 "name": "fixture-consistency.png", "url": "/media/" + "c" * 32 + ".png"}
        self.store.register_assets([asset])
        self.work = self.store.create_work({"title": "虚构一致性作品", "account_id": self.account,
                                           "asset_ids": [asset["id"]]})

    def tearDown(self):
        self.temp.cleanup()

    def active_submit(self):
        batch = self.store.create_batch({"items": [{"id": self.work["id"], "expected_revision": 1}],
                                         "idempotency_key": "consistency-batch"})
        task_id = batch["items"][0]["task_id"]
        attempt = self.store.claim_execution()
        self.store.advance_execution(task_id, attempt["attempt_id"], "submitting")
        return task_id, attempt

    def task(self, task_id):
        return next(task for task in self.store.state()["tasks"] if task["id"] == task_id)

    def test_not_submitted_resolution_waits_for_live_publisher_to_release_ownership(self):
        task_id, attempt = self.active_submit()
        task = self.task(task_id)
        self.store.cancel_task(task_id, {"expected_revision": task["control_revision"]})
        task = self.task(task_id)
        self.assertEqual(task["status"], "reconciling")
        with self.assertRaises(DomainError):
            self.store.task_action(task_id, "resolve-not-submitted", {
                "expected_revision": task["control_revision"], "confirmed": True,
                "note": "虚构核对。页面暂时还没有出现作品。",
            })
        self.assertTrue(self.store.state()["drafts"][0]["locked"])
        self.assertNotIn("resolve-not-submitted", self.task(task_id)["allowed_actions"])
        self.store.fail_execution(task_id, attempt["attempt_id"], "虚构提交连接已结束", uncertain=True)
        task = self.task(task_id)
        self.store.task_action(task_id, "resolve-not-submitted", {
            "expected_revision": task["control_revision"], "confirmed": True, "note": "已核对平台未收到",
        })
        self.assertEqual(self.task(task_id)["status"], "cancelled")
        self.assertFalse(self.store.state()["drafts"][0]["locked"])

    def test_manual_success_preserves_receipt_and_lock_until_late_success_releases_execution(self):
        task_id, attempt = self.active_submit()
        receipt = self.store.save_receipt({"task_id": task_id, "submitted_at": "2026-11-11T10:00:00+08:00",
                                           "status": "public", "note": "用户已核对的原备注"})
        self.store.update_receipt(receipt["id"], {"expected_revision": 1, "note": "用户后来补充的备注"})
        state = self.store.state()
        self.assertEqual(self.task(task_id)["status"], "recorded")
        self.assertTrue(self.task(task_id)["execution_active"])
        self.assertTrue(state["drafts"][0]["locked"])
        self.assertIn("等待执行结束", state["drafts"][0]["lock_reason"])
        self.assertNotIn("trash", self.task(task_id)["allowed_actions"])
        with self.assertRaises(DomainError):
            self.store.create_plan({"work_id": self.work["id"], "expected_revision": 1, "idempotency_key": "too-early"})
        with self.assertRaises(DomainError):
            self.store.update_draft(self.work["id"], {"expected_revision": 1, "title": "尚不能改"})
        with self.assertRaises(DomainError):
            self.store.recycle("publication-plans", task_id, {"expected_revision": self.task(task_id)["control_revision"]})
        result = self.store.complete_execution(task_id, attempt["attempt_id"], {
            "evidence": {"kind": "success_toast", "text": "发布成功"},
        })
        self.assertEqual(result["id"], receipt["id"])
        state = self.store.state()
        self.assertFalse(state["drafts"][0]["locked"])
        self.assertEqual(len(state["receipts"]), 1)
        self.assertEqual(state["receipts"][0]["note"], "用户后来补充的备注")
        self.assertEqual(state["receipts"][0]["status"], "public")
        self.assertEqual(state["receipts"][0]["source"], "manual")
        self.assertEqual(len(state["integration"]["events"]), 1)
        self.assertFalse(self.task(task_id)["execution_active"])
        self.store.create_plan({"work_id": self.work["id"], "expected_revision": 1, "idempotency_key": "after-release"})

    def test_manual_success_stays_recorded_when_publisher_stops_with_error(self):
        task_id, attempt = self.active_submit()
        self.store.save_receipt({"task_id": task_id, "submitted_at": "2026-11-11T10:00:00+08:00", "note": "已人工核对提交成功"})
        self.assertTrue(self.store.state()["drafts"][0]["locked"])
        self.store.fail_execution(task_id, attempt["attempt_id"], "发布进程响应已结束", uncertain=True)
        state = self.store.state()
        self.assertFalse(state["drafts"][0]["locked"])
        self.assertEqual(self.task(task_id)["status"], "recorded")
        self.assertEqual(state["receipts"][0]["note"], "已人工核对提交成功")
        self.assertEqual(len(state["integration"]["events"]), 1)

    def test_account_recycle_waits_for_in_flight_submission_and_reconciliation(self):
        task_id, attempt = self.active_submit()
        account = self.store.state()["accounts"][0]
        with self.assertRaises(DomainError) as blocked:
            self.store.recycle("accounts", self.account, {"expected_revision": account["revision"]})
        self.assertEqual(blocked.exception.code, "execution_active")
        self.store.cancel_task(task_id, {"expected_revision": self.task(task_id)["control_revision"]})
        with self.assertRaises(DomainError):
            self.store.task_action(task_id, "resolve-not-submitted", {
                "expected_revision": self.task(task_id)["control_revision"], "confirmed": True, "note": "尚未看到结果",
            })
        self.assertTrue(self.store.state()["drafts"][0]["locked"])
        self.store.fail_execution(task_id, attempt["attempt_id"], "进程已停止", uncertain=True)
        with self.assertRaises(DomainError) as blocked:
            self.store.recycle("accounts", self.account, {"expected_revision": account["revision"]})
        self.assertEqual(blocked.exception.code, "execution_active")
        self.store.task_action(task_id, "resolve-not-submitted", {
            "expected_revision": self.task(task_id)["control_revision"], "confirmed": True, "note": "停止后已核对未提交",
        })
        self.assertFalse(self.store.state()["drafts"][0]["locked"])
        self.store.recycle("accounts", self.account, {"expected_revision": account["revision"]})

    def test_disabled_account_can_open_its_browser_but_cannot_publish(self):
        account = self.store.state()["accounts"][0]
        changed = self.store.update_account(self.account, {"expected_revision": account["revision"], "status": "disabled"})
        self.assertIn("open", self.store.state()["accounts"][0]["allowed_actions"])
        server = WorkbenchServer(("127.0.0.1", 0), Path(self.temp.name), start_workers=False)
        server.browsers.open = Mock(return_value="虚构浏览器已打开")
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        base = f"http://127.0.0.1:{server.server_port}"

        def request(path, data):
            message = Request(base + path, json.dumps(data).encode("utf-8"),
                              {"Content-Type": "application/json", "X-Workspace-Token": server.workspace_token})
            try:
                response = urlopen(message, timeout=5)
            except HTTPError as error:
                response = error
            with response:
                return response.status, json.loads(response.read())

        try:
            with patch.object(server.store, "state", wraps=server.store.state) as full_state:
                status, payload = request(f"/api/v2/accounts/{self.account}/open", {})
                full_state.assert_not_called()
            self.assertEqual(status, 200, payload)
            server.browsers.open.assert_called_once()
            status, payload = request("/api/v2/publication-plans", {
                "work_id": self.work["id"], "expected_revision": 1, "idempotency_key": "disabled-plan",
            })
            self.assertEqual(status, 409)
            self.assertEqual(payload["code"], "account_disabled")
            self.assertFalse(self.store.state()["drafts"][0]["locked"])
            self.store.recycle("accounts", self.account, {"expected_revision": changed["revision"]})
            status, payload = request(f"/api/v2/accounts/{self.account}/open", {})
            self.assertEqual(status, 409)
            self.assertEqual(payload["code"], "account_disabled")
            server.browsers.open.assert_called_once()
        finally:
            server.shutdown()
            server.server_close()
            thread.join(timeout=5)

    def test_creation_intents_survive_retry_restart_and_concurrent_delivery(self):
        account_payload = {"name": "同名账号允许独立建立", "note": "原始备注", "idempotency_key": "account-intent"}
        other = Store(Path(self.temp.name))
        with ThreadPoolExecutor(max_workers=2) as pool:
            first, replay = list(pool.map(lambda store: store.add_account(account_payload), (self.store, other)))
        self.assertEqual(first, replay)
        self.assertEqual(len(self.store.state()["accounts"]), 2)
        self.assertEqual(Store(Path(self.temp.name)).add_account(account_payload), first)
        with self.assertRaises(DomainError) as conflict:
            self.store.add_account({**account_payload, "note": "已改变的创建意图"})
        self.assertEqual(conflict.exception.code, "idempotency_conflict")
        self.store.add_account({"name": account_payload["name"]})
        self.assertEqual(len(self.store.state()["accounts"]), 3)

        work_payload = {"title": "创建意图作品", "body": "正文", "idempotency_key": "work-intent"}
        created = self.store.create_work(work_payload)
        self.assertEqual(Store(Path(self.temp.name)).create_work(work_payload), created)
        self.assertEqual(len(self.store.state()["drafts"]), 2)
        with self.assertRaises(DomainError) as conflict:
            self.store.create_work({**work_payload, "title": "另一个作品"})
        self.assertEqual(conflict.exception.code, "idempotency_conflict")
        with self.assertRaises(DomainError) as conflict:
            self.store.create_work({"title": "跨操作不能重用标识", "idempotency_key": "account-intent"})
        self.assertEqual(conflict.exception.code, "idempotency_conflict")

    def test_copy_retry_returns_original_copy_after_source_changes(self):
        payload = {"idempotency_key": "copy-intent"}
        copied = self.store.copy_work(self.work["id"], payload)
        self.store.update_draft(self.work["id"], {"expected_revision": 1, "title": "来源已修改"})
        replayed = Store(Path(self.temp.name)).copy_work(self.work["id"], payload)
        self.assertEqual(copied, replayed)
        works = self.store.state()["drafts"]
        self.assertEqual(len(works), 2)
        self.assertEqual(next(work for work in works if work["id"] == copied["id"])["title"], "虚构一致性作品")
        next_copy = self.store.copy_work(self.work["id"], {"idempotency_key": "next-copy-intent"})
        self.assertNotEqual(next_copy["id"], copied["id"])

    def test_manual_receipt_creation_retry_preserves_later_edits_and_single_event(self):
        plan = self.store.create_plan({"work_id": self.work["id"], "expected_revision": 1, "idempotency_key": "receipt-plan"})
        payload = {"task_id": plan["id"], "submitted_at": "2026-11-11T10:00:00+08:00",
                   "note": "首次登记", "idempotency_key": "receipt-intent"}
        receipt = self.store.save_receipt(payload)
        self.store.update_receipt(receipt["id"], {"expected_revision": 1, "note": "后续编辑已保存"})
        self.assertEqual(Store(Path(self.temp.name)).save_receipt(payload), receipt)
        state = self.store.state()
        self.assertEqual(len(state["receipts"]), 1)
        self.assertEqual(len(state["integration"]["events"]), 1)
        self.assertEqual(state["receipts"][0]["revision"], 2)
        self.assertEqual(state["receipts"][0]["note"], "后续编辑已保存")
        with self.assertRaises(DomainError) as conflict:
            self.store.save_receipt({**payload, "note": "不能把重试偷偷变成改写"})
        self.assertEqual(conflict.exception.code, "idempotency_conflict")
        with self.assertRaises(DomainError) as conflict:
            self.store.update_receipt(receipt["id"], {"expected_revision": 1, "note": "旧版本"})
        self.assertEqual(conflict.exception.code, "revision_conflict")

    def test_account_update_retry_does_not_repeat_disable_or_overwrite_later_note(self):
        account = self.store.state()["accounts"][0]
        payload = {"expected_revision": account["revision"], "status": "disabled", "note": "首次保存",
                   "idempotency_key": "account-update"}
        saved = self.store.update_account(self.account, payload)
        self.assertEqual(Store(Path(self.temp.name)).update_account(self.account, payload), saved)
        self.store.update_account(self.account, {"expected_revision": saved["revision"], "note": "后来保存"})
        self.assertEqual(self.store.update_account(self.account, payload), saved)
        self.assertEqual(self.store.state()["accounts"][0]["note"], "后来保存")
        with self.assertRaises(DomainError) as conflict:
            self.store.update_account(self.account, {**payload, "note": "改变意图"})
        self.assertEqual(conflict.exception.code, "idempotency_conflict")
        with self.assertRaises(DomainError) as conflict:
            self.store.update_account(self.account, {"expected_revision": account["revision"], "note": "旧版本无标识"})
        self.assertEqual(conflict.exception.code, "revision_conflict")

    def test_work_update_retry_does_not_overwrite_newer_content(self):
        payload = {"expected_revision": 1, "title": "首次保存", "idempotency_key": "work-update"}
        saved = self.store.update_draft(self.work["id"], payload)
        self.assertEqual(Store(Path(self.temp.name)).update_draft(self.work["id"], payload), saved)
        self.store.update_draft(self.work["id"], {"expected_revision": saved["revision"], "title": "后来保存"})
        self.assertEqual(self.store.update_draft(self.work["id"], payload), saved)
        self.assertEqual(self.store.state()["drafts"][0]["title"], "后来保存")
        with self.assertRaises(DomainError) as conflict:
            self.store.update_draft(self.work["id"], {**payload, "title": "改变意图"})
        self.assertEqual(conflict.exception.code, "idempotency_conflict")
        other = self.store.create_work({"title": "另一作品"})
        with self.assertRaises(DomainError) as conflict:
            self.store.update_draft(other["id"], payload)
        self.assertEqual(conflict.exception.code, "idempotency_conflict")

    def test_receipt_update_retry_keeps_attachment_and_text_revisions_independent(self):
        plan = self.store.create_plan({"work_id": self.work["id"], "expected_revision": 1, "idempotency_key": "update-receipt-plan"})
        receipt = self.store.save_receipt({"task_id": plan["id"], "submitted_at": "2026-11-11T10:00:00+08:00"})
        payload = {"expected_revision": 1, "note": "首次保存", "idempotency_key": "receipt-update"}
        saved = self.store.update_receipt(receipt["id"], payload)
        self.store.receipt_attachments(receipt["id"], {"expected_attachments_revision": 1, "asset_ids": ["c" * 32]})
        self.assertEqual(Store(Path(self.temp.name)).update_receipt(receipt["id"], payload), saved)
        self.store.update_receipt(receipt["id"], {"expected_revision": saved["revision"], "note": "后来保存"})
        self.assertEqual(self.store.update_receipt(receipt["id"], payload), saved)
        current = self.store.state()["receipts"][0]
        self.assertEqual(current["note"], "后来保存")
        self.assertEqual(len(current["screenshots"]), 1)
        self.assertEqual(current["attachments_revision"], 2)
        with self.assertRaises(DomainError) as conflict:
            self.store.update_receipt(receipt["id"], {**payload, "note": "改变意图"})
        self.assertEqual(conflict.exception.code, "idempotency_conflict")

    def test_recycle_and_restore_retries_do_not_reapply_old_deletion(self):
        trash_payload = {"expected_revision": 1, "idempotency_key": "trash-work-intent"}
        trashed = self.store.recycle("works", self.work["id"], trash_payload)
        self.assertEqual(Store(Path(self.temp.name)).recycle("works", self.work["id"], trash_payload), trashed)
        restore_payload = {"expected_revision": trashed["revision"], "idempotency_key": "restore-work-intent"}
        restored = self.store.recycle("works", self.work["id"], restore_payload, restore=True)
        self.assertEqual(self.store.recycle("works", self.work["id"], restore_payload, restore=True), restored)
        self.assertEqual(self.store.recycle("works", self.work["id"], trash_payload), trashed)
        self.assertEqual(len(self.store.state()["drafts"]), 1)
        self.assertEqual(self.store.state()["drafts"][0]["revision"], restored["revision"])
        with self.assertRaises(DomainError) as conflict:
            self.store.recycle("works", self.work["id"], trash_payload, restore=True)
        self.assertEqual(conflict.exception.code, "idempotency_conflict")
        with self.assertRaises(DomainError) as conflict:
            self.store.recycle("accounts", self.account, trash_payload)
        self.assertEqual(conflict.exception.code, "idempotency_conflict")

    def test_queue_rejects_known_copy_limits_before_locking_the_work(self):
        for suffix, body, tags, title in (("正文加话题", "文" * 998, ["话"], ""),
                                           ("表情正文", "😀" * 501, [], "攻略")):
            with self.subTest(case=suffix):
                work = self.store.create_work({"title": title or suffix, "body": body, "tags": tags,
                                               "account_id": self.account,
                                               "asset_ids": ["c" * 32]})
                with self.assertRaises(DomainError) as too_long:
                    self.store.create_plan({"work_id": work["id"], "expected_revision": 1,
                                            "idempotency_key": "copy-limit-" + suffix})
                self.assertEqual(too_long.exception.code, "content_too_long")
                current = next(row for row in self.store.state()["drafts"] if row["id"] == work["id"])
                self.assertFalse(current["locked"])
                self.assertEqual(current["body"], body)

    def test_queue_accepts_the_existing_platform_copy_boundary(self):
        work = self.store.create_work({"title": "攻略", "body": "攻略\n" + "文" * 994, "tags": ["话"],
                                       "account_id": self.account,
                                       "asset_ids": ["c" * 32]})
        plan = self.store.create_plan({"work_id": work["id"], "expected_revision": 1, "idempotency_key": "copy-exact-limit"})
        self.assertEqual(self.task(plan["id"])["status"], "ready")

    def test_work_creation_time_stays_fixed_for_create_import_copy_and_merge(self):
        original_time = "2026-11-11T09:00:00.123456+08:00"
        later_time = "2026-11-11T10:00:00.234567+08:00"
        with patch("workbench.store.now", return_value=original_time):
            first = self.store.create_work({"title": "先创建", "asset_ids": ["c" * 32]})
            second = self.store.create_work({"title": "后创建", "asset_ids": ["c" * 32]})
        with patch("workbench.store.now", return_value=later_time):
            self.store.update_draft(first["id"], {"expected_revision": 1, "title": "后修改"})
            copied = self.store.copy_work(first["id"])
            imported = self.store.add_drafts([{"title": "导入作品", "kind": "image", "assets": []}])[0]
            merged = self.store.merge_works({"items": [{"id": first["id"], "expected_revision": 2},
                                                       {"id": second["id"], "expected_revision": 1}],
                                             "changes": {"publication": {"mode": "immediate"}}, "idempotency_key": "creation-time-merge"})
        works = {work["id"]: work for work in Store(Path(self.temp.name)).state()["drafts"]}
        self.assertEqual(works[first["id"]]["created_at"], original_time)
        self.assertEqual(works[first["id"]]["updated_at"], later_time)
        self.assertLess(works[first["id"]]["created_order"], works[second["id"]]["created_order"])
        for item_id in (copied["id"], imported, merged["id"]):
            self.assertEqual(works[item_id]["created_at"], later_time)

    def test_legacy_creation_time_uses_available_baseline_only_once(self):
        directory = Path(self.temp.name) / "legacy-isolated"
        directory.mkdir()
        baseline = "2026-11-10T09:00:00+08:00"
        with closing(sqlite3.connect(directory / "workbench.sqlite3")) as db, db:
            db.execute("CREATE TABLE drafts(id TEXT PRIMARY KEY,content TEXT NOT NULL,revision INTEGER NOT NULL,updated_at TEXT NOT NULL)")
            db.execute("INSERT INTO drafts VALUES(?,?,1,?)", ("d" * 32, json.dumps({"title": "历史作品", "assets": []}), baseline))
        migrated = Store(directory)
        self.assertEqual(migrated.state()["drafts"][0]["created_at"], baseline)
        migrated.update_draft("d" * 32, {"expected_revision": 1, "title": "历史作品新名称"})
        self.assertEqual(Store(directory).state()["drafts"][0]["created_at"], baseline)

    def test_identity_save_retry_preserves_binding_and_does_not_bypass_edit_locks(self):
        account = self.store.state()["accounts"][0]
        payload = {"expected_revision": account["revision"], "handle": "fixture_new_binding", "idempotency_key": "identity-intent"}
        saved = self.store.integration.bind_account(self.account, payload)
        plan = self.store.create_plan({"work_id": self.work["id"], "expected_revision": 1, "idempotency_key": "identity-plan"})
        self.assertEqual(Store(Path(self.temp.name)).integration.bind_account(self.account, payload), saved)
        self.assertEqual(self.store.state()["accounts"][0]["identity"]["handle"], "fixture_new_binding")
        self.assertEqual(self.task(plan["id"])["snapshot"]["publisher_identity"]["handle"], "fixture_new_binding")
        with self.assertRaises(DomainError) as conflict:
            self.store.integration.bind_account(self.account, {**payload, "handle": "different_binding"})
        self.assertEqual(conflict.exception.code, "idempotency_conflict")
        with self.assertRaises(DomainError) as locked:
            self.store.integration.bind_account(self.account, {"expected_revision": saved["revision"], "handle": "different_binding"})
        self.assertEqual(locked.exception.code, "account_locked")

    def test_plan_command_retries_preserve_later_transitions(self):
        plan = self.store.create_plan({"work_id": self.work["id"], "expected_revision": 1, "idempotency_key": "command-plan"})
        start = {"expected_revision": 1, "idempotency_key": "start-command"}
        started = self.store.start_plan(plan["id"], start)
        self.assertEqual(Store(Path(self.temp.name)).start_plan(plan["id"], start), started)
        self.assertEqual(self.task(plan["id"])["control_revision"], 2)
        pause = {"expected_revision": 2, "idempotency_key": "pause-command"}
        paused = self.store.task_action(plan["id"], "pause", pause)
        self.assertEqual(self.store.task_action(plan["id"], "pause", pause), paused)
        resumed = self.store.task_action(plan["id"], "resume", {"expected_revision": paused["control_revision"]})
        self.assertEqual(self.store.task_action(plan["id"], "pause", pause), paused)
        self.assertEqual(self.task(plan["id"])["status"], "ready")
        future = (datetime.now(LOCAL_TIMEZONE) + timedelta(hours=1)).isoformat(timespec="seconds")
        reschedule = {"expected_revision": resumed["control_revision"], "planned_at": future, "idempotency_key": "reschedule-command"}
        with self.assertRaises(DomainError) as removed:
            self.store.task_action(plan["id"], "reschedule", reschedule)
        self.assertEqual(removed.exception.status, 410)
        self.assertIsNone(self.task(plan["id"])["planned_at"])
        self.assertEqual(self.task(plan["id"])["control_revision"], resumed["control_revision"])
        cancel = {"expected_revision": resumed["control_revision"], "idempotency_key": "cancel-command"}
        changed = self.store.task_action(plan["id"], "cancel", cancel)
        self.assertEqual(Store(Path(self.temp.name)).task_action(plan["id"], "cancel", cancel), changed)
        with self.assertRaises(DomainError) as conflict:
            self.store.task_action(plan["id"], "pause", cancel)
        self.assertEqual(conflict.exception.code, "idempotency_conflict")

    def test_not_submitted_command_retry_does_not_duplicate_manual_audit(self):
        task_id, attempt = self.active_submit()
        self.store.fail_execution(task_id, attempt["attempt_id"], "虚构连接已经结束", uncertain=True)
        payload = {"expected_revision": self.task(task_id)["control_revision"], "confirmed": True,
                   "note": "已确认平台未收到", "idempotency_key": "resolve-command"}
        resolved = self.store.task_action(task_id, "resolve-not-submitted", payload)
        self.assertEqual(Store(Path(self.temp.name)).task_action(task_id, "resolve-not-submitted", payload), resolved)
        with self.store.connect() as db:
            count = db.execute("SELECT COUNT(*) FROM changes WHERE entity='plan' AND entity_id=?", (task_id,)).fetchone()[0]
        self.assertEqual(count, 1)
        self.assertFalse(self.store.state()["drafts"][0]["locked"])


if __name__ == "__main__":
    unittest.main()
