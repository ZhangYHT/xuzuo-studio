"""Live owners and recycle commands from independent stores share one database."""

import os
import unittest

import test_integration as fixtures
from workbench.errors import DomainError
from workbench.store import Store


TABLES = {"accounts": "accounts", "works": "drafts", "publication-plans": "tasks", "receipts": "receipts"}


class ActiveItemRecyclingTests(unittest.TestCase):
    def setUp(self):
        self.api = fixtures.IntegrationTests("runTest")
        self.addCleanup(self.api.doCleanups)
        self.api.setUp()
        self.addCleanup(self.api.tearDown)
        self.store = self.api.store
        self.api.connect_and_bind()
        self.other = Store(self.api.directory, credentials=self.api.credentials, bridge_transport=self.api.bridge)

    def records(self, account_id):
        plan = self.api.plan(account_id=account_id)
        receipt = self.api.manual_receipt(plan)
        return {"accounts": account_id, "works": plan["work_id"],
                "publication-plans": plan["id"], "receipts": receipt["id"]}

    def row(self, resource, identifier, *, recycled=False):
        state = self.other.state()
        items = (state["trash"] if recycled else state)[TABLES[resource]]
        return next(item for item in items if item["id"] == identifier)

    def recycle(self, resource, item, *, restore=False):
        revision = item["control_revision" if resource == "publication-plans" else "revision"]
        self.other.recycle(resource, item["id"], {"expected_revision": revision}, restore)

    def assert_blocked(self, records, code):
        for resource, identifier in records.items():
            with self.subTest(resource=resource):
                item = self.row(resource, identifier)
                self.assertNotIn("trash", item["allowed_actions"])
                self.assertTrue(item["trash_block_reason"])
                with self.assertRaises(DomainError) as blocked:
                    self.recycle(resource, item)
                self.assertEqual((blocked.exception.status, blocked.exception.code), (409, code))
                self.assertEqual(str(blocked.exception), item["trash_block_reason"])
                self.assertEqual(self.row(resource, identifier), item)

    def assert_available(self, records):
        for resource, identifier in records.items():
            item = self.row(resource, identifier)
            self.assertEqual(item["trash_block_reason"], "")
            self.assertIn("trash", item["allowed_actions"])

    def schedule_capture(self, identifier):
        self.store.update_receipt(identifier, {"expected_revision": 1, "url": "https://www.douyin.com/note/" + fixtures.POST_ID})
        self.store.captures.schedule(identifier)

    def test_receipt_capture_owns_only_related_objects_until_it_finishes(self):
        records = self.records(self.api.account_id)
        unrelated = self.records(self.store.add_account({"name": "另一个生成的账号"}))
        self.schedule_capture(records["receipts"])
        job = self.store.captures.claim()
        self.assertEqual(job["receipt_id"], records["receipts"])
        self.assert_blocked(records, "capture_running")
        self.assert_available(unrelated)
        self.store.captures.fail(job, "生成的截图任务已结束", terminal=True)
        self.assert_available(records)

    def test_collection_send_in_flight_does_not_hold_the_recycle_bin(self):
        records = self.records(self.api.account_id)
        unrelated = self.records(self.store.add_account({"name": "另一个生成的账号"}))
        with self.store.write() as db:
            db.execute("UPDATE collection_outbox SET next_attempt_at='2099' WHERE receipt_id=?", (unrelated["receipts"],))
        recycled = []

        def transport(*args):
            # The payload is snapshotted before the request and a recycled source is
            # skipped afterwards, so a send in flight must not block the recycle bin.
            self.assert_available(records)
            self.assert_available({key: value for key, value in unrelated.items() if key != "accounts"})
            self.recycle("receipts", self.row("receipts", records["receipts"]))
            recycled.append(True)
            return self.api.bridge(*args)

        self.store.integration.transport = transport
        self.assertTrue(self.store.integration.tick())
        self.assertEqual(recycled, [True])
        self.assert_available({key: value for key, value in records.items() if key != "receipts"})

    def test_remote_running_blocks_until_sync_reports_waiting_or_finished(self):
        records = self.records(self.api.account_id)
        self.assertTrue(self.store.integration.tick())
        event = self.api.outbox()[0]
        self.assert_available(records)
        self.api.bridge.poll_status = "running"
        self.api.due(event["id"])
        self.assertTrue(self.store.integration.tick())
        self.assert_blocked(records, "collection_running")
        self.api.bridge.poll_status = "pending_visibility"
        self.api.due(event["id"])
        self.assertTrue(self.store.integration.tick())
        self.assert_available(records)

    def test_recycling_before_claim_defers_capture_and_collection_until_restore(self):
        records = self.records(self.api.account_id)
        self.schedule_capture(records["receipts"])
        calls = len(self.api.bridge.calls)
        for resource, identifier in records.items():
            with self.subTest(resource=resource):
                self.recycle(resource, self.row(resource, identifier))
                self.assertFalse(self.store.integration.tick())
                self.assertIsNone(self.store.captures.claim())
                self.recycle(resource, self.row(resource, identifier, recycled=True), restore=True)
        self.assertEqual(calls, len(self.api.bridge.calls))
        self.assertTrue(self.store.integration.tick())
        self.assertEqual(self.store.captures.claim()["receipt_id"], records["receipts"])

    def test_abandoned_collection_claim_is_released_without_overriding_a_live_owner(self):
        records = self.records(self.api.account_id)
        with self.store.write() as db:
            db.execute("UPDATE collection_outbox SET sending_pid=?", (os.getpid(),))
            # Permanent deletion still respects a live claim...
            self.assertTrue(self.store.integration.active_collections(db))
        # ...but the recycle bin no longer waits for a send in flight.
        self.assert_available(records)
        with self.store.write() as db:
            db.execute("UPDATE collection_outbox SET sending_pid=-1")
            self.assertFalse(self.store.integration.active_collections(db))
        self.assert_available(records)
        self.assertTrue(self.other.integration.tick())

    def test_legacy_authorizations_cannot_publish_recycled_work_or_repeat_a_submission(self):
        self.store.configure_execution({"post_delay_min_seconds": 0, "post_delay_max_seconds": 0})
        archived, missing, recorded, uncertain, eligible = [self.api.plan() for _ in range(5)]
        for plan in (archived, missing, recorded, uncertain, eligible):
            self.store.start_plan(plan["id"], {"expected_revision": 1})
        receipt = self.api.manual_receipt(recorded)
        self.recycle("receipts", self.row("receipts", receipt["id"]))
        with self.store.write() as db:
            db.execute("UPDATE drafts SET trashed_at='legacy' WHERE id=?", (archived["work_id"],))
            db.execute("UPDATE tasks SET draft_id='missing-generated-work' WHERE id=?", (missing["id"],))
            db.execute("UPDATE tasks SET status='ready' WHERE id=?", (recorded["id"],))
            db.execute("""INSERT INTO execution_attempts(id,task_id,account_id,status,phase,owner_pid,heartbeat_at,started_at)
                VALUES('generated-attempt',?,?,'uncertain','submitting',-1,'legacy','legacy')""",
                       (uncertain["id"], self.api.account_id))
        first = self.other.claim_execution()
        self.assertEqual(first["id"], eligible["id"])
        self.other.fail_execution(first["id"], first["attempt_id"], "生成的测试已结束")
        self.assertIsNone(self.other.claim_execution())

    def test_confirming_a_receipt_during_live_publication_keeps_all_owners_visible(self):
        plan = self.api.plan()
        self.store.start_plan(plan["id"], {"expected_revision": 1})
        attempt = self.store.claim_execution()
        checkpoint = attempt["checkpoint"]
        page = {"target_id": "generated-editor", "nonce": checkpoint["page"]["nonce"]}
        self.store.checkpoint_update(checkpoint["id"], checkpoint["lease_id"], "editor_attached", {"page": page})
        self.store.checkpoint_update(checkpoint["id"], checkpoint["lease_id"], "upload_complete", {
            "media_evidence": {"kind": "image", "media_ids": ["generated-media"], "observed_at": "2026-11-01T12:00:00+08:00"}})
        self.store.advance_execution(plan["id"], attempt["attempt_id"], "submitting")
        receipt = self.api.manual_receipt(plan)
        records = {"accounts": self.api.account_id, "works": plan["work_id"],
                   "publication-plans": plan["id"], "receipts": receipt["id"]}
        self.assert_blocked(records, "execution_active")
        self.store.complete_execution(plan["id"], attempt["attempt_id"], {"evidence": {"kind": "success_toast", "text": "发布成功"}})
        # The independent cleanup worker still owns the recorded plan's editor.
        cleanup = self.store.claim_checkpoint_recovery()
        self.assert_blocked(records, "execution_active")
        self.store.checkpoint_update(cleanup["id"], cleanup["lease_id"], "page_closed", {"page": page})
        self.assert_available(records)


if __name__ == "__main__":
    unittest.main()
