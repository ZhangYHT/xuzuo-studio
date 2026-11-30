"""Account login failures pause only that account's waiting publication plans."""

from copy import deepcopy
from datetime import datetime, timedelta
import unittest

import test_execution as execution_fixture
from workbench.errors import DomainError
from workbench.publisher_types import PublicationPaused
from workbench.publication import LOCAL_TIMEZONE


class LoginQueuePauseTests(unittest.TestCase):
    def setUp(self):
        self.fixture = execution_fixture.ExecutionTests("runTest")
        self.fixture.setUp()
        self.addCleanup(self.fixture.tearDown)
        self.store = self.fixture.store
        self.accounts = [self.store.add_account({"name": "虚构登录队列账号" + str(index)}) for index in range(2)]
        for index, account_id in enumerate(self.accounts):
            self.store.integration.bind_account(account_id, {"expected_revision": 1, "handle": f"fixture-login-account-{index}"})
        works = [self.store.create_work({"title": f"虚构登录计划{index}", "kind": "image",
                                        "account_id": self.accounts[0 if index < 6 else 1],
                                        "publication": {"mode": "platform_scheduled", "date": (datetime.now(LOCAL_TIMEZONE) + timedelta(days=3)).date().isoformat()} if index == 1 else {"mode": "immediate"},
                                        "asset_ids": [self.fixture.asset["id"]]}) for index in range(7)]
        batch = self.store.create_batch({"items": [{"id": work["id"], "expected_revision": work["revision"]} for work in works],
                                         "idempotency_key": "fixture-login-expiry-batch"})
        self.tasks = [item["task_id"] for item in batch["items"]]
        self.store.save_receipt({"task_id": self.tasks[4], "submitted_at": datetime.now(LOCAL_TIMEZONE).isoformat(),
                                 "status": "submitted"})
        with self.store.write() as db:
            db.execute("UPDATE tasks SET status='unknown' WHERE id=?", (self.tasks[3],))
            db.execute("UPDATE tasks SET trashed_at='2026-11-01T00:00:00+08:00' WHERE id=?", (self.tasks[5],))

    def current_tasks(self):
        state = self.store.state()
        return {item["id"]: item for item in state["tasks"] + state["trash"]["tasks"]}

    def fail_login(self):
        class Publisher:
            def publish(self, snapshot, **callbacks):
                callbacks["on_stage"]("checking_identity")
                raise PublicationPaused("login_required", "虚构账号未登录，请重新登录后手动恢复")
        worker = self.fixture.worker(lambda plan: Publisher())
        self.assertTrue(worker.tick())
        return worker

    def test_login_failure_pauses_same_account_ready_and_preserves_other_lifecycles(self):
        before = deepcopy(self.current_tasks())
        self.fail_login()
        after = self.current_tasks()
        for task_id in self.tasks[:3]:
            self.assertEqual(after[task_id]["status"], "paused")
            self.assertIn("登录", after[task_id]["last_error"])
        for task_id in self.tasks[1:3]:
            self.assertEqual(after[task_id]["snapshot"], before[task_id]["snapshot"])
            self.assertEqual(after[task_id]["planned_at"], before[task_id]["planned_at"])
            self.assertEqual(after[task_id]["execution_authorized"], before[task_id]["execution_authorized"])
            self.assertEqual(after[task_id]["control_revision"], before[task_id]["control_revision"] + 1)
        for task_id in self.tasks[3:]:
            self.assertEqual(after[task_id], before[task_id])

    def test_other_account_can_continue_after_expired_account_stops(self):
        calls = []
        account_id = self.accounts[0]
        class Publisher:
            def publish(self, snapshot, **callbacks):
                calls.append(callbacks["account_id"])
                callbacks["on_stage"]("checking_identity")
                if callbacks["account_id"] == account_id:
                    raise PublicationPaused("login_required", "虚构账号未登录")
                callbacks["on_stage"]("submitting")
                return {"evidence": {"kind": "success_toast", "text": "投稿成功"}}
        worker = self.fixture.worker(lambda plan: Publisher())
        self.assertTrue(worker.tick())
        self.assertTrue(worker.tick())
        self.assertFalse(worker.tick())
        self.assertEqual(calls, self.accounts)
        self.assertEqual(self.current_tasks()[self.tasks[6]]["status"], "recorded")

    def test_authenticated_metadata_refresh_does_not_resume_paused_plans(self):
        self.fail_login()
        other = self.current_tasks()[self.tasks[6]]
        self.store.cancel_task(other["id"], {"expected_revision": other["control_revision"]})
        before = self.current_tasks()
        self.store.refresh_account_metadata(self.accounts[0], {
            "handle": "fixture-login-account-0", "nickname": "重新登录后的虚构昵称"})
        self.assertEqual(self.current_tasks(), before)
        self.assertIsNone(self.store.claim_execution())
        paused = self.current_tasks()[self.tasks[1]]
        self.store.task_action(paused["id"], "resume", {"expected_revision": paused["control_revision"]})
        self.assertEqual(self.store.claim_execution()["id"], paused["id"])

    def test_content_specific_failure_keeps_other_ready_plans_available(self):
        class Publisher:
            def publish(self, snapshot, **callbacks):
                raise PublicationPaused("music_unavailable", "虚构作品音乐不可用")
        worker = self.fixture.worker(lambda plan: Publisher())
        self.assertTrue(worker.tick())
        tasks = self.current_tasks()
        self.assertEqual(tasks[self.tasks[0]]["status"], "paused")
        for task_id in (self.tasks[1], self.tasks[2], self.tasks[6]):
            self.assertEqual(tasks[task_id]["status"], "ready")

    def test_exhausted_browser_connection_pauses_only_authorized_account_and_retries_only_selected(self):
        first, sibling, unarmed = self.tasks[:3]
        with self.store.write() as db:
            db.execute("UPDATE tasks SET execution_authorized=0 WHERE id=?", (unarmed,))
        before = deepcopy(self.current_tasks())
        calls, offline = [], True

        class Publisher:
            def publish(self, snapshot, **callbacks):
                callbacks["on_stage"]("checking_identity")
                calls.append(callbacks["account_id"])
                if offline and callbacks["account_id"] == before[first]["account_id"]:
                    raise PublicationPaused("browser_connection_timeout", "虚构专用 Chrome 连不上")
                callbacks["on_stage"]("submitting")
                return {"evidence": {"kind": "success_toast", "text": "发布成功"}}

        worker = self.fixture.worker(lambda plan: Publisher())
        self.assertTrue(worker.tick())
        held = self.current_tasks()
        self.assertEqual((held[first]["status"], held[sibling]["status"]), ("paused", "paused"))
        self.assertFalse(held[first]["execution_authorized"])
        self.assertFalse(held[sibling]["execution_authorized"])
        self.assertEqual(held[sibling]["last_error_code"], "browser_connection_timeout")
        self.assertIn("另有 1 条", held[first]["last_error"])
        self.assertEqual(held[unarmed], before[unarmed])
        self.assertEqual(held[self.tasks[6]], before[self.tasks[6]])
        self.assertTrue(self.store.state()["executor"]["enabled"])
        with self.store.connect() as db:
            attempts = db.execute("SELECT status,submit_intent_at FROM execution_attempts WHERE task_id=?", (first,)).fetchall()
        self.assertEqual([tuple(attempt) for attempt in attempts], [("stopped", None)])

        self.assertTrue(worker.tick())
        self.assertFalse(worker.tick())
        offline = False
        self.store.start_plan(first, {"expected_revision": held[first]["control_revision"]})
        self.assertTrue(worker.tick())
        self.assertFalse(worker.tick())
        self.assertEqual(calls, [self.accounts[0], self.accounts[1], self.accounts[0]])
        self.assertEqual(self.current_tasks()[sibling]["status"], "paused")

    def test_editor_timeout_is_item_local_and_any_existing_submit_intent_remains_fenced(self):
        class Publisher:
            def publish(self, snapshot, **callbacks):
                callbacks["on_stage"]("checking_identity")
                if snapshot["title"].endswith("0"):
                    raise PublicationPaused("editor_navigation_timeout", "虚构编辑器打开超时")
                callbacks["on_stage"]("submitting")
                raise PublicationPaused("browser_connection_interrupted", "虚构提交后断连")

        worker = self.fixture.worker(lambda plan: Publisher())
        self.assertTrue(worker.tick())
        local = self.current_tasks()
        self.assertEqual(local[self.tasks[0]]["status"], "paused")
        self.assertEqual(local[self.tasks[1]]["status"], "ready")
        self.assertTrue(worker.tick())
        uncertain = self.current_tasks()
        self.assertEqual(uncertain[self.tasks[1]]["status"], "unknown")
        self.assertEqual(uncertain[self.tasks[2]]["status"], "ready")
        self.assertTrue(self.store.state()["executor"]["enabled"])

    def test_account_owner_busy_stops_repeated_preparation_for_that_account_only(self):
        claims = []

        def acquire_publisher(plan):
            claims.append(plan["account_id"])
            raise DomainError("虚构账号原 Chrome 正在运行，但暂无连接", "browser_busy", 409)

        worker = self.fixture.worker(acquire_publisher)
        self.assertTrue(worker.tick())
        paused = self.current_tasks()
        for task_id in self.tasks[:3]:
            self.assertEqual(paused[task_id]["status"], "paused")
            self.assertEqual(paused[task_id]["last_error_code"], "browser_busy")
        self.assertEqual(paused[self.tasks[6]]["status"], "ready")
        self.assertTrue(worker.tick())
        self.assertFalse(worker.tick())
        self.assertEqual(claims, self.accounts)
        self.assertTrue(self.store.state()["executor"]["enabled"])

    def test_identity_mismatch_with_current_binding_holds_account_ready_rows(self):
        first = self.store.claim_execution()
        self.store.fail_execution(first["id"], first["attempt_id"], "观察到虚构错误登录身份", error_code="identity_mismatch")
        current = self.current_tasks()
        self.assertIn("登录身份不匹配", current[self.tasks[1]]["last_error"])
        self.assertEqual(current[self.tasks[2]]["status"], "paused")
        self.assertEqual(current[self.tasks[6]]["status"], "ready")

    def test_identity_mismatch_with_obsolete_binding_is_item_local(self):
        with self.store.write() as db:
            db.execute("UPDATE tasks SET snapshot=json_set(snapshot,'$.publisher_identity.handle',?) WHERE id=?",
                       ("older-fixture-binding", self.tasks[0]))
        first = self.store.claim_execution()
        self.store.fail_execution(first["id"], first["attempt_id"], "观察到虚构过时身份", error_code="identity_mismatch")
        current = self.current_tasks()
        self.assertEqual(current[self.tasks[0]]["status"], "paused")
        self.assertEqual(current[self.tasks[1]]["status"], "ready")

    def test_global_browser_contention_unknown_identity_and_cancellation_are_item_local(self):
        for index, code in enumerate(("browser_operation_busy", "identity_unverifiable", "browser_cancelled")):
            with self.subTest(code=code):
                task = self.store.claim_execution()
                self.assertEqual(task["id"], self.tasks[index])
                self.store.fail_execution(task["id"], task["attempt_id"], "生成的单条失败", error_code=code)
                current = self.current_tasks()
                for upcoming in (*self.tasks[index + 1:3], self.tasks[6]):
                    self.assertEqual(current[upcoming]["status"], "ready")

    def test_account_forbidden_holds_waiting_account_rows_without_stopping_other_accounts(self):
        first = self.store.claim_execution()
        self.store.fail_execution(first["id"], first["attempt_id"], "生成的 HTTP 403", error_code="editor_navigation_forbidden")
        current = self.current_tasks()
        self.assertEqual(current[self.tasks[2]]["status"], "paused")
        self.assertIn("核对账号权限", current[self.tasks[2]]["last_error"])
        self.assertEqual(self.store.claim_execution()["id"], self.tasks[6])

    def test_verification_challenge_disarms_waiting_account_plans_without_replaying_submission(self):
        before = deepcopy(self.current_tasks())
        prepared, submitted = [], []
        challenged_account = self.accounts[0]

        class Publisher:
            def publish(self, snapshot, **callbacks):
                account_id = callbacks["account_id"]
                prepared.append(account_id)
                callbacks["on_stage"]("checking_identity")
                if account_id == challenged_account:
                    raise PublicationPaused("verification_required", "平台要求人工验证，请人工接管后再继续")
                callbacks["on_stage"]("submitting")
                submitted.append(account_id)
                return {"evidence": {"kind": "success_toast", "text": "发布成功"}}

        worker = self.fixture.worker(lambda plan: Publisher())
        self.assertTrue(worker.tick())
        held = self.current_tasks()
        for task_id in self.tasks[:3]:
            self.assertEqual(held[task_id]["status"], "paused")
            self.assertFalse(held[task_id]["execution_authorized"])
            self.assertEqual(held[task_id]["last_error_code"], "verification_required")
            self.assertIn("人工验证", held[task_id]["last_error"])
            self.assertRegex(held[task_id]["last_error"], r"(请|先).*(验证|核对|接管|继续)")
            self.assertEqual(held[task_id]["snapshot"], before[task_id]["snapshot"])
            self.assertEqual(held[task_id]["planned_at"], before[task_id]["planned_at"])
        for task_id in self.tasks[1:3]:
            self.assertEqual(held[task_id]["control_revision"], before[task_id]["control_revision"] + 1)
        for task_id in self.tasks[3:]:
            self.assertEqual(held[task_id], before[task_id])
        self.assertTrue(self.store.state()["executor"]["enabled"])
        with self.store.connect() as db:
            attempts = db.execute("SELECT task_id,status,submit_intent_at FROM execution_attempts").fetchall()
        self.assertEqual([tuple(attempt) for attempt in attempts], [(self.tasks[0], "stopped", None)])
        self.assertEqual(submitted, [])

        self.assertTrue(worker.tick())
        self.assertFalse(worker.tick())
        self.assertFalse(worker.tick())
        self.assertEqual(prepared, self.accounts)
        self.assertEqual(submitted, [self.accounts[1]])
        self.assertEqual(self.current_tasks()[self.tasks[6]]["status"], "recorded")
        receipts = self.store.state()["receipts"]
        self.assertEqual(len(receipts), 2)
        self.assertNotIn(self.tasks[0], [receipt["task_id"] for receipt in receipts])

    def test_rate_limit_does_not_override_an_existing_submission_fence(self):
        first = self.store.claim_execution()
        self.store.advance_execution(first["id"], first["attempt_id"], "submitting")
        self.store.fail_execution(first["id"], first["attempt_id"], "生成的 HTTP 429", error_code="editor_navigation_rate_limited")
        current = self.current_tasks()
        self.assertEqual(current[first["id"]]["status"], "unknown")
        self.assertTrue(self.store.state()["executor"]["enabled"])
        self.assertEqual(self.store.claim_execution()["id"], self.tasks[1])


if __name__ == "__main__":
    unittest.main()
