"""Observed publication outcomes persist without replaying browser operations."""

from contextlib import nullcontext
from copy import deepcopy
from datetime import datetime, timedelta
import json
from types import SimpleNamespace
import sys
import unittest
from unittest.mock import Mock, patch
from uuid import uuid4

import test_publication_checkpoints as checkpoint_fixture
from workbench.errors import DomainError
from workbench.execution import ExecutionWorker
from workbench.execution_monitor import ExecutionMonitor, PUBLICATION_BUDGET_SECONDS, WATCHDOG_POST_SUBMIT, WATCHDOG_PRE_SUBMIT
from workbench.publication import LOCAL_TIMEZONE
from workbench.publisher_types import PublicationPaused, SubmissionUncertain
from workbench.store import Store, now
from tests import driver_fixture


class ExecutionOutcomeRetryTests(unittest.TestCase):
    def setUp(self):
        self.fixture = checkpoint_fixture.PublicationCheckpointTests("runTest")
        self.fixture.setUp()
        self.addCleanup(self.fixture.doCleanups)
        self.store = self.fixture.store
        media = self.fixture.directory / "media"
        media.mkdir(exist_ok=True)
        for asset in self.fixture.assets:
            (media / asset["file"]).write_bytes(b"generated publisher fixture")
        self.browsers = Mock()
        self.browsers.execution_endpoint.return_value = None
        self.set_browser_closed(False)
        self.browsers.ensure_execution_browser.side_effect = AssertionError("No browser may be launched by outcome fixtures")
        self.plans = []
        self.publisher = Mock()

    def set_browser_closed(self, closed):
        self.browsers.execution_browser_closed.return_value = closed
        self.browsers.is_running.return_value = not closed

    def worker(self, mode="success"):
        self.publisher.reports_acceptance = mode in {"staged", "staged-cleanup-failure"}

        def factory(plan):
            self.plans.append(plan)
            return self.publisher

        def publish(snapshot, **callbacks):
            plan = self.plans[-1]
            callbacks["on_stage"]("uploading")
            attached = self.fixture.attach(plan)
            callbacks["on_preview"](b"\xff\xd8generated-frame")
            if mode == "manual":
                self.store.save_receipt({"task_id": plan["id"], "submitted_at": now()})
                raise PublicationPaused("cancelled", "生成的人工登记已接管")
            if mode == "pending":
                raise PublicationPaused("music_not_found", "生成的音乐缺失，上传仍在进行")
            self.fixture.uploaded(attached)
            if mode == "pause":
                raise PublicationPaused("music_not_found", "生成的音乐缺失")
            if mode != "unfenced":
                callbacks["on_stage"]("submitting")
            if mode == "unknown":
                raise SubmissionUncertain("生成的提交结果暂未确认")
            result = {"evidence": {"kind": "success_toast", "text": "发布成功", "observed_at": now()}}
            if mode in {"staged", "staged-cleanup-failure"}:
                result["selected_music"] = {"name": "生成曲目", "category": "卡点"}
                callbacks["on_accepted"](result)
                if mode == "staged-cleanup-failure":
                    raise OSError("生成的浏览器清理错误")
            return result

        self.publisher.publish.side_effect = publish
        return ExecutionWorker(self.store, self.browsers, publisher_factory=factory)

    def test_adapter_success_without_submit_record_requires_manual_reconciliation(self):
        plan = self.fixture.plan()
        worker = self.worker("unfenced")
        self.assertTrue(worker.tick())
        self.assertEqual(worker.monitor.state()["status"], "uncertain")
        self.assertEqual(self.fixture.task(plan["id"])["status"], "unknown")
        self.assertEqual(self.store.state()["receipts"], [])
        self.assertEqual(self.store.state()["integration"]["events"], [])
        self.assertFalse(worker.tick())
        self.assertEqual(self.publisher.publish.call_count, 1)

    def test_watchdog_keeps_live_owner_and_stops_before_submit_even_if_adapter_skips_cancel_check(self):
        task = self.fixture.plan()
        self.fixture.plan(self.fixture.new_work())
        current = 0
        worker = self.worker()
        worker.monitor = ExecutionMonitor(clock=lambda: current)

        def stalled(snapshot, **callbacks):
            nonlocal current
            callbacks["on_stage"]("uploading")
            current += PUBLICATION_BUDGET_SECONDS - 1
            self.assertFalse(callbacks["should_cancel"]())
            current += 2
            self.assertTrue(callbacks["should_cancel"]())
            self.assertEqual(worker.last_error, WATCHDOG_PRE_SUBMIT)
            self.store.recover_execution()
            self.assertIsNone(self.store.claim_execution())
            callbacks["on_stage"]("submitting")
            self.fail("The expired publisher received authorization to click")

        self.publisher.publish.side_effect = stalled
        self.assertTrue(worker.tick())
        saved = self.fixture.task(task["id"])
        self.assertEqual((saved["status"], saved["last_error_code"]), ("paused", "publication_timeout"))
        self.assertFalse(worker.monitor.state()["watchdog_message"])
        self.assertIsNone(worker.last_error)
        self.assertEqual(self.store.state()["receipts"], [])
        with self.store.connect() as db:
            self.assertIsNone(db.execute("SELECT submit_intent_at FROM execution_attempts WHERE task_id=?", (task["id"],)).fetchone()[0])

    def test_watchdog_waits_for_sent_submission_and_persists_late_acceptance_once(self):
        task = self.fixture.plan()
        current = 0
        worker = self.worker()
        worker.monitor = ExecutionMonitor(clock=lambda: current)
        self.publisher.reports_acceptance = True

        def stalled(snapshot, **callbacks):
            nonlocal current
            callbacks["on_stage"]("submitting")
            current += PUBLICATION_BUDGET_SECONDS + 1
            self.assertEqual(worker.last_error, WATCHDOG_POST_SUBMIT)
            self.assertFalse(callbacks["should_cancel"]())
            self.assertIsNone(self.store.claim_execution())
            callbacks["on_accepted"]({"evidence": {"kind": "success_toast", "text": "发布成功", "observed_at": now()}})
            raise TimeoutError("fixture cleanup after accepted submission")

        self.publisher.publish.side_effect = stalled
        self.assertTrue(worker.tick())
        self.assertFalse(worker.tick())
        self.assertEqual(self.fixture.task(task["id"])["status"], "recorded")
        self.assertEqual(len(self.store.state()["receipts"]), 1)
        self.assertEqual(self.publisher.publish.call_count, 1)
        self.assertIsNone(worker.last_error)

    def test_timeout_after_submit_without_receipt_stays_unknown(self):
        task = self.fixture.plan()
        current = 0
        worker = self.worker()
        worker.monitor = ExecutionMonitor(clock=lambda: current)
        notices = []

        def stalled(snapshot, **callbacks):
            nonlocal current
            callbacks["on_stage"]("submitting")
            current += PUBLICATION_BUDGET_SECONDS + 1
            notices.append(worker.last_error)
            raise TimeoutError("fixture lost submit reply")

        self.publisher.publish.side_effect = stalled
        self.assertTrue(worker.tick())
        self.assertFalse(worker.tick())
        self.assertEqual(self.fixture.task(task["id"])["status"], "unknown")
        self.assertEqual(notices, [WATCHDOG_POST_SUBMIT])
        self.assertEqual(self.publisher.publish.call_count, 1)
        self.assertEqual(self.store.state()["receipts"], [])

    def assert_busy(self):
        with self.store.connect() as db:
            self.assertTrue(self.store.checkpoints.has_active_operation(db))
        self.assertIsNone(self.store.claim_execution())
        self.assertIsNone(self.store.captures.claim())

    def test_success_before_commit_failure_retries_only_the_original_evidence(self):
        self.fixture.plan()
        self.fixture.plan(self.fixture.new_work())
        worker = self.worker()
        original = self.store.complete_execution
        calls = []

        def complete(*args):
            calls.append(deepcopy(args))
            if len(calls) == 1:
                raise OSError("generated database failure before commit")
            return original(*args)

        with patch.object(self.store, "complete_execution", side_effect=complete):
            self.assertTrue(worker.tick())
            attempt = worker.active_attempt
            self.assertIsNotNone(attempt)
            self.assertIsNotNone(worker._outcome)
            self.assertEqual(worker.monitor.state()["status"], "running")
            self.assertEqual(self.store.state()["receipts"], [])
            self.assert_busy()
            self.assertTrue(worker.tick())
        self.assertEqual(calls[0], calls[1])
        self.assertEqual(self.publisher.publish.call_count, 1)
        self.assertEqual(len(self.plans), 1)
        self.assertIsNone(worker.active_attempt)
        self.assertIsNone(worker._outcome)
        self.assertEqual(worker.monitor.state()["status"], "completed")
        self.assertIsNone(worker.last_error)
        self.assertEqual(len(self.store.state()["receipts"]), 1)

    def test_browser_cleanup_failure_after_acceptance_still_commits_the_receipt(self):
        plan = self.fixture.plan()
        worker = self.worker("staged-cleanup-failure")
        self.assertTrue(worker.tick())
        self.assertEqual(worker.monitor.state()["status"], "completed")
        self.assertEqual(self.fixture.task(plan["id"])["status"], "recorded")
        receipt, = self.store.state()["receipts"]
        self.assertEqual(receipt["actual_music"], {"name": "生成曲目", "category": "卡点"})
        self.assertEqual(self.publisher.publish.call_count, 1)

    def test_other_publishers_keep_the_existing_callback_signature(self):
        plan = self.fixture.plan()

        class Publisher:
            def publish(self, snapshot, *, account_id, expected_identity, platform_publish_at,
                        on_stage, on_preview, should_preview, should_cancel):
                on_stage("submitting")
                return {"evidence": {"kind": "success_toast", "text": "发布成功", "observed_at": now()}}

        worker = ExecutionWorker(self.store, self.browsers, publisher_factory=lambda _: Publisher())
        self.assertTrue(worker.tick())
        self.assertEqual(self.fixture.task(plan["id"])["status"], "recorded")
        with self.store.connect() as db:
            self.assertIsNone(self.store._observed_execution_acceptance(db, plan["id"],
                db.execute("SELECT id FROM execution_attempts WHERE task_id=?", (plan["id"],)).fetchone()[0]))

    def test_restart_recovers_staged_acceptance_once_and_keeps_the_confirmed_schedule(self):
        day = (datetime.now(LOCAL_TIMEZONE) + timedelta(days=2)).date().isoformat()
        work = self.store.create_work({"title": "生成预约作品", "account_id": self.fixture.account,
            "asset_ids": [self.fixture.assets[0]["id"]], "publication": {"mode": "platform_scheduled", "date": day}})
        first = self.fixture.plan(work)
        later = self.fixture.plan(self.fixture.new_work())
        worker = self.worker("staged")
        with patch.object(self.store, "complete_execution", side_effect=OSError("生成的回执写入前中断")):
            self.assertTrue(worker.tick())
        self.assertFalse(self.store.state()["receipts"])
        plan = self.plans[0]
        with self.store.connect() as db:
            staged = self.store._observed_execution_acceptance(db, first["id"], plan["attempt_id"])
        self.assertEqual(staged["evidence"]["text"], "发布成功")
        reopened = Store(self.fixture.directory, credentials=checkpoint_fixture.NoCredentials())
        with patch("workbench.store.process_alive", return_value=False):
            reopened.recover_execution()
            reopened.recover_execution()
        receipt, = reopened.state()["receipts"]
        self.assertEqual(receipt["task_id"], first["id"])
        self.assertEqual(receipt["account_id"], self.fixture.account)
        self.assertEqual(receipt["platform_publish_at"], plan["platform_publish_at"])
        self.assertEqual(receipt["submission_evidence"], staged["evidence"])
        self.assertEqual(len(reopened.state()["integration"]["events"]), 1)
        self.assertIsNone(reopened.claim_execution(), "Consumed original editor still needs cleanup")
        self.set_browser_closed(True)
        cleanup = ExecutionWorker(reopened, self.browsers, publisher_factory=self.publisher)
        self.assertTrue(cleanup.tick())
        self.assertEqual(reopened.claim_execution()["id"], later["id"])
        self.assertEqual(self.publisher.publish.call_count, 1)

    def test_staging_requires_a_submit_intent_and_restart_rejects_invalid_evidence(self):
        first = self.fixture.plan()
        claim = self.fixture.claim()
        attempt = claim["attempt_id"]
        result = {"evidence": {"kind": "success_toast", "text": "发布成功", "observed_at": now()}}
        with self.assertRaises(DomainError) as rejected:
            self.store.record_execution_acceptance(first["id"], attempt, result)
        self.assertEqual(rejected.exception.code, "submission_uncertain")
        self.store.advance_execution(first["id"], attempt, "submitting")
        self.store.record_execution_acceptance(first["id"], attempt, {**result, "screenshot_path": "ignored"})
        self.store.record_execution_acceptance(first["id"], attempt, result)
        with self.store.write() as db:
            rows = db.execute("SELECT content FROM changes WHERE entity='plan' AND entity_id=? AND "
                              "json_extract(content,'$.action')='observe-accepted-submission'", (first["id"],)).fetchall()
            staged, = rows
            self.assertNotIn("screenshot_path", json.loads(staged["content"])["result"])
            db.execute("""UPDATE changes SET content=json_set(content,'$.result.evidence.observed_at','invalid')
                WHERE entity='plan' AND entity_id=? AND json_extract(content,'$.action')='observe-accepted-submission'""",
                       (first["id"],))
        reopened = Store(self.fixture.directory, credentials=checkpoint_fixture.NoCredentials())
        with patch("workbench.store.process_alive", return_value=False):
            reopened.recover_execution()
        self.assertEqual(reopened.execution_feedback(first["id"])["status"], "unknown")
        self.assertFalse(reopened.state()["receipts"])
        self.assertIsNone(reopened.claim_execution())

    def test_success_after_commit_failure_is_idempotent_and_keeps_the_original_deadline(self):
        self.fixture.plan()
        worker = self.worker()
        original = self.store.complete_execution
        count = 0

        def complete(*args):
            nonlocal count
            count += 1
            result = original(*args)
            if count == 1:
                raise OSError("generated response lost after commit")
            return result

        with patch.object(self.store, "complete_execution", side_effect=complete):
            self.assertTrue(worker.tick())
            first = self.store.state()
            self.assertEqual(len(first["receipts"]), 1)
            self.assertIsNotNone(worker.active_attempt)
            self.assert_busy()
            self.assertTrue(worker.tick())
        final = self.store.state()
        self.assertEqual(self.publisher.publish.call_count, 1)
        self.assertEqual(final["receipts"][0]["id"], first["receipts"][0]["id"])
        self.assertEqual(final["executor"]["next_start_at"], first["executor"]["next_start_at"])
        self.assertEqual(len(final["integration"]["events"]), 1)
        self.assertIsNone(worker._outcome)
        self.assertIsNone(worker.last_error)

    def test_saved_outcome_preserves_a_newer_unrelated_collection_error(self):
        self.fixture.plan()
        worker = self.worker()
        original = self.store.complete_execution
        count = 0

        def complete(*args):
            nonlocal count
            count += 1
            if count == 1:
                raise OSError("generated temporary database failure")
            return original(*args)

        with patch.object(self.store, "complete_execution", side_effect=complete):
            self.assertTrue(worker.tick())
            worker.last_error = "采集通知暂未完成，记录已保留"
            self.assertTrue(worker.tick())
        self.assertEqual(worker.last_error, "采集通知暂未完成，记录已保留")
        self.assertIsNone(worker._outcome)

    def test_failure_write_failure_keeps_running_attempt_and_preview_until_saved(self):
        self.fixture.plan()
        self.fixture.plan(self.fixture.new_work())
        worker = self.worker("pause")
        original = self.store.fail_execution
        count = 0

        def fail(*args, **options):
            nonlocal count
            count += 1
            if count == 1:
                raise OSError("generated failure feedback write failure")
            return original(*args, **options)

        with patch.object(self.store, "fail_execution", side_effect=fail):
            self.assertTrue(worker.tick())
            self.assertIsNotNone(worker.active_attempt)
            self.assertEqual(worker.monitor.state()["status"], "running")
            self.assertTrue(worker.monitor.state()["preview_available"])
            self.assert_busy()
            self.assertTrue(worker.tick())
        self.assertEqual(self.publisher.publish.call_count, 1)
        self.assertIsNone(worker.active_attempt)
        self.assertEqual(worker.monitor.state()["status"], "paused")
        self.assertFalse(worker.monitor.state()["preview_available"])
        self.assertEqual(self.fixture.task(self.plans[0]["id"])["status"], "paused")

    def test_upload_pending_failure_releases_only_after_the_owned_browser_is_closed(self):
        self.fixture.plan()
        self.fixture.plan(self.fixture.new_work())
        worker = self.worker("pending")
        self.assertTrue(worker.tick())
        checkpoint = self.plans[0]["checkpoint"]
        self.assertTrue(self.fixture.row(checkpoint["id"])["upload_pending"])
        self.assertIsNotNone(worker.active_attempt)
        self.assert_busy()
        self.set_browser_closed(True)
        self.assertTrue(worker.tick())
        self.assertEqual(self.publisher.publish.call_count, 1)
        self.assertIsNone(worker.active_attempt)
        self.assertIsNone(worker._outcome)
        self.assertEqual(self.fixture.task(self.plans[0]["id"])["status"], "paused")
        self.assertIsNotNone(self.store.claim_execution())
        self.browsers.ensure_execution_browser.assert_not_called()

    def test_unknown_outcome_write_retry_after_cancel_keeps_reconciliation_without_republishing(self):
        self.fixture.plan()
        worker = self.worker("unknown")
        original = self.store.fail_execution
        count = 0

        def fail(*args, **options):
            nonlocal count
            count += 1
            if count == 1:
                raise OSError("generated uncertain feedback write failure")
            return original(*args, **options)

        with patch.object(self.store, "fail_execution", side_effect=fail):
            self.assertTrue(worker.tick())
            self.assertIsNotNone(worker._outcome)
            self.assert_busy()
            self.fixture.cancel(self.plans[0]["id"])
            self.assertTrue(worker.tick())
        self.assertEqual(self.publisher.publish.call_count, 1)
        self.assertEqual(self.fixture.task(self.plans[0]["id"])["status"], "reconciling")
        checkpoint = self.fixture.row(self.plans[0]["checkpoint"]["id"])
        self.assertEqual(checkpoint["state"], "fenced")
        self.assertIsNone(checkpoint["lease_id"])
        self.assertIsNone(self.store.claim_checkpoint_recovery())
        self.assertEqual(self.store.state()["receipts"], [])
        self.assertEqual(worker.monitor.state()["status"], "uncertain")
        self.assertIsNone(worker._outcome)

    def test_unreadable_cdp_never_becomes_a_closed_page_or_a_released_attempt(self):
        self.fixture.plan()
        worker = self.worker("pending")
        self.browsers.execution_endpoint.side_effect = ValueError("generated unreadable CDP metadata")
        self.assertTrue(worker.tick())
        checkpoint = self.plans[0]["checkpoint"]
        for _ in range(2):
            self.assertTrue(worker.tick())
        row = self.fixture.row(checkpoint["id"])
        self.assertFalse(row["page_closed"])
        self.assertTrue(row["upload_pending"])
        self.assertIsNotNone(worker.active_attempt)
        self.assertEqual(self.publisher.publish.call_count, 1)
        self.assert_busy()

    def test_unconfirmed_close_of_an_owned_target_keeps_the_pending_outcome(self):
        self.fixture.plan()
        worker = self.worker("pending")
        self.browsers.execution_endpoint.return_value = "http://127.0.0.1:43123"
        context = Mock()
        playwright = Mock()
        playwright.chromium.connect_over_cdp.return_value.contexts = [context]
        module = SimpleNamespace(sync_playwright=lambda: nullcontext(playwright))
        with patch.dict(sys.modules, {driver_fixture.SYNC_API: module}), \
                patch("workbench.publication_editor.PublicationEditor") as editor:
            editor.return_value.close_original.return_value = False
            self.assertTrue(worker.tick())
        editor.return_value.close_original.assert_called_once()
        self.assertIsNotNone(worker._outcome)
        self.assertIsNotNone(worker.active_attempt)
        self.assert_busy()

    def test_manual_receipt_revokes_the_old_lease_and_recovery_settles_its_transfer(self):
        self.fixture.plan()
        worker = self.worker("manual")
        self.assertTrue(worker.tick())
        checkpoint = self.plans[0]["checkpoint"]
        row = self.fixture.row(checkpoint["id"])
        self.assertEqual(row["state"], "consumed")
        self.assertIsNone(row["lease_id"])
        self.assertTrue(row["upload_pending"])
        self.assertEqual(len(self.store.state()["receipts"]), 1)
        with self.store.connect() as db:
            attempt = db.execute("SELECT status,submit_intent_at FROM execution_attempts WHERE id=?",
                                 (self.plans[0]["attempt_id"],)).fetchone()
        self.assertEqual((attempt["status"], attempt["submit_intent_at"]), ("stopped", None))
        self.assert_busy()
        self.set_browser_closed(True)
        self.assertTrue(worker.tick())
        row = self.fixture.row(checkpoint["id"])
        self.assertTrue(row["page_closed"])
        self.assertFalse(row["upload_pending"])
        self.assertIsNone(row["lease_id"])
        self.assertIsNone(worker._recovery)
        self.assertEqual(self.publisher.publish.call_count, 1)

    def orphan(self):
        self.fixture.plan()
        with patch("workbench.store.os.getpid", return_value=999999):
            attempt = self.fixture.claim()
            checkpoint = self.fixture.attach(attempt)
        with patch("workbench.store.process_alive", return_value=False):
            self.store.recover_execution()
        return attempt, checkpoint

    def exhaust_cleanup(self, worker, checkpoint_id):
        from workbench.publication_checkpoints import CLEANUP_DELAYS

        for count in range(1, len(CLEANUP_DELAYS) + 2):
            with self.store.write() as db:
                db.execute("UPDATE publication_checkpoints SET cleanup_after=NULL WHERE checkpoint_id=?", (checkpoint_id,))
            self.assertTrue(worker.tick())
            row = self.fixture.row(checkpoint_id)
            self.assertEqual(row["cleanup_failures"], count)
            if count <= len(CLEANUP_DELAYS) and CLEANUP_DELAYS[count - 1]:
                self.assertTrue(worker.tick())
                self.assertEqual(self.fixture.row(checkpoint_id)["cleanup_failures"], count)

    def other_account_plan(self):
        account = self.store.add_account({"name": "另一个断点测试账号"})
        self.store.integration.bind_account(account, {"expected_revision": 1, "handle": "fixture_other_cleanup"})
        work = self.store.create_work({"title": "其他账号稿件", "account_id": account,
                                       "asset_ids": [asset["id"] for asset in self.fixture.assets]})
        return self.fixture.plan(work)

    def test_reused_recovery_pid_rotates_cleanup_lease_without_settling_original(self):
        _, attached = self.orphan()
        old = self.store.claim_checkpoint_recovery()
        with self.store.write() as db:
            db.execute("UPDATE publication_checkpoints SET owner_started_us=1 WHERE checkpoint_id=?", (attached["id"],))
        new = self.store.claim_checkpoint_recovery(recheck_owners=True)
        self.assertNotEqual(new["lease_id"], old["lease_id"])
        self.assertEqual(new["page"], attached["page"])
        self.assertTrue(new["upload_pending"])
        with self.assertRaises(DomainError) as stale:
            self.fixture.update(old, "page_closed", {"page": old["page"]})
        self.assertEqual(stale.exception.code, "checkpoint_stale")

    def test_unreadable_orphan_exhausts_retries_keeps_upload_fence_until_original_is_gone(self):
        attempt, attached = self.orphan()
        later = self.other_account_plan()
        worker = self.worker()
        unreadable = PublicationPaused("checkpoint_page_unreadable", "fixture original unreadable")
        with patch.object(worker, "_confirm_original_closed", side_effect=unreadable) as close:
            self.exhaust_cleanup(worker, attached["id"])
            before = close.call_count
            self.assertFalse(worker.tick())
            self.assertEqual(close.call_count, before)
            self.assertTrue(all(call.args[0]["page"] == attached["page"] for call in close.call_args_list))
        held = self.fixture.row(attached["id"])
        self.assertEqual((held["page_closed"], held["upload_pending"], held["cleanup_error_code"]),
                         (0, 1, "checkpoint_page_unreadable"))
        self.assertIsNone(held["lease_id"])
        self.assertIn("专用 Chrome", self.store.execution_feedback(attempt["id"])["last_error"])
        self.assertIn("生成断点账号", worker.last_error)
        self.assertEqual([row["checkpoint_id"] for row in self.store.state()["executor"]["cleanup_attention"]], [attached["id"]])
        self.assertIsNone(self.store.claim_execution())
        self.store.configure_execution({"enabled": True})
        self.set_browser_closed(True)
        self.assertTrue(worker.tick())
        self.assertTrue(self.fixture.row(attached["id"])["page_closed"])
        self.assertEqual(self.store.claim_execution()["id"], later["id"])
        self.publisher.publish.assert_not_called()

    def test_settled_transfer_in_attention_only_holds_its_account(self):
        self.fixture.plan()
        worker = self.worker()
        self.assertTrue(worker.tick())
        checkpoint = self.plans[0]["checkpoint"]
        self.fixture.plan(self.fixture.new_work())
        other = self.other_account_plan()
        self.exhaust_cleanup(worker, checkpoint["id"])
        held = self.fixture.row(checkpoint["id"])
        self.assertEqual((held["state"], held["page_closed"], held["upload_pending"]), ("consumed", 0, 0))
        self.assertEqual(self.store.claim_execution()["id"], other["id"])
        self.assertEqual(self.publisher.publish.call_count, 1)

    def test_unreadable_active_failure_transfers_to_manual_cleanup_without_resubmission(self):
        plan = self.fixture.plan()
        worker = self.worker("pending")
        self.assertTrue(worker.tick())
        checkpoint = self.plans[0]["checkpoint"]
        with self.store.write() as db:
            db.execute("UPDATE publication_checkpoints SET cleanup_failures=0,cleanup_after=NULL WHERE checkpoint_id=?", (checkpoint["id"],))
        self.exhaust_cleanup(worker, checkpoint["id"])
        self.assertIsNone(worker._outcome)
        self.assertIsNone(worker.active_attempt)
        self.assertEqual(self.publisher.publish.call_count, 1)
        task = self.store.execution_feedback(plan["id"])
        self.assertEqual(task["status"], "paused")
        self.assertIn("专用 Chrome", task["last_error"])
        self.assertTrue(self.fixture.row(checkpoint["id"])["upload_pending"])

    def test_restart_orphan_cleanup_uses_exit_proof_without_reopening_the_browser(self):
        attempt, checkpoint = self.orphan()
        worker = self.worker()
        self.set_browser_closed(True)
        self.assertTrue(worker.tick())
        row = self.fixture.row(checkpoint["id"])
        self.assertTrue(row["page_closed"])
        self.assertFalse(row["upload_pending"])
        self.assertIsNone(row["lease_id"])
        self.assertEqual(self.fixture.task(attempt["id"])["status"], "paused")
        self.browsers.execution_browser_closed.assert_called_once_with(self.fixture.account)
        self.publisher.publish.assert_not_called()
        self.browsers.ensure_execution_browser.assert_not_called()
        self.browsers.open.assert_not_called()
        self.browsers.launch_spec.assert_not_called()

    def test_restart_orphan_unreadable_browser_keeps_its_recovery_lease(self):
        attempt, checkpoint = self.orphan()
        worker = self.worker()
        self.browsers.execution_endpoint.side_effect = ValueError("generated unavailable original browser")
        self.assertTrue(worker.tick())
        lease = self.fixture.row(checkpoint["id"])["lease_id"]
        self.assertTrue(lease)
        self.assertTrue(worker.tick())
        self.assertEqual(self.fixture.row(checkpoint["id"])["lease_id"], lease)
        self.assertFalse(self.fixture.row(checkpoint["id"])["page_closed"])
        self.assertIsNotNone(worker._recovery)
        self.publisher.publish.assert_not_called()
        self.assert_busy()
        self.browsers.execution_endpoint.side_effect = None
        self.set_browser_closed(True)
        self.assertTrue(worker.tick())
        self.assertIsNone(worker._recovery)
        self.assertIsNone(worker.last_error)

    def test_recovered_page_preserves_a_newer_unrelated_collection_error(self):
        self.orphan()
        worker = self.worker()
        self.browsers.execution_endpoint.side_effect = ValueError("generated unreadable original browser")
        self.assertTrue(worker.tick())
        self.assertIsNotNone(worker._recovery)
        self.browsers.execution_endpoint.side_effect = None
        self.set_browser_closed(True)
        worker.last_error = "采集通知暂未完成，记录已保留"
        self.assertTrue(worker.tick())
        self.assertIsNone(worker._recovery)
        self.assertEqual(worker.last_error, "采集通知暂未完成，记录已保留")

    def test_submitted_attempt_replay_cannot_borrow_an_unrelated_attempt_identity(self):
        self.fixture.plan()
        attempt = self.fixture.claim()
        self.store.advance_execution(attempt["id"], attempt["attempt_id"], "submitting")
        result = {"evidence": {"kind": "success_toast", "text": "提交成功"}}
        first = self.store.complete_execution(attempt["id"], attempt["attempt_id"], result)
        self.assertEqual(self.store.complete_execution(attempt["id"], attempt["attempt_id"], result), first)
        with self.assertRaises(DomainError) as denied:
            self.store.complete_execution(attempt["id"], uuid4().hex, result)
        self.assertEqual(denied.exception.code, "submission_uncertain")
        self.assertEqual(len(self.store.state()["receipts"]), 1)

    def test_second_submit_boundary_refuses_to_replace_the_original_intent(self):
        self.fixture.plan()
        attempt = self.fixture.claim()
        task_id, attempt_id = attempt["id"], attempt["attempt_id"]
        self.store.advance_execution(task_id, attempt_id, "submitting")
        with self.store.connect() as db:
            prior = db.execute("SELECT submit_intent_at FROM execution_attempts WHERE id=?", (attempt_id,)).fetchone()[0]
        self.assertTrue(prior)
        with self.assertRaises(DomainError) as denied:
            self.store.advance_execution(task_id, attempt_id, "submitting")
        self.assertEqual(denied.exception.code, "submission_uncertain")
        with self.store.connect() as db:
            after = db.execute("SELECT submit_intent_at FROM execution_attempts WHERE id=?", (attempt_id,)).fetchone()[0]
        self.assertEqual(after, prior)
        self.store.complete_execution(task_id, attempt_id, {"evidence": {"kind": "success_toast", "text": "提交成功"}})
        self.assertEqual(len(self.store.state()["receipts"]), 1)


if __name__ == "__main__":
    unittest.main()
