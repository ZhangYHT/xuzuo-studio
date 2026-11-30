"""Capture feedback retries preserve its lease, original image and observation."""

from copy import deepcopy
from datetime import datetime, timezone
import sqlite3
import unittest
from unittest.mock import Mock, patch

import test_evidence_review as evidence_fixture
from workbench.errors import DomainError
from workbench.evidence_worker import EvidenceWorker
from workbench.publisher_types import PublicationPaused
from workbench.store import now


class EvidenceOutcomeRetryTests(unittest.TestCase):
    def setUp(self):
        self.fixture = evidence_fixture.EvidenceBoundaryTests("runTest")
        self.fixture.setUp()
        self.addCleanup(self.fixture.doCleanups)
        self.store = self.fixture.store
        self.queue = self.store.captures
        self.worker = self.fixture.server.evidence_worker
        self.capture_calls = []
        self.observed_at = now()

    def job(self):
        with self.store.connect() as db:
            return self.queue._job(db, self.fixture.receipt_id)

    def available(self):
        outer = self

        class Capture:
            def capture(self, job, path):
                outer.capture_calls.append(deepcopy(job))
                path.write_bytes(evidence_fixture.PNG)
                return {"path": str(path), "platform_post_id": evidence_fixture.POST_ID,
                        "observed_at": outer.observed_at}

        self.worker.factory = lambda job: Capture()

    def unavailable(self):
        outer = self

        class Capture:
            def capture(self, job, path):
                outer.capture_calls.append(deepcopy(job))
                raise PublicationPaused("page_not_ready", "生成作品页面尚未就绪")

        self.worker.factory = lambda job: Capture()

    def assert_waiting(self):
        self.assertIsNotNone(self.worker.active_job)
        self.assertEqual(self.job()["state"], "running")
        self.assertIsNone(self.store.claim_execution())
        self.assertIsNone(self.store.claim_checkpoint_recovery())
        self.assertIsNone(self.queue.claim())

    def test_failure_feedback_write_error_keeps_ownership_and_retries_without_recapture(self):
        self.unavailable()
        fail = self.queue.fail
        attempts = 0

        def fail_once(*args, **kwargs):
            nonlocal attempts
            attempts += 1
            if attempts == 1:
                raise sqlite3.OperationalError("generated temporary feedback failure")
            return fail(*args, **kwargs)

        with patch.object(self.queue, "fail", side_effect=fail_once):
            self.assertTrue(self.worker.tick())
            self.fixture.create_work_and_start("截图反馈待保存期间的另一条生成投稿")
            self.assert_waiting()
            self.assertEqual(len(self.capture_calls), 1)
            self.assertTrue(self.worker.tick())
        self.assertEqual(len(self.capture_calls), 1)
        self.assertEqual(attempts, 2)
        self.assertEqual(self.job()["state"], "retry")
        self.assertIsNone(self.worker.active_job)
        self.assertIsNone(self.worker.last_error)
        self.assertIsNotNone(self.store.claim_execution())
        self.assertEqual(self.fixture.published, 1)

    def test_lost_failure_reply_keeps_the_original_retry_deadline_and_attempt_count(self):
        self.unavailable()
        fail = self.queue.fail
        attempts = 0

        def lose_reply(*args, **kwargs):
            nonlocal attempts
            attempts += 1
            result = fail(*args, **kwargs)
            if attempts == 1:
                raise sqlite3.OperationalError("generated response lost after failure commit")
            return result

        with patch.object(self.queue, "fail", side_effect=lose_reply):
            self.assertTrue(self.worker.tick())
            first = self.job()
            self.assertTrue(self.worker.tick())
        final = self.job()
        self.assertEqual(len(self.capture_calls), 1)
        self.assertEqual(final["next_attempt_at"], first["next_attempt_at"])
        self.assertEqual(final["attempts"], first["attempts"])
        self.assertEqual(final["state"], "retry")
        self.assertIsNone(self.worker.active_job)
        self.assertIsNone(self.worker.last_error)

    def test_success_feedback_write_error_reuses_the_saved_image_and_original_observed_time(self):
        self.available()
        complete = self.queue.complete
        calls = []

        def complete_once(*args):
            calls.append(deepcopy(args))
            if len(calls) == 1:
                raise sqlite3.OperationalError("generated completion write failure")
            return complete(*args)

        with patch.object(self.fixture.server.media, "save", wraps=self.fixture.server.media.save) as save, \
                patch.object(self.queue, "complete", side_effect=complete_once):
            self.assertTrue(self.worker.tick())
            self.fixture.create_work_and_start("截图反馈待保存期间的另一条生成投稿")
            self.assert_waiting()
            self.assertEqual(save.call_count, 1)
            self.assertEqual(self.fixture.current_receipt()["screenshots"], [])
            saved_path = self.fixture.directory / "media" / calls[0][1]["file"]
            self.assertTrue(saved_path.is_file())
            self.store.update_receipt(self.fixture.receipt_id, {"expected_revision": 1, "note": "反馈等待期间的新备注"})
            self.assertTrue(self.worker.tick())
            self.assertEqual(save.call_count, 1)
        receipt = self.fixture.current_receipt()
        self.assertEqual(len(self.capture_calls), 1)
        self.assertEqual(calls[0], calls[1])
        self.assertEqual(receipt["note"], "反馈等待期间的新备注")
        self.assertEqual(receipt["attachments_revision"], 2)
        self.assertEqual(len(receipt["screenshots"]), 1)
        expected_observed = datetime.fromisoformat(self.observed_at).astimezone(timezone.utc).isoformat(timespec="seconds")
        self.assertEqual(receipt["screenshots"][0]["capture_observed_at"], expected_observed)
        self.assertEqual(calls[1][2], self.observed_at)
        self.assertTrue(saved_path.is_file())
        self.assertEqual(self.job()["state"], "done")
        self.assertIsNone(self.worker.active_job)

    def test_lost_success_reply_does_not_delete_referenced_media_or_duplicate_attachments(self):
        self.available()
        complete = self.queue.complete
        calls = []

        def lose_reply(*args):
            calls.append(deepcopy(args))
            result = complete(*args)
            if len(calls) == 1:
                raise sqlite3.OperationalError("generated response lost after completion commit")
            return result

        with patch.object(self.fixture.server.media, "save", wraps=self.fixture.server.media.save) as save, \
                patch.object(self.queue, "complete", side_effect=lose_reply):
            self.assertTrue(self.worker.tick())
            first = self.fixture.current_receipt()
            self.assertEqual(len(first["screenshots"]), 1)
            saved_path = self.fixture.directory / "media" / first["screenshots"][0]["file"]
            self.assertTrue(saved_path.is_file(), "A committed receipt keeps its screenshot after a lost reply")
            self.assertIsNotNone(self.worker.active_job)
            self.assertTrue(self.worker.tick())
            self.assertEqual(save.call_count, 1)
        final = self.fixture.current_receipt()
        self.assertEqual(final["screenshots"], first["screenshots"])
        self.assertEqual(final["attachments_revision"], first["attachments_revision"])
        self.assertEqual(len(self.capture_calls), 1)
        self.assertEqual(calls[0], calls[1])
        self.assertTrue(saved_path.is_file())
        self.assertIsNone(self.worker.active_job)
        self.assertIsNone(self.worker.last_error)
        self.assertEqual(self.fixture.published, 1)

    def test_completed_lease_replay_cannot_register_a_different_asset(self):
        self.available()
        self.assertTrue(self.worker.tick())
        original = self.capture_calls[0]
        receipt = self.fixture.current_receipt()
        asset = receipt["screenshots"][0]
        self.queue.complete(original, asset, self.observed_at)
        with self.assertRaises(DomainError) as rejected:
            self.queue.complete(original, {**asset, "id": "a" * 32}, self.observed_at)
        self.assertEqual(rejected.exception.code, "capture_stale")
        self.assertEqual(self.fixture.current_receipt()["screenshots"], receipt["screenshots"])
        self.assertEqual(self.fixture.current_receipt()["attachments_revision"], receipt["attachments_revision"])

    def test_explicit_new_capture_lease_survives_the_old_committed_outcome_retry(self):
        self.available()
        complete = self.queue.complete
        attempts = 0

        def lose_first_reply(*args):
            nonlocal attempts
            attempts += 1
            result = complete(*args)
            if attempts == 1:
                raise sqlite3.OperationalError("generated committed response lost before an explicit new capture")
            return result

        with patch.object(self.queue, "complete", side_effect=lose_first_reply):
            self.assertTrue(self.worker.tick())
            first = self.fixture.current_receipt()
            saved_path = self.fixture.directory / "media" / first["screenshots"][0]["file"]
            self.queue.schedule(self.fixture.receipt_id)
            replacement = self.queue.claim()
            self.assertIsNotNone(replacement)
            self.assertTrue(self.worker.tick())
        self.assertEqual(len(self.capture_calls), 1)
        self.assertTrue(saved_path.is_file())
        self.assertEqual(self.fixture.current_receipt()["screenshots"], first["screenshots"])
        self.assertEqual(self.fixture.current_receipt()["attachments_revision"], first["attachments_revision"])
        self.assertEqual(self.job()["state"], "running")
        self.assertEqual(self.job()["lease_id"], replacement["lease_id"])
        self.assertIsNone(self.worker.active_job)
        self.assertIsNone(self.worker.last_error)

    def test_stop_preserves_pending_feedback_and_live_owner_until_dead_owner_recovery(self):
        self.unavailable()
        with patch.object(self.queue, "fail", side_effect=sqlite3.OperationalError("generated feedback database outage")):
            self.assertTrue(self.worker.tick())
        lease = self.job()["lease_id"]
        self.worker.stop()
        self.assertFalse(self.worker.tick())
        self.assertEqual(self.queue.recover(), [])
        self.assertEqual(self.job()["lease_id"], lease)
        replacement = EvidenceWorker(self.store, Mock(), self.fixture.server.media,
                                     capture_factory=lambda job: self.fail("A live original owner keeps its lease"))
        self.assertFalse(replacement.tick())
        with patch.object(self.queue, "process_alive", return_value=False):
            self.assertEqual(self.queue.recover(), [self.fixture.receipt_id])
        self.assertEqual(self.job()["state"], "retry")
        self.assertIsNone(self.job()["lease_id"])
        self.assertEqual(len(self.capture_calls), 1)
        self.assertTrue(self.fixture.current_receipt()["receipt_complete"])

    def test_a_successful_capture_clears_the_recovered_capture_loop_error(self):
        self.available()
        self.worker.last_error = "截图暂未补齐，回执保持已完成"
        self.assertTrue(self.worker.tick())
        self.assertEqual(self.job()["state"], "done")
        self.assertIsNone(self.worker.last_error)


if __name__ == "__main__":
    unittest.main()
