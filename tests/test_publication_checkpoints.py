"""Persistent editor ownership uses generated data and never opens a browser."""

from copy import deepcopy
from pathlib import Path
import tempfile
import unittest
from unittest.mock import Mock, patch
from uuid import uuid4

from workbench.errors import DomainError
from workbench.store import Store, now


class NoCredentials:
    def get(self, target):
        return None


class PublicationCheckpointTests(unittest.TestCase):
    def setUp(self):
        root = Path(__file__).resolve().parents[1] / "output/tests"
        root.mkdir(parents=True, exist_ok=True)
        self.temporary = tempfile.TemporaryDirectory(prefix="publication-checkpoint-", dir=root)
        self.addCleanup(self.temporary.cleanup)
        self.directory = Path(self.temporary.name)
        self.store = Store(self.directory, credentials=NoCredentials())
        self.store.configure_execution({"post_delay_min_seconds": 0, "post_delay_max_seconds": 0})
        self.account = self.store.add_account({"name": "生成断点账号"})
        self.store.integration.bind_account(self.account, {"expected_revision": 1, "handle": "fixture_checkpoint"})
        self.assets = [{"id": str(index) * 32, "file": str(index) * 32 + ".png",
                        "name": f"生成图片{index}.png", "mime": "image/png"} for index in (1, 2)]
        self.store.register_assets(self.assets)
        self.work = self.new_work()

    def new_work(self):
        return self.store.create_work({"title": "生成断点作品", "account_id": self.account,
                                       "asset_ids": [asset["id"] for asset in self.assets]})

    def plan(self, work=None):
        work = work or self.work
        current = next(item for item in self.store.state()["drafts"] if item["id"] == work["id"])
        plan = self.store.create_plan({"work_id": work["id"], "expected_revision": current["revision"],
                                       "idempotency_key": uuid4().hex})
        self.store.start_plan(plan["id"], {"expected_revision": 1})
        return plan

    def claim(self):
        claim = self.store.claim_execution()
        self.assertIsNotNone(claim)
        return claim

    def update(self, checkpoint, event, data):
        return self.store.checkpoint_update(checkpoint["id"], checkpoint["lease_id"], event, data)

    def attach(self, claim, target="generated-editor-target"):
        checkpoint = claim["checkpoint"]
        page = {"target_id": target, "nonce": checkpoint["page"]["nonce"]}
        return self.update(checkpoint, "editor_attached", {"page": page})

    def uploaded(self, checkpoint):
        evidence = {"kind": checkpoint["kind"],
                    "media_ids": ["generated-media-" + asset for asset in checkpoint["asset_ids"]],
                    "observed_at": now()}
        return self.update(checkpoint, "upload_complete", {"media_evidence": evidence})

    def task(self, task_id):
        return next(item for item in self.store.state()["tasks"] if item["id"] == task_id)

    def cancel(self, task_id):
        return self.store.task_action(task_id, "cancel", {"expected_revision": self.task(task_id)["control_revision"]})

    def stop(self, claim):
        self.store.fail_execution(claim["id"], claim["attempt_id"], "生成的提交前失败")

    def row(self, checkpoint_id):
        with self.store.connect() as db:
            row = db.execute("SELECT * FROM publication_checkpoints WHERE checkpoint_id=?", (checkpoint_id,)).fetchone()
        return dict(row) if row else None

    def assert_code(self, code, callback):
        with self.assertRaises(DomainError) as rejected:
            callback()
        self.assertEqual(rejected.exception.code, code)

    def test_cancel_edit_copy_and_music_then_new_plan_reuses_same_uploaded_page(self):
        self.plan()
        first = self.claim()
        uploaded = self.uploaded(self.attach(first))
        self.cancel(first["id"])
        self.stop(first)
        self.store.update_draft(self.work["id"], {"expected_revision": 1, "body": "修改文案", "music_name": "生成新音乐"})
        self.plan()
        second = self.claim()
        candidate = second["checkpoint"]
        self.assertEqual(candidate["id"], uploaded["id"])
        self.assertEqual(candidate["page"], uploaded["page"])
        self.assertEqual(candidate["source_attempt_id"], first["attempt_id"])
        self.assertNotEqual(candidate["lease_id"], uploaded["lease_id"])
        self.assertEqual(candidate["state"], "uploaded")
        self.assertTrue(candidate["media_matches"])
        self.assertEqual(second["snapshot"]["body"], "修改文案")
        self.assert_code("checkpoint_stale", lambda: self.update(uploaded, "invalidated", {"reason": "旧回调"}))

    def test_retrying_paused_plan_reuses_uploaded_editor_with_new_attempt_lease(self):
        plan = self.plan()
        first = self.claim()
        uploaded = self.uploaded(self.attach(first))
        self.store.fail_execution(plan["id"], first["attempt_id"], "生成的音乐操作超时", error_code="page_changed")
        task = self.task(plan["id"])
        self.assertEqual(task["status"], "paused")
        self.assertIn("start", task["allowed_actions"])
        self.store.start_plan(plan["id"], {"expected_revision": task["control_revision"]})
        second = self.claim()
        candidate = second["checkpoint"]
        self.assertEqual(second["id"], first["id"])
        self.assertNotEqual(second["attempt_id"], first["attempt_id"])
        self.assertNotEqual(candidate["lease_id"], uploaded["lease_id"])
        self.assertEqual(candidate["id"], uploaded["id"])
        self.assertEqual(candidate["media_evidence"], uploaded["media_evidence"])
        self.assertEqual(candidate["state"], "uploaded")

    def test_different_works_keep_independent_candidates_in_the_same_account(self):
        self.plan()
        first = self.claim()
        uploaded = self.uploaded(self.attach(first, "first-work-target"))
        self.stop(first)
        second_work = self.new_work()
        self.plan(second_work)
        second = self.claim()
        other = self.uploaded(self.attach(second, "second-work-target"))
        self.stop(second)
        self.assertNotEqual(uploaded["id"], other["id"])
        self.assertEqual(self.row(uploaded["id"])["state"], "uploaded")
        self.assertEqual(self.row(other["id"])["state"], "uploaded")
        self.assertIsNone(self.store.claim_checkpoint_recovery())

    def test_media_reordering_retires_exact_old_page_before_generation_changes(self):
        self.plan()
        first = self.claim()
        uploaded = self.uploaded(self.attach(first))
        self.cancel(first["id"])
        self.stop(first)
        self.store.update_draft(self.work["id"], {"expected_revision": 1,
                                               "asset_order": [asset["id"] for asset in reversed(self.assets)]})
        self.plan()
        second = self.claim()
        candidate = second["checkpoint"]
        self.assertEqual(candidate["id"], uploaded["id"])
        self.assertEqual(candidate["page"], uploaded["page"])
        self.assertEqual(candidate["state"], "invalid")
        self.assertFalse(candidate["media_matches"])
        self.assert_code("checkpoint_state_conflict", lambda: self.attach(second, "unsafe-new-page"))
        fresh = self.update(candidate, "page_closed", {"page": candidate["page"]})
        self.assertNotEqual(fresh["id"], candidate["id"])
        self.assertEqual(fresh["state"], "reserved")
        self.assertEqual(fresh["asset_ids"], [asset["id"] for asset in reversed(self.assets)])
        self.assert_code("checkpoint_stale", lambda: self.update(candidate, "page_closed", {"page": candidate["page"]}))

    def test_attached_transfer_cannot_release_the_global_slot_before_settling(self):
        self.plan()
        first = self.claim()
        attached = self.attach(first)
        self.plan(self.new_work())
        self.cancel(first["id"])
        self.assert_code("checkpoint_upload_unsettled", lambda: self.stop(first))
        self.assertEqual(self.task(first["id"])["status"], "cancelling")
        self.assertIsNone(self.store.claim_execution())
        self.assertIsNone(self.store.claim_checkpoint_recovery())
        self.uploaded(attached)
        self.stop(first)
        self.assertIsNotNone(self.store.claim_execution())

    def test_page_close_after_cancel_is_terminal_for_that_generation(self):
        self.plan()
        claim = self.claim()
        attached = self.attach(claim)
        self.cancel(claim["id"])
        closed = self.update(attached, "page_closed", {"page": attached["page"]})
        self.assertEqual(closed["id"], attached["id"])
        self.assertEqual(closed["state"], "invalid")
        self.assertTrue(closed["page_closed"])
        self.assert_code("checkpoint_state_conflict", lambda: self.uploaded(attached))
        self.stop(claim)

    def test_submit_fence_and_intent_commit_or_rollback_together(self):
        self.plan()
        claim = self.claim()
        attached = self.attach(claim)
        self.assert_code("checkpoint_upload_unsettled", lambda: self.store.advance_execution(claim["id"], claim["attempt_id"], "submitting"))
        self.assertEqual(self.task(claim["id"])["phase"], "checking_identity")
        with self.store.connect() as db:
            self.assertIsNone(db.execute("SELECT submit_intent_at FROM execution_attempts WHERE id=?", (claim["attempt_id"],)).fetchone()[0])
        uploaded = self.uploaded(attached)
        fence = self.store.checkpoints.fence

        def fail_after_fence(*args):
            fence(*args)
            raise RuntimeError("generated transaction failure after checkpoint fence")

        with patch.object(self.store.checkpoints, "fence", side_effect=fail_after_fence):
            with self.assertRaises(RuntimeError):
                self.store.advance_execution(claim["id"], claim["attempt_id"], "submitting")
        self.assertEqual(self.row(uploaded["id"])["state"], "uploaded")
        self.store.advance_execution(claim["id"], claim["attempt_id"], "submitting")
        self.assertEqual(self.row(uploaded["id"])["state"], "fenced")
        self.assert_code("checkpoint_state_conflict", lambda: self.uploaded(uploaded))
        self.assert_code("checkpoint_state_conflict", lambda: self.update(uploaded, "invalidated", {"reason": "不能清除提交意图"}))

    def test_invalidated_transfer_cannot_be_revived_by_a_late_upload_callback(self):
        self.plan()
        claim = self.claim()
        attached = self.attach(claim)
        invalidated = self.update(attached, "invalidated", {"reason": "素材读回不再匹配"})
        self.assertEqual(invalidated["state"], "invalid")
        self.assertTrue(invalidated["upload_pending"])
        self.assert_code("checkpoint_state_conflict", lambda: self.uploaded(attached))
        self.assert_code("checkpoint_upload_unsettled", lambda: self.stop(claim))
        fresh = self.update(invalidated, "page_closed", {"page": invalidated["page"]})
        self.assertEqual(fresh["state"], "reserved")
        self.assertNotEqual(fresh["id"], invalidated["id"])

    def test_success_transaction_rollback_keeps_fence_without_inventing_a_receipt(self):
        self.plan()
        claim = self.claim()
        uploaded = self.uploaded(self.attach(claim))
        self.store.advance_execution(claim["id"], claim["attempt_id"], "submitting")
        consume = self.store.checkpoints.consume

        def fail_after_consume(*args):
            consume(*args)
            raise RuntimeError("generated transaction failure after consume")

        with patch.object(self.store.checkpoints, "consume", side_effect=fail_after_consume):
            with self.assertRaises(RuntimeError):
                self.store.complete_execution(claim["id"], claim["attempt_id"], {
                    "evidence": {"kind": "success_toast", "text": "发布成功"}})
        self.assertEqual(self.row(uploaded["id"])["state"], "fenced")
        self.assertEqual(self.row(uploaded["id"])["lease_id"], uploaded["lease_id"])
        self.assertEqual(self.task(claim["id"])["status"], "submitting")
        self.assertEqual(self.store.state()["receipts"], [])

    def test_store_reopen_preserves_candidate_without_extending_a_stale_lease(self):
        self.plan()
        claim = self.claim()
        uploaded = self.uploaded(self.attach(claim))
        self.cancel(claim["id"])
        self.stop(claim)
        reopened = Store(self.directory, credentials=NoCredentials())
        self.plan()
        candidate = reopened.claim_execution()["checkpoint"]
        self.assertEqual(candidate["id"], uploaded["id"])
        self.assertEqual(candidate["page"], uploaded["page"])
        self.assertEqual(candidate["media_evidence"], uploaded["media_evidence"])
        self.assertNotEqual(candidate["lease_id"], uploaded["lease_id"])
        self.assert_code("checkpoint_stale", lambda: self.update(uploaded, "upload_complete", {"media_evidence": uploaded["media_evidence"]}))

    def test_unknown_is_not_reused_until_explicit_not_submitted_resolution(self):
        self.plan()
        claim = self.claim()
        uploaded = self.uploaded(self.attach(claim))
        self.store.advance_execution(claim["id"], claim["attempt_id"], "submitting")
        self.stop(claim)
        self.assertEqual(self.task(claim["id"])["status"], "unknown")
        self.assertEqual(self.row(uploaded["id"])["state"], "fenced")
        self.assertIsNone(self.store.claim_checkpoint_recovery())
        self.cancel(claim["id"])
        current = self.task(claim["id"])
        self.store.task_action(claim["id"], "resolve-not-submitted", {
            "expected_revision": current["control_revision"], "confirmed": True, "note": "生成夹具已明确核对未提交"})
        self.plan()
        reused = self.claim()["checkpoint"]
        self.assertEqual(reused["id"], uploaded["id"])
        self.assertEqual(reused["state"], "uploaded")

    def test_success_consumes_then_only_cleanup_can_lease_its_old_page(self):
        self.plan()
        claim = self.claim()
        uploaded = self.uploaded(self.attach(claim))
        self.store.advance_execution(claim["id"], claim["attempt_id"], "submitting")
        self.store.complete_execution(claim["id"], claim["attempt_id"], {
            "evidence": {"kind": "success_toast", "text": "发布成功", "observed_at": now()}})
        self.assertEqual(self.row(uploaded["id"])["state"], "consumed")
        self.assertEqual(len(self.store.state()["receipts"]), 1)
        recovery = self.store.claim_checkpoint_recovery()
        self.assertEqual(recovery["state"], "consumed")
        self.assert_code("checkpoint_state_conflict", lambda: self.uploaded(recovery))
        closed = self.update(recovery, "page_closed", {"page": recovery["page"]})
        self.assertEqual(closed["state"], "consumed")
        self.assertIsNone(closed["lease_id"])
        self.plan()
        fresh = self.claim()["checkpoint"]
        self.assertNotEqual(fresh["id"], uploaded["id"])
        self.assertEqual(fresh["state"], "reserved")

    def test_manual_success_consumes_but_editing_old_receipt_does_not_consume_new_plan(self):
        self.plan()
        first = self.claim()
        uploaded = self.uploaded(self.attach(first))
        self.store.advance_execution(first["id"], first["attempt_id"], "submitting")
        self.update(uploaded, "page_closed", {"page": uploaded["page"]})
        self.stop(first)
        receipt = self.store.save_receipt({"task_id": first["id"], "submitted_at": now()})
        self.assertEqual(self.row(uploaded["id"])["state"], "consumed")
        self.plan()
        second = self.claim()
        newer = self.uploaded(self.attach(second, "new-intentional-post"))
        self.store.save_receipt({"task_id": first["id"], "expected_revision": receipt["revision"], "note": "修改旧回执备注"})
        self.assertEqual(self.row(newer["id"])["state"], "uploaded")
        self.assertEqual(self.row(newer["id"])["lease_attempt_id"], second["attempt_id"])

    def test_manual_success_does_not_erase_a_still_pending_background_transfer(self):
        self.plan()
        claim = self.claim()
        attached = self.attach(claim)
        self.store.save_receipt({"task_id": claim["id"], "submitted_at": now()})
        self.stop(claim)
        row = self.row(attached["id"])
        self.assertEqual(row["state"], "consumed")
        self.assertTrue(row["upload_pending"])
        self.plan(self.new_work())
        self.assertIsNone(self.store.claim_execution())
        recovery = self.store.claim_checkpoint_recovery()
        settled = self.uploaded(recovery)
        self.assertEqual(settled["state"], "consumed")
        self.assertFalse(settled["upload_pending"])
        cleanup = self.store.claim_checkpoint_recovery()
        self.update(cleanup, "page_closed", {"page": cleanup["page"]})
        self.assertIsNotNone(self.store.claim_execution())

    def test_dead_owner_transfer_is_recovered_before_other_work_can_start(self):
        self.plan()
        with patch("workbench.store.os.getpid", return_value=999999):
            claim = self.claim()
            attached = self.attach(claim)
        self.plan(self.new_work())
        with patch("workbench.store.process_alive", return_value=False):
            self.store.recover_execution()
        self.assertEqual(self.task(claim["id"])["status"], "paused")
        self.assertEqual(self.row(attached["id"])["state"], "uploading")
        self.assertIsNone(self.store.claim_execution())
        recovery = self.store.claim_checkpoint_recovery()
        self.assertEqual(recovery["id"], attached["id"])
        self.assertNotEqual(recovery["lease_id"], attached["lease_id"])
        self.assert_code("checkpoint_stale", lambda: self.update(attached, "page_closed", {"page": attached["page"]}))
        self.uploaded(recovery)
        self.assertIsNone(self.row(attached["id"])["lease_id"])
        self.assertIsNotNone(self.store.claim_execution())

    def test_capture_cannot_bypass_an_orphan_upload_or_its_recovery_lease(self):
        capture_work = self.new_work()
        capture_plan = self.store.create_plan({"work_id": capture_work["id"], "expected_revision": 1,
                                              "idempotency_key": uuid4().hex})
        receipt = self.store.save_receipt({"task_id": capture_plan["id"], "submitted_at": now(),
                                          "url": "https://www.douyin.com/note/7700000000000000001"})
        self.store.captures.schedule(receipt["id"])
        self.plan()
        with patch("workbench.store.os.getpid", return_value=999999):
            claim = self.claim()
            self.attach(claim)
        with patch("workbench.store.process_alive", return_value=False):
            self.store.recover_execution()
        self.assertIsNone(self.store.captures.claim())
        recovery = self.store.claim_checkpoint_recovery()
        self.assertIsNotNone(recovery)
        self.assertIsNone(self.store.captures.claim())
        self.uploaded(recovery)
        self.assertIsNotNone(self.store.captures.claim())

    def test_dead_owner_after_submit_keeps_fence_and_live_owner_is_untouched(self):
        self.plan()
        claim = self.claim()
        uploaded = self.uploaded(self.attach(claim))
        self.store.advance_execution(claim["id"], claim["attempt_id"], "submitting")
        self.store.recover_execution()
        self.assertEqual(self.task(claim["id"])["status"], "submitting")
        self.assertEqual(self.row(uploaded["id"])["lease_id"], uploaded["lease_id"])
        with patch("workbench.store.process_alive", return_value=False):
            self.store.recover_execution()
        self.assertEqual(self.task(claim["id"])["status"], "unknown")
        self.assertEqual(self.row(uploaded["id"])["state"], "fenced")
        self.assertIsNone(self.row(uploaded["id"])["lease_id"])
        self.assertIsNone(self.store.claim_checkpoint_recovery())

    def test_reused_live_pid_fences_submission_and_never_replays_or_replaces_original_page(self):
        self.plan()
        claim = self.claim()
        uploaded = self.uploaded(self.attach(claim))
        self.store.advance_execution(claim["id"], claim["attempt_id"], "submitting")
        with self.store.write() as db:
            db.execute("UPDATE execution_attempts SET owner_started_us=1 WHERE id=?", (claim["attempt_id"],))
            db.execute("UPDATE publication_checkpoints SET owner_started_us=1 WHERE checkpoint_id=?", (uploaded["id"],))
        self.store.recover_execution()
        self.assertEqual(self.task(claim["id"])["status"], "unknown")
        recovered = self.store.checkpoint_status(uploaded["id"])
        self.assertEqual((recovered["state"], recovered["lease_id"], recovered["page"]), ("fenced", None, uploaded["page"]))
        self.assert_code("checkpoint_stale", lambda: self.update(uploaded, "page_closed", {"page": uploaded["page"]}))
        self.assertIsNone(self.store.claim_execution())
        self.assertTrue(self.store.execution_should_cancel(claim["id"], claim["attempt_id"]))

    def test_legacy_attempt_is_orphaned_when_live_pid_was_born_after_heartbeat(self):
        self.plan()
        claim = self.claim()
        with self.store.write() as db:
            db.execute("UPDATE execution_attempts SET owner_started_us=NULL,heartbeat_at='2000-01-01T10:00:00Z' WHERE id=?",
                       (claim["attempt_id"],))
        self.store.recover_execution()
        self.assertEqual(self.task(claim["id"])["status"], "paused")
        self.assertIsNone(self.store.checkpoint_status(claim["checkpoint"]["id"])["lease_id"])

    def test_empty_worker_poll_does_not_open_a_writer(self):
        with patch.object(self.store, "write", side_effect=AssertionError("empty poll requested a writer")):
            self.assertIsNone(self.store.claim_checkpoint_recovery(recheck_owners=True))
            self.assertIsNone(self.store.claim_execution())
            self.assertEqual(self.store.captures.recover(), [])
            self.assertIsNone(self.store.captures.claim())
            self.assertFalse(self.store.integration.tick())

    def test_invalid_upload_evidence_or_arbitrary_fields_never_change_the_row(self):
        self.plan()
        claim = self.claim()
        attached = self.attach(claim)
        before = deepcopy(self.row(attached["id"]))
        invalid = [
            {"media_evidence": {"kind": "image", "media_ids": ["only-one"], "observed_at": now()}},
            {"media_evidence": {"kind": "image", "media_ids": ["https://example.test/a?key=x", "b"], "observed_at": now()}},
            {"media_evidence": {"kind": "video", "media_ids": ["a", "b"], "observed_at": now()}},
            {"media_evidence": {"kind": "image", "media_ids": ["a", "b"], "observed_at": "2026-11-01T12:00:00"}},
            {"media_evidence": {"kind": "image", "media_ids": ["a", "b"], "observed_at": now()}, "headers": {}},
        ]
        for data in invalid:
            with self.subTest(data=data):
                self.assert_code("checkpoint_invalid", lambda: self.update(attached, "upload_complete", data))
                self.assertEqual(self.row(attached["id"]), before)

    def test_same_uploaded_fact_is_idempotent_and_cannot_change_stable_media_ids(self):
        self.plan()
        claim = self.claim()
        uploaded = self.uploaded(self.attach(claim))
        before = self.row(uploaded["id"])
        self.assertEqual(self.update(uploaded, "upload_complete", {"media_evidence": uploaded["media_evidence"]}), uploaded)
        self.assertEqual(self.row(uploaded["id"]), before)
        altered = {**uploaded["media_evidence"], "media_ids": ["swapped-a", "swapped-b"]}
        self.assert_code("checkpoint_media_changed", lambda: self.update(uploaded, "upload_complete", {"media_evidence": altered}))

    def test_no_attached_editor_preserves_direct_store_and_factory_callers(self):
        self.plan()
        claim = self.claim()
        self.assertEqual(claim["checkpoint"]["state"], "reserved")
        self.stop(claim)
        self.assertIsNone(self.row(claim["checkpoint"]["id"])["lease_id"])
        self.cancel(claim["id"])
        self.plan()
        next_claim = self.claim()
        self.store.advance_execution(next_claim["id"], next_claim["attempt_id"], "submitting")
        self.store.complete_execution(next_claim["id"], next_claim["attempt_id"], {
            "evidence": {"kind": "success_toast", "text": "提交成功"}})
        self.assertEqual(self.row(next_claim["checkpoint"]["id"])["state"], "consumed")
        self.assertIsNone(self.store.claim_checkpoint_recovery())

    def test_legacy_publisher_worker_retries_lost_success_response_without_republishing(self):
        from workbench.execution import ExecutionWorker

        media = self.directory / "media"
        media.mkdir()
        for asset in self.assets:
            (media / asset["file"]).write_bytes(b"generated legacy publisher fixture")
        self.plan()
        self.plan(self.new_work())
        publisher = Mock()
        browsers = Mock()
        browsers.ensure_execution_browser.side_effect = AssertionError("A generated legacy fixture must not launch Chrome")

        def publish(snapshot, **callbacks):
            for phase in ("uploading", "filling", "music", "scheduling", "submitting"):
                callbacks["on_stage"](phase)
            return {"evidence": {"kind": "success_toast", "text": "发布成功", "observed_at": now()}}

        publisher.publish.side_effect = publish
        worker = ExecutionWorker(self.store, browsers, publisher_factory=lambda plan: publisher)
        complete = self.store.complete_execution
        saves = 0

        def complete_with_lost_reply(*args):
            nonlocal saves
            saves += 1
            result = complete(*args)
            if saves == 1:
                raise OSError("generated success reply lost after commit")
            return result

        with patch.object(self.store, "complete_execution", side_effect=complete_with_lost_reply):
            self.assertTrue(worker.tick())
            first = self.store.state()
            self.assertEqual(len(first["receipts"]), 1)
            self.assertIsNotNone(worker._outcome)
            self.assertTrue(worker.tick())
        final = self.store.state()
        self.assertEqual(publisher.publish.call_count, 1)
        self.assertEqual(saves, 2)
        self.assertIsNone(worker._outcome)
        self.assertIsNone(worker.active_attempt)
        self.assertEqual(worker.monitor.state()["status"], "completed")
        self.assertEqual(len(final["receipts"]), 1)
        self.assertEqual(first["executor"]["next_start_at"], final["executor"]["next_start_at"])
        self.assertEqual([item["status"] for item in final["tasks"]].count("ready"), 1)
        self.assertIsNone(self.store.claim_checkpoint_recovery())
        browsers.ensure_execution_browser.assert_not_called()

    def test_success_replay_does_not_consume_a_later_plan_checkpoint(self):
        self.plan()
        first = self.claim()
        result = {"evidence": {"kind": "success_toast", "text": "提交成功"}}
        self.store.advance_execution(first["id"], first["attempt_id"], "submitting")
        receipt = self.store.complete_execution(first["id"], first["attempt_id"], result)
        self.plan()
        second = self.claim()
        uploaded = self.uploaded(self.attach(second, "newer-plan-owned-target"))
        before = self.row(uploaded["id"])
        next_start = self.store.state()["executor"]["next_start_at"]
        self.assertEqual(self.store.complete_execution(first["id"], first["attempt_id"], result), receipt)
        self.assertEqual(self.row(uploaded["id"]), before)
        self.assertEqual(self.store.state()["executor"]["next_start_at"], next_start)
        self.assertEqual(len(self.store.state()["receipts"]), 1)

    def test_recovery_close_commit_with_lost_reply_exits_after_reading_its_closed_state(self):
        from workbench.execution import ExecutionWorker

        self.plan()
        with patch("workbench.store.os.getpid", return_value=999999):
            claim = self.claim()
            attached = self.attach(claim)
        with patch("workbench.store.process_alive", return_value=False):
            self.store.recover_execution()
        browsers = Mock()
        browsers.execution_endpoint.return_value = None
        browsers.execution_browser_closed.return_value = True
        factory = Mock(side_effect=AssertionError("Recovery cannot publish another work"))
        worker = ExecutionWorker(self.store, browsers, publisher_factory=factory)
        update = self.store.checkpoint_update
        writes = 0

        def close_with_lost_reply(*args):
            nonlocal writes
            writes += 1
            update(*args)
            raise OSError("generated page-close reply lost after commit")

        with patch.object(self.store, "checkpoint_update", side_effect=close_with_lost_reply):
            self.assertTrue(worker.tick())
            self.assertIsNotNone(worker._recovery)
            self.assertTrue(self.row(attached["id"])["page_closed"])
            self.assertIsNone(self.row(attached["id"])["lease_id"])
            self.assertTrue(worker.tick())
        self.assertEqual(writes, 1)
        self.assertIsNone(worker._recovery)
        self.assertIsNone(worker.last_error)
        self.assertFalse(self.row(attached["id"])["upload_pending"])
        factory.assert_not_called()
        browsers.ensure_execution_browser.assert_not_called()

    def test_resource_retirement_preserves_page_ownership_and_other_work_candidates(self):
        self.plan()
        first = self.claim()
        uploaded = self.uploaded(self.attach(first))
        self.stop(first)
        self.plan(self.new_work())
        second = self.claim()
        other = self.uploaded(self.attach(second, "other-work-target"))
        self.stop(second)
        with self.store.write() as db:
            self.assertEqual(self.store.checkpoints.retire_resource(db, "publication-plans", first["id"]), [])
            retired = self.store.checkpoints.retire_resource(db, "works", self.work["id"])
        self.assertEqual(retired[0]["page"], uploaded["page"])
        self.assertTrue(retired[0]["retired"])
        self.assertEqual(self.row(other["id"])["state"], "uploaded")
        recovery = self.store.claim_checkpoint_recovery()
        self.assertEqual(recovery["id"], uploaded["id"])
        closed = self.update(recovery, "page_closed", {"page": recovery["page"]})
        self.assertTrue(closed["retired"])
        self.assertIsNone(closed["lease_id"])
        self.assertEqual(self.row(other["id"])["state"], "uploaded")


if __name__ == "__main__":
    unittest.main()
