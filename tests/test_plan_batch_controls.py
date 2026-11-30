"""Verify selected plan controls through isolated HTTP and durable storage."""

from datetime import datetime, timedelta
from http.client import HTTPConnection
import json
from pathlib import Path
import sqlite3
import tempfile
import threading
import unittest
from unittest.mock import patch
from uuid import uuid4

from server import WorkbenchServer
from workbench.publication import LOCAL_TIMEZONE


class PlanBatchControlsTests(unittest.TestCase):
    def setUp(self):
        root = Path(__file__).resolve().parents[1] / "output/tests"
        root.mkdir(parents=True, exist_ok=True)
        self.temporary = tempfile.TemporaryDirectory(prefix="plan-controls-", dir=root)
        self.server = WorkbenchServer(("127.0.0.1", 0), Path(self.temporary.name),
                                     publisher_factory=lambda plan: None, start_workers=False)
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()
        self.store = self.server.store
        self.store.configure_execution({"post_delay_min_seconds": 0, "post_delay_max_seconds": 0})
        self.account = self.store.add_account({"name": "生成计划操作账号"})
        self.store.integration.bind_account(self.account, {"expected_revision": 1, "handle": "generated_plan_account"})
        self.asset = {"id": "a" * 32, "file": "a" * 32 + ".png", "name": "生成图.png", "mime": "image/png",
                      "url": "/media/" + "a" * 32 + ".png", "size": 1}
        self.store.register_assets([self.asset])

    def tearDown(self):
        self.server.shutdown()
        self.server.server_close()
        self.thread.join(timeout=5)
        self.temporary.cleanup()

    def request(self, path, data, expected=200):
        connection = HTTPConnection("127.0.0.1", self.server.server_port, timeout=10)
        try:
            connection.request("POST", path, json.dumps(data).encode("utf-8"),
                {"Content-Type": "application/json", "X-Workspace-Token": self.server.workspace_token})
            response = connection.getresponse()
            result = json.loads(response.read())
            self.assertEqual(response.status, expected, result)
            return result
        finally:
            connection.close()

    def plan(self, *, future=False, account=None):
        publication = {"mode": "platform_scheduled", "date": (datetime.now(LOCAL_TIMEZONE) + timedelta(days=1)).date().isoformat()} if future else {"mode": "immediate"}
        work = self.store.create_work({"title": "生成计划作品", "account_id": account or self.account,
                                       "asset_ids": [self.asset["id"]], "publication": publication})
        data = {"work_id": work["id"], "expected_revision": work["revision"], "idempotency_key": uuid4().hex}
        return self.store.create_plan(data)["id"]

    def item(self, identifier):
        return next(task for task in self.store.state()["tasks"] if task["id"] == identifier)

    def payload(self, identifiers, key=None):
        return {"items": [{"id": identifier, "expected_revision": self.item(identifier)["control_revision"]}
                          for identifier in identifiers], "idempotency_key": key or uuid4().hex}

    def item_batch(self, **options):
        work = self.store.create_work({"title": "生成旧接口批次作品", "account_id": self.account,
                                       "asset_ids": [self.asset["id"]]})
        return self.request("/api/v2/publication-batches", {
            "items": [{"id": work["id"], "expected_revision": work["revision"]}],
            "idempotency_key": uuid4().hex, **options})

    def test_item_batch_save_does_not_authorize_or_enable_execution(self):
        result = self.item_batch(start=False)
        self.assertEqual(result["succeeded"], 1)
        task = self.item(result["items"][0]["task_id"])
        self.assertFalse(task["execution_authorized"])
        self.assertFalse(self.store.state()["executor"]["enabled"])
        self.assertIsNone(self.store.claim_execution())

    def test_item_batch_explicit_start_authorizes_and_enables_execution(self):
        result = self.item_batch(start=True)
        self.assertEqual(result["succeeded"], 1)
        task = self.item(result["items"][0]["task_id"])
        self.assertTrue(task["execution_authorized"])
        self.assertTrue(self.store.state()["executor"]["enabled"])
        self.assertEqual(self.store.claim_execution()["id"], task["id"])

    def test_item_batch_default_start_preserves_the_existing_start_contract(self):
        result = self.item_batch()
        self.assertEqual(result["succeeded"], 1)
        task = self.item(result["items"][0]["task_id"])
        self.assertTrue(task["execution_authorized"])
        self.assertTrue(self.store.state()["executor"]["enabled"])
        self.assertEqual(self.store.claim_execution()["id"], task["id"])

    def test_item_batch_rejects_non_boolean_start_without_creating_plans(self):
        work = self.store.create_work({"title": "生成无效开始参数作品", "account_id": self.account,
                                       "asset_ids": [self.asset["id"]]})
        for invalid in (None, 0, 1, "false", [], {}):
            with self.subTest(start=invalid):
                result = self.request("/api/v2/publication-batches", {
                    "items": [{"id": work["id"], "expected_revision": work["revision"]}],
                    "start": invalid, "idempotency_key": uuid4().hex}, expected=422)
                self.assertEqual(result["field"], "start")
        state = self.store.state()
        self.assertEqual(state["tasks"], [])
        self.assertEqual(state["batches"], [])
        self.assertFalse(state["executor"]["enabled"])

    def test_batch_start_enables_once_after_all_authorizations_and_replay_cannot_restart_a_stop(self):
        identifiers = [self.plan() for _ in range(3)]
        payload = self.payload(identifiers)
        enable = self.store._enable_execution
        observations = []

        def enable_after_authorizing(db, selected_ids):
            observations.append([row[0] for row in db.execute("SELECT id FROM tasks WHERE execution_authorized=1 ORDER BY rowid")])
            self.assertEqual(selected_ids, identifiers)
            enable(db, selected_ids)

        with patch.object(self.store, "_enable_execution", side_effect=enable_after_authorizing) as mocked:
            result = self.request("/api/v2/publication-plans/batch/start", payload)
        self.assertEqual(result["succeeded"], 3)
        self.assertEqual(mocked.call_count, 1)
        self.assertEqual(observations, [identifiers])
        attempt = self.store.claim_execution()
        self.store.fail_execution(attempt["id"], attempt["attempt_id"], "生成页面结构失败", error_code="page_changed")
        self.assertFalse(self.store.state()["executor"]["enabled"])
        self.assertEqual(self.request("/api/v2/publication-plans/batch/start", payload), result)
        self.assertFalse(self.store.state()["executor"]["enabled"])
        self.assertIsNone(self.store.claim_execution())
        self.assertEqual(len(self.store.state()["receipts"]), 0)

    def test_resumed_plan_shows_current_state_and_preserves_failed_attempt_history(self):
        plan_id = self.plan()
        self.request('/api/v2/publication-plans/batch/start', self.payload([plan_id]))
        attempt_id = self.store.claim_execution()['attempt_id']
        self.store.advance_execution(plan_id, attempt_id, 'music')
        self.store.fail_execution(plan_id, attempt_id, '测试音乐故障', error_code='page_changed')
        failed = self.item(plan_id)
        self.request(f'/api/v2/publication-plans/{plan_id}/resume',
                     {'expected_revision': failed['control_revision']})
        resumed = self.item(plan_id)
        self.assertEqual(resumed['status'], 'ready')
        self.assertIsNone(resumed['phase'])
        self.assertIsNone(resumed['last_error'])
        with self.store.connect() as db:
            previous = db.execute('SELECT phase,error FROM execution_attempts WHERE id=?', (attempt_id,)).fetchone()
        self.assertEqual(tuple(previous), ('music', failed['last_error']))

    def test_batch_start_returns_partial_results_and_failed_items_are_not_authorized(self):
        ready, cancelled, stale = [self.plan() for _ in range(3)]
        self.store.cancel_task(cancelled, {"expected_revision": 1})
        payload = self.payload([ready, cancelled, stale])
        payload["items"][-1]["expected_revision"] = 0
        result = self.request("/api/v2/publication-plans/batch/start", payload)
        self.assertEqual((result["succeeded"], result["failed"]), (1, 2))
        self.assertTrue(self.item(ready)["execution_authorized"])
        self.assertFalse(self.item(cancelled)["execution_authorized"])
        self.assertFalse(self.item(stale)["execution_authorized"])
        self.assertIn("已取消", result["items"][1]["error"])
        self.assertEqual(result["items"][2]["code"], "revision_conflict")

    def test_retry_one_paused_plan_after_global_stop_leaves_every_other_account_waiting(self):
        accounts = [self.account]
        for index in (2, 3):
            account = self.store.add_account({"name": f"生成账号{index}"})
            self.store.integration.bind_account(account, {"expected_revision": 1, "handle": f"generated_acct_{index}"})
            accounts.append(account)
        chosen, same_account, other, paused = [self.plan(account=account) for account in (accounts[0], *accounts)]
        self.request("/api/v2/publication-plans/batch/start", self.payload([chosen, same_account, other, paused]))
        self.store.task_action(paused, "pause", {"expected_revision": self.item(paused)["control_revision"]})
        first = self.store.claim_execution()
        self.assertEqual(first["id"], chosen)
        self.store.advance_execution(chosen, first["attempt_id"], "music")
        self.store.fail_execution(chosen, first["attempt_id"], "生成的选曲超时", error_code="page_changed")
        self.assertFalse(self.store.state()["executor"]["enabled"])
        before = {key: self.item(key) for key in (chosen, same_account, other, paused)}
        self.assertIn("start", before[chosen]["allowed_actions"])

        start = {"expected_revision": before[chosen]["control_revision"], "idempotency_key": uuid4().hex}
        result = self.request(f"/api/v2/publication-plans/{chosen}/start", start)
        self.assertEqual(result["status"], "ready")
        self.assertEqual(self.request(f"/api/v2/publication-plans/{chosen}/start", start), result)
        retry = self.item(chosen)
        self.assertIsNone(retry["phase"])
        self.assertIsNone(retry["last_error"])
        self.assertTrue(retry["execution_authorized"])
        for key in (same_account, other, paused):
            current = self.item(key)
            self.assertFalse(current["execution_authorized"])
            self.assertEqual(current["control_revision"], before[key]["control_revision"] + 1)
            for field in ("status", "snapshot", "batch_id", "phase", "last_error"):
                self.assertEqual(current[field], before[key][field])
        second = self.store.claim_execution()
        self.assertEqual(second["id"], chosen)
        self.assertIsNone(self.store.claim_execution())
        self.store.fail_execution(chosen, second["attempt_id"], "生成的本条结束")
        self.assertIsNone(self.store.claim_execution())

    def test_restart_mixed_selection_revokes_even_previously_authorized_stale_items(self):
        a, b, stale, unselected = [self.plan() for _ in range(4)]
        self.request("/api/v2/publication-plans/batch/start", self.payload([a, b, stale, unselected]))
        self.store.configure_execution({"enabled": False})
        self.store.task_action(a, "pause", {"expected_revision": self.item(a)["control_revision"]})
        payload = self.payload([a, b, stale])
        payload["items"][-1]["expected_revision"] = 0
        result = self.request("/api/v2/publication-plans/batch/start", payload)
        self.assertEqual((result["succeeded"], result["failed"]), (2, 1))
        self.assertEqual({row["id"] for row in self.store.state()["tasks"] if row["execution_authorized"]}, {a, b})
        self.store.configure_execution({"enabled": False})
        self.assertEqual(self.request("/api/v2/publication-plans/batch/start", payload), result)
        self.assertIsNone(self.store.claim_execution())

    def test_failed_retries_do_not_wake_queue_or_change_other_grants(self):
        first, waiting = self.plan(), self.plan()
        self.request("/api/v2/publication-plans/batch/start", self.payload([first, waiting]))
        claim = self.store.claim_execution()
        self.store.advance_execution(first, claim["attempt_id"], "submitting")
        self.store.fail_execution(first, claim["attempt_id"], "生成的提交结果不明")
        self.store.configure_execution({"enabled": False})
        before = self.store.state()
        result = self.request("/api/v2/publication-plans/batch/start", self.payload([first]))
        self.assertEqual(result["succeeded"], 0)
        self.assertNotIn("start", self.item(first)["allowed_actions"])
        self.assertEqual(self.store.state()["tasks"], before["tasks"])
        self.assertFalse(self.store.state()["executor"]["enabled"])
        self.assertIsNone(self.store.claim_execution())

    def test_old_paused_state_with_submit_intent_cannot_reauthorize_the_plan(self):
        task_id = self.plan()
        self.store.start_plan(task_id, {"expected_revision": 1})
        claim = self.store.claim_execution()
        self.store.advance_execution(task_id, claim["attempt_id"], "submitting")
        self.store.fail_execution(task_id, claim["attempt_id"], "生成的回执未知")
        self.store.configure_execution({"enabled": False})
        with self.store.write() as db:
            db.execute("UPDATE tasks SET status='paused' WHERE id=?", (task_id,))
        task = self.item(task_id)
        for action in ("start", "resume"):
            self.assertNotIn(action, task["allowed_actions"])
            response = self.request(f"/api/v2/publication-plans/{task_id}/{action}",
                                    {"expected_revision": task["control_revision"]}, expected=409)
            self.assertEqual(response["code"], "state_conflict")
        self.assertIsNone(self.store.claim_execution())
        self.assertTrue(task["submit_attempted"])
        result = self.request(f"/api/v2/publication-plans/{task_id}/cancel",
                              {"expected_revision": task["control_revision"]})
        self.assertEqual(result["status"], "reconciling")
        work = next(work for work in self.store.state()["drafts"] if work["id"] == task["draft_id"])
        self.assertTrue(work["locked"])

    def test_failed_enable_transaction_rolls_back_selection_and_idempotency_result(self):
        old, selected = self.plan(), self.plan()
        self.store.start_plan(old, {"expected_revision": 1})
        self.store.configure_execution({"enabled": False})
        before = self.store.state()["tasks"]
        payload = {"expected_revision": 1, "idempotency_key": uuid4().hex}
        with self.store.write() as db:
            db.execute("""CREATE TRIGGER reject_queue_open BEFORE UPDATE ON execution_settings
                          BEGIN SELECT RAISE(ABORT, 'simulated store write failure'); END""")
        try:
            with self.assertRaises(sqlite3.IntegrityError):
                self.store.start_plan(selected, payload)
            self.assertEqual(self.store.state()["tasks"], before)
            self.assertFalse(self.store.state()["executor"]["enabled"])
        finally:
            with self.store.write() as db:
                db.execute("DROP TRIGGER reject_queue_open")
        self.store.start_plan(selected, payload)
        self.assertEqual(self.store.claim_execution()["id"], selected)

    def test_starting_new_work_from_each_entry_point_does_not_resume_a_stopped_batch(self):
        waiting = self.plan()
        for entry_point in ("items", "targets", "save-and-queue"):
            with self.subTest(entry_point=entry_point):
                self.store.start_plan(waiting, {"expected_revision": self.item(waiting)["control_revision"]})
                self.store.configure_execution({"enabled": False})
                work = self.store.create_work({"title": "生成作品", "account_id": self.account,
                                               "asset_ids": [self.asset["id"]]})
                data = {"start": True, "idempotency_key": uuid4().hex}
                if entry_point == "save-and-queue":
                    path = f"/api/v2/works/{work['id']}/save-and-queue"
                    data.update(expected_revision=work["revision"], changes={"title": "生成已保存作品"})
                    identifier = self.request(path, data)["id"]
                else:
                    item = {"expected_revision": work["revision"]}
                    if entry_point == "targets":
                        item.update(work_id=work["id"], account_id=self.account)
                    else:
                        item["id"] = work["id"]
                    data[entry_point] = [item]
                    path = "/api/v2/publication-batches"
                    identifier = self.request(path, data)["items"][0]["task_id"]
                self.assertFalse(self.item(waiting)["execution_authorized"])
                claim = self.store.claim_execution()
                self.assertEqual(claim["id"], identifier)
                self.store.fail_execution(identifier, claim["attempt_id"], "生成的轮次停止")
                self.store.configure_execution({"enabled": False})
                self.request(path, data)
                self.assertFalse(self.store.state()["executor"]["enabled"])

    def test_all_failed_new_batch_keeps_queue_stopped_and_existing_plans_intact(self):
        waiting = self.plan()
        self.store.start_plan(waiting, {"expected_revision": 1})
        self.store.configure_execution({"enabled": False})
        before = self.store.state()
        work_id = self.item(waiting)["draft_id"]
        for selection in ({"items": [{"id": work_id, "expected_revision": 1}]},
                          {"targets": [{"work_id": work_id, "account_id": self.account, "expected_revision": 1}]}):
            result = self.request("/api/v2/publication-batches", {
                **selection, "start": True, "idempotency_key": uuid4().hex})
            self.assertEqual((result["succeeded"], result["failed"]), (0, 1))
            after = self.store.state()
            for field in ("tasks", "executor"):
                self.assertEqual(after[field], before[field])
            progress = self.store.batch_progress(result["batch_id"])
            self.assertEqual([item["status"] for item in progress["items"]], ["not_created"])

    def test_retry_while_running_keeps_previous_explicit_selections(self):
        waiting, paused = self.plan(), self.plan()
        self.request("/api/v2/publication-plans/batch/start", self.payload([waiting]))
        self.store.task_action(paused, "pause", {"expected_revision": 1})
        before = self.item(waiting)
        self.request(f"/api/v2/publication-plans/{paused}/start", {"expected_revision": 2})
        self.assertEqual(self.item(waiting), before)
        self.assertEqual(self.store.claim_execution()["id"], waiting)

    def test_retired_batch_clear_preserves_authorization_paused_error_and_snapshots(self):
        ready, paused, expired = [self.plan(future=True) for _ in range(3)]
        with self.store.write() as db:
            db.execute("UPDATE tasks SET execution_authorized=1,phase='filling',last_error='生成旧错误'")
            db.execute("UPDATE tasks SET status='paused' WHERE id=?", (paused,))
            db.execute("UPDATE tasks SET status='expired' WHERE id=?", (expired,))
            before = [dict(row) for row in db.execute("SELECT * FROM tasks ORDER BY id")]
        result = self.request("/api/v2/publication-plans/batch/clear-schedule",
                              self.payload([ready, paused, expired]), expected=410)
        self.assertEqual(result["code"], "local_schedule_removed")
        with self.store.connect() as db:
            self.assertEqual([dict(row) for row in db.execute("SELECT * FROM tasks ORDER BY id")], before)
            self.assertEqual(db.execute("SELECT COUNT(*) FROM changes WHERE entity='plan'").fetchone()[0], 0)

    def test_retired_controls_cannot_revive_executing_uncertain_or_terminal_states(self):
        states = ["running", "submitting", "cancelling", "unknown", "reconciling", "cancelled", "recorded"]
        identifiers = [self.plan(future=True) for _ in states]
        with self.store.write() as db:
            for identifier, status in zip(identifiers, states):
                db.execute("UPDATE tasks SET status=?,execution_authorized=1 WHERE id=?", (status, identifier))
        for identifier, status in zip(identifiers, states):
            current = self.item(identifier)
            for action in ("reschedule", "clear-schedule"):
                response = self.request(f"/api/v2/publication-plans/{identifier}/{action}",
                                        {"expected_revision": current["control_revision"]}, expected=410)
                self.assertEqual(response["code"], "local_schedule_removed")
            after = self.item(identifier)
            self.assertEqual(after["status"], status)
            self.assertEqual(after["snapshot"], current["snapshot"])
            self.assertEqual(after["control_revision"], current["control_revision"])
            self.assertNotIn("clear-schedule", after["allowed_actions"])
            self.assertNotIn("reschedule", after["allowed_actions"])

    def test_retired_selected_schedule_leaves_every_selected_and_unselected_plan_unchanged(self):
        selected, unselected, cancelled, stale = [self.plan() for _ in range(4)]
        self.store.cancel_task(cancelled, {"expected_revision": 1})
        payload = self.payload([selected, cancelled, stale])
        payload["items"][-1]["expected_revision"] = 0
        before = self.store.state()["tasks"]
        response = self.request("/api/v2/publication-plans/schedule", payload, expected=410)
        self.assertEqual(response["code"], "local_schedule_removed")
        self.assertEqual(self.store.state()["tasks"], before)
        self.assertIsNone(self.item(unselected)["planned_at"])
        self.assertFalse(self.store.state()["executor"]["enabled"])

    def test_retired_empty_or_cancelled_schedule_never_becomes_a_global_action(self):
        ready, cancelled = self.plan(), self.plan()
        self.store.cancel_task(cancelled, {"expected_revision": 1})
        for payload in (self.payload([cancelled]), {"items": [], "idempotency_key": uuid4().hex}, {}):
            response = self.request("/api/v2/publication-plans/schedule", payload, expected=410)
            self.assertEqual(response["code"], "local_schedule_removed")
        self.assertIsNone(self.item(ready)["planned_at"])
        self.assertFalse(self.item(ready)["execution_authorized"])
        self.assertEqual(self.item(cancelled)["status"], "cancelled")

    def test_legacy_schedule_and_settings_endpoints_return_the_platform_date_guidance(self):
        identifier = self.plan(future=True)
        before = self.item(identifier)
        for path in ("/api/settings", "/api/tasks/schedule", "/api/v2/publication-plans/schedule"):
            response = self.request(path, {}, expected=410)
            self.assertEqual(response["code"], "local_schedule_removed")
            self.assertIn("抖音", response["error"])
        self.assertEqual(self.item(identifier), before)


if __name__ == "__main__":
    unittest.main()
