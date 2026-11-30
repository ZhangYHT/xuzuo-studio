"""Check which plans the worker can actually claim after a user retries a row."""

import unittest
from uuid import uuid4

import test_plan_batch_controls as fixtures


class ScopedRetryAdversaryTests(unittest.TestCase):
    def setUp(self):
        self.api = fixtures.PlanBatchControlsTests()
        self.api.setUp()
        self.addCleanup(self.api.tearDown)
        self.store = self.api.store

    def start_one(self, plan_id, data=None, expected=200):
        if data is None:
            data = {"expected_revision": self.api.item(plan_id)["control_revision"], "idempotency_key": uuid4().hex}
        return self.api.request(f"/api/v2/publication-plans/{plan_id}/start", data, expected)

    def start_batch(self, *plans):
        return self.api.request("/api/v2/publication-plans/batch/start", self.api.payload(plans))

    def end_before_submit(self, attempt):
        self.store.fail_execution(attempt["id"], attempt["attempt_id"], "预提交诊断停止", error_code="music_interaction_timeout")

    def stopped_queue(self):
        # Simulate old on-disk rows after a global stop, including an older
        # authorization for another account. No worker or publisher is running.
        old = self.api.plan()
        self.api.account = self.store.add_account({"name": "另一个模拟账号"})
        self.store.integration.bind_account(self.api.account, {"expected_revision": 1, "handle": "scope_test_two"})
        target = self.api.plan()
        self.api.account = self.store.add_account({"name": "第三个模拟账号"})
        self.store.integration.bind_account(self.api.account, {"expected_revision": 1, "handle": "scope_test_three"})
        newer, never_started = self.api.plan(), self.api.plan()
        self.start_batch(target)
        attempt = self.store.claim_execution()
        self.assertEqual(attempt["id"], target)
        self.store.advance_execution(target, attempt["attempt_id"], "music")
        self.store.fail_execution(target, attempt["attempt_id"], "旧版误归类音乐故障", error_code="page_changed")
        self.assertFalse(self.store.state()["executor"]["enabled"])
        with self.store.write() as db:
            db.executemany("UPDATE tasks SET execution_authorized=1 WHERE id=?", [(old,), (newer,)])
        return old, target, newer, never_started

    def test_stopped_three_queues_retry_one_even_when_another_account_was_authorized_first(self):
        old, target, newer, never_started = self.stopped_queue()
        data = {"idempotency_key": uuid4().hex, "expected_revision": self.api.item(target)["control_revision"]}
        result = self.start_one(target, data)
        self.assertEqual(self.start_one(target, data), result)
        self.start_one(target, {**data, "idempotency_key": uuid4().hex}, expected=409)
        attempt = self.store.claim_execution()
        self.assertEqual(attempt["id"], target)
        self.end_before_submit(attempt)
        self.assertIsNone(self.store.claim_execution())
        for identifier in (old, newer, never_started):
            self.assertEqual(self.api.item(identifier)["status"], "ready")
        with self.store.connect() as db:
            rows = db.execute("SELECT task_id,COUNT(*) FROM execution_attempts GROUP BY task_id").fetchall()
        self.assertEqual([tuple(row) for row in rows], [(target, 2)])

    def test_batch_start_mid_run_adds_only_its_new_selection_and_keeps_remaining_work(self):
        old, paused, newer, fresh = self.stopped_queue()
        # Pick old and paused across accounts, excluding newer despite its old authorization.
        self.assertEqual(self.start_batch(old, paused)["succeeded"], 2)
        first = self.store.claim_execution()
        self.assertEqual(first["id"], old)
        self.assertEqual(self.start_batch(fresh)["succeeded"], 1)
        self.assertIsNone(self.store.claim_execution(), "running worker must keep exclusive ownership")
        self.end_before_submit(first)
        rest = []
        for _ in range(2):
            attempt = self.store.claim_execution()
            self.assertIsNotNone(attempt)
            rest.append(attempt["id"])
            self.end_before_submit(attempt)
        self.assertCountEqual(rest, [paused, fresh])
        self.assertIsNone(self.store.claim_execution())
        self.assertEqual(self.api.item(newer)["status"], "ready")

    def test_uncertain_submission_cannot_be_retried_or_activate_older_work(self):
        old, _, _, uncertain = self.stopped_queue()
        self.start_one(uncertain)
        attempt = self.store.claim_execution()
        self.assertEqual(attempt["id"], uncertain)
        self.store.advance_execution(uncertain, attempt["attempt_id"], "submitting")
        self.store.fail_execution(uncertain, attempt["attempt_id"], "未收到确认")
        self.store.configure_execution({"enabled": False})
        self.assertEqual(self.api.item(uncertain)["status"], "unknown")
        result = self.start_batch(uncertain)
        self.assertEqual((result["succeeded"], result["failed"]), (0, 1))
        self.assertFalse(self.store.state()["executor"]["enabled"])
        self.start_one(uncertain, expected=409)
        self.assertIsNone(self.store.claim_execution())
        self.assertEqual(self.api.item(old)["status"], "ready")

    def assert_new_work_starts_alone(self, route_name):
        self.stopped_queue()
        work = self.store.create_work({"title": "新稿件", "account_id": self.api.account,
                                       "asset_ids": [self.api.asset["id"]]})
        data = {"start": True, "idempotency_key": uuid4().hex}
        if route_name == "work":
            result = self.api.request(f"/api/v2/works/{work['id']}/save-and-queue",
                                      {**data, "expected_revision": work["revision"], "changes": {"title": "编辑后新稿件"}})
            target = result["id"]
        else:
            selection = ({"id": work["id"]} if route_name == "items" else
                         {"work_id": work["id"], "account_id": self.api.account})
            result = self.api.request("/api/v2/publication-batches",
                                      {**data, route_name: [{**selection, "expected_revision": work["revision"]}]})
            target = result["items"][0]["task_id"]
        attempt = self.store.claim_execution()
        self.assertEqual(attempt["id"], target)
        self.end_before_submit(attempt)
        self.assertIsNone(self.store.claim_execution())

    def test_save_in_editor_and_start_only_new_work(self):
        self.assert_new_work_starts_alone("work")

    def test_legacy_batch_and_start_only_new_work(self):
        self.assert_new_work_starts_alone("items")

    def test_account_assignment_matrix_and_start_only_new_work(self):
        self.assert_new_work_starts_alone("targets")

    def test_saving_preview_leaves_stopped_work_dormant_until_explicit_global_resume(self):
        old, _, _, _ = self.stopped_queue()
        settings = self.api.request("/api/v2/executor", {"preview_enabled": False})
        self.assertFalse(settings["enabled"])
        self.assertIsNone(self.store.claim_execution())
        settings = self.api.request("/api/v2/executor", {"enabled": True})
        self.assertTrue(settings["enabled"])
        self.assertEqual(self.store.claim_execution()["id"], old)
