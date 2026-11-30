"""Verify queue and work history using local fixtures without posting."""

from datetime import datetime, timedelta
import json
import unittest
from uuid import uuid4

import test_publication_queue as queue_fixture


POST_ID = "7012345678901234567"
AUTHOR_UID = "fixture-public-author"
FIRST = "2026-11-20T17:15:00+08:00"
SECOND = "2026-11-20T21:15:00+08:00"
LATEST = "2026-11-20T13:30:00+00:00"
CHECKED_AT = "2026-11-20T14:01:00+00:00"


class PublicationHistoryTests(unittest.TestCase):
    def setUp(self):
        self.fixture = queue_fixture.PublicationQueueTests("runTest")
        self.fixture.setUp()
        self.addCleanup(self.fixture.doCleanups)
        self.store = self.fixture.store
        self.work = self.fixture.work("合成图文")

    def plan(self, account_id=None, **options):
        return self.store.create_plan({"work_id": self.work["id"], "expected_revision": self.work["revision"],
                                       "account_id": account_id or self.fixture.account,
                                       "idempotency_key": uuid4().hex, **options})["id"]

    def receipt(self, task_id, timestamp=FIRST, **fields):
        return self.store.save_receipt({"task_id": task_id, "submitted_at": timestamp,
                                        "idempotency_key": uuid4().hex, **fields})["id"]

    def queue_item(self, task_id):
        return next(item for item in self.fixture.get_queue("?section=completed")["items"] if item["id"] == task_id)

    def work_stats(self):
        item, = self.store.state("drafts", self.work["id"])["drafts"]
        return tuple(item[key] for key in ("latest_accepted_at", "accepted_account_count", "accepted_submission_count"))

    def test_accepted_submissions_count_by_work_and_unique_account_across_history(self):
        other = self.fixture.account_for("fixture_other_account")
        first = self.plan()
        self.receipt(first, FIRST)
        self.receipt(self.plan(), SECOND)
        last = self.plan(other)
        last_receipt = self.receipt(last, LATEST)
        # Older snapshots can preserve a different timezone offset.
        with self.store.write() as db:
            db.execute("UPDATE receipts SET content=json_set(content,'$.submitted_at',?) WHERE id=?",
                       (LATEST, last_receipt))
        cancelled = self.plan(self.fixture.account_for("fixture_cancelled_only"))
        self.store.cancel_task(cancelled, {"expected_revision": 1})
        uncertain = self.plan()
        attempt = self.fixture.claim(uncertain)
        self.store.advance_execution(uncertain, attempt, "submitting")
        self.store.fail_execution(uncertain, attempt, "提交状态未知", uncertain=True)
        self.assertEqual(self.work_stats(), (LATEST, 2, 3))
        self.assertEqual(self.fixture.get_queue("?section=completed")["items"][0]["id"], last)
        item, = self.store.state("drafts", self.work["id"])["drafts"]
        self.assertEqual(item["accepted_account_names"], ["fixture_other_account", "queue_fixture"])
        self.assertEqual(item["latest_accepted_account_name"], "fixture_other_account")

        # Queue removal and purging a historical plan preserve its accepted receipt.
        self.fixture.remove([self.queue_item(last)])
        with self.store.write() as db:
            self.store.deletions._delete_record(db, "publication-plans", first)
        self.assertEqual(self.work_stats(), (LATEST, 2, 3))
        item, = self.store.state("drafts", self.work["id"])["drafts"]
        self.assertEqual(item["accepted_account_names"], ["fixture_other_account", "queue_fixture"])

    def test_only_scheduled_completions_show_an_estimated_public_minute(self):
        current = self.store.clock()
        day = (current + timedelta(days=1)).date().isoformat()
        scheduled_at = f"{day}T17:43:00+08:00"
        scheduled = self.plan(publication={"mode": "platform_scheduled", "date": day})
        self.receipt(scheduled, FIRST, platform_publish_at=scheduled_at)
        immediate = self.plan()
        self.receipt(immediate, SECOND)
        item = self.queue_item(scheduled)
        self.assertEqual((item["accepted_at"], item["estimated_public_at"]), (FIRST, scheduled_at))
        other = self.queue_item(immediate)
        self.assertEqual((other["accepted_at"], other["estimated_public_at"]), (SECOND, None))

    def test_home_counts_evidence_dates_and_excludes_unverified_legacy_rows(self):
        self.store.clock = lambda: datetime.fromisoformat("2026-11-21T13:00:00+08:00")
        previous_night = "2026-11-20T15:59:00+00:00"
        start_today = "2026-11-20T16:00:00+00:00"
        start_tomorrow = "2026-11-21T16:00:00+00:00"
        self.receipt(self.plan(), previous_night)
        self.receipt(self.plan(), start_tomorrow)
        self.receipt(self.plan(), start_today, status="rejected")
        late_verification = self.receipt(self.plan(), previous_night)
        platform_confirmation = self.receipt(self.plan(), previous_night)
        invalid_history = self.receipt(self.plan(), start_today)
        with self.store.write() as db:
            db.execute("""UPDATE receipts SET content=json_set(content,
                '$.submission_evidence.kind','creator_center_user_confirmation',
                '$.submission_evidence.observed_at',?) WHERE id=?""", (start_today, late_verification))
            db.execute("""UPDATE receipts SET content=json_set(content,
                '$.source','platform','$.submission_evidence.observed_at',?) WHERE id=?""",
                       (start_today, platform_confirmation))
            db.execute("UPDATE receipts SET content=json_set(content,'$.status','failed') WHERE id=?", (invalid_history,))
        self.assertEqual(self.store.overview_counts()["received_today"], 2)
        self.assertEqual(self.work_stats()[2], 5)
        stored, = self.store.state("receipts", platform_confirmation)["receipts"]
        self.assertEqual((stored["accepted"], stored["accepted_at"]), (True, start_today))
        failed, = self.store.state("receipts", invalid_history)["receipts"]
        self.assertEqual((failed["accepted"], failed["accepted_at"]), (False, None))

    def test_legacy_failed_settlement_does_not_become_independent_acceptance_evidence(self):
        task = self.plan()
        attempt = self.fixture.claim(task)
        self.store.advance_execution(task, attempt, "submitting")
        receipt = self.receipt(task)
        self.store.fail_execution(task, attempt, "生成的提交响应丢失", uncertain=True)
        self.assertEqual(self.work_stats()[2], 1)
        with self.store.write() as db:
            db.execute("UPDATE execution_attempts SET status='submitted' WHERE id=?", (attempt,))
            self.store.deletions._delete_record(db, "receipts", receipt)
        self.assertEqual(self.work_stats()[2], 0)
        item, = self.fixture.get_queue("?state=verify_submission")["items"]
        self.assertEqual(item["id"], task)
        self.assertNotIn("start", item["allowed_actions"])

    def test_only_exact_checked_sync_result_proves_a_moderation_outcome(self):
        with self.store.write() as db:
            db.execute("UPDATE account_links SET content=json_set(content,'$.sec_uid',?) WHERE account_id=?",
                       (AUTHOR_UID, self.fixture.account))
        task = self.plan()
        receipt = self.receipt(task, status="rejected", url="https://www.douyin.com/note/" + POST_ID)
        item = self.queue_item(task)
        self.assertEqual(item["moderation_status"], "unknown")
        self.assertFalse(item["moderation_details_available"])
        with self.store.connect() as db:
            event = db.execute("SELECT id FROM collection_outbox WHERE receipt_id=?", (receipt,)).fetchone()["id"]
        payload = {"event_id": event, "account_sec_uid": AUTHOR_UID, "accepted_count": 1}
        proof = {"event_id": event, "status": "synced", "publication_ids": [POST_ID], "checked_at": CHECKED_AT}
        for changed_payload, changed_proof in (
                (payload, {**proof, "status": "checked"}),
                (payload, {**proof, "publication_ids": ["7012345678901234568"]}),
                ({**payload, "account_sec_uid": "another-author"}, proof),
                (payload, {**proof, "checked_at": ""}),
                (payload, {**proof, "event_id": "another-event"})):
            with self.subTest(payload=changed_payload, proof=changed_proof):
                self.save_sync_evidence(receipt, changed_payload, changed_proof)
                self.assertEqual(self.queue_item(task)["moderation_status"], "unknown")
        self.save_sync_evidence(receipt, payload, proof)
        result = self.queue_item(task)
        self.assertEqual((result["moderation_status"], result["moderation_observed_at"], result["moderation_source"]),
                         ("approved", CHECKED_AT, "collection"))
        self.assertFalse(result["moderation_details_available"])

    def test_approval_requires_a_publisher_identity_frozen_with_the_receipt(self):
        task = self.plan()
        receipt = self.receipt(task, url="https://www.douyin.com/note/" + POST_ID)
        with self.store.write() as db:
            db.execute("UPDATE account_links SET content=json_set(content,'$.sec_uid',?) WHERE account_id=?",
                       (AUTHOR_UID, self.fixture.account))
            event = db.execute("SELECT id FROM collection_outbox WHERE receipt_id=?", (receipt,)).fetchone()["id"]
        payload = {"event_id": event, "account_sec_uid": AUTHOR_UID, "accepted_count": 1}
        proof = {"event_id": event, "status": "synced", "publication_ids": [POST_ID], "checked_at": CHECKED_AT}
        self.save_sync_evidence(receipt, payload, proof)

        for identity, expected in (
            ({}, "unknown"),
            ({"nickname": "同名账号"}, "unknown"),
            ({"handle": "different_owner"}, "unknown"),
            ({"handle": "  QUEUE_FIXTURE  "}, "approved"),
            ({"handle": "former_handle", "sec_uid": AUTHOR_UID}, "approved"),
            ({"handle": "queue_fixture", "sec_uid": "different-author"}, "unknown"),
        ):
            with self.subTest(identity=identity):
                with self.store.write() as db:
                    db.execute("UPDATE receipts SET content=json_set(content,'$.snapshot.publisher_identity',json(?)) WHERE id=?",
                               (json.dumps(identity), receipt))
                item = self.queue_item(task)
                self.assertEqual(item["moderation_status"], expected)
                self.assertEqual((item["state"], item["accepted_at"]), ("completed", FIRST))

        with self.store.write() as db:
            db.execute("UPDATE receipts SET content=json_set(content,'$.snapshot.publisher_identity.sec_uid',?) WHERE id=?",
                       (AUTHOR_UID, receipt))
            db.execute("UPDATE account_links SET content=json_set(content,'$.sec_uid',?) WHERE account_id=?",
                       ("new-sync-binding", self.fixture.account))
        self.assertEqual(self.queue_item(task)["moderation_status"], "approved")
        for invalid_payload, invalid_proof in ((None, proof), (payload, []),
                                               ({**payload, "accepted_count": True}, proof),
                                               ({**payload, "accepted_count": 1.0}, proof)):
            with self.subTest(payload=invalid_payload, proof=invalid_proof):
                self.save_sync_evidence(receipt, invalid_payload, invalid_proof)
                self.assertEqual(self.queue_item(task)["moderation_status"], "unknown")
        with self.store.write() as db:
            db.execute("UPDATE collection_outbox SET remote='{' WHERE receipt_id=?", (receipt,))
        self.assertEqual(self.queue_item(task)["moderation_status"], "unknown")

    def save_sync_evidence(self, receipt_id, payload, proof):
        with self.store.write() as db:
            db.execute("UPDATE collection_outbox SET payload=?, remote=? WHERE receipt_id=?",
                       (json.dumps(payload), json.dumps(proof), receipt_id))


if __name__ == "__main__":
    unittest.main()
