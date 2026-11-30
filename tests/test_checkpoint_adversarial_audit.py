"""Checkpoint lifecycle audits use semantic deletion APIs and generated data."""

import unittest
from uuid import uuid4

import test_publication_checkpoints as checkpoint_fixture


class CheckpointDeletionBoundaryTests(unittest.TestCase):
    def setUp(self):
        self.fixture = checkpoint_fixture.PublicationCheckpointTests("runTest")
        self.fixture.setUp()
        self.addCleanup(self.fixture.doCleanups)
        self.store = self.fixture.store

    def retained_page(self):
        self.fixture.plan()
        attempt = self.fixture.claim()
        checkpoint = self.fixture.uploaded(self.fixture.attach(attempt))
        self.fixture.cancel(attempt["id"])
        self.fixture.stop(attempt)
        return attempt, checkpoint

    def purge(self, resource, identifier):
        table = {"works": "drafts", "accounts": "accounts", "publication-plans": "tasks"}[resource]
        revision = "control_revision" if table == "tasks" else "revision"
        with self.store.connect() as db:
            current = db.execute(f"SELECT {revision} FROM {table} WHERE id=?", (identifier,)).fetchone()[0]
        self.store.recycle(resource, identifier, {"expected_revision": current})
        preview = self.store.deletions.preview(resource, identifier)
        self.assertTrue(preview["can_delete"], preview["blockers"])
        self.store.deletions.purge(resource, identifier, {
            "confirmed": True, "expected_revision": preview["expected_revision"],
            "preview_token": preview["preview_token"], "idempotency_key": uuid4().hex})

    def test_hard_deleted_work_retires_its_page_until_recovery_confirms_close(self):
        attempt, checkpoint = self.retained_page()
        self.purge("works", self.fixture.work["id"])
        row = self.fixture.row(checkpoint["id"])
        self.assertTrue(row["retired"])
        recovery = self.store.claim_checkpoint_recovery()
        self.assertIsNotNone(recovery)
        self.assertEqual(recovery["id"], checkpoint["id"])
        self.assertEqual(recovery["page"], checkpoint["page"])
        closed = self.fixture.update(recovery, "page_closed", {"page": recovery["page"]})
        self.assertTrue(closed["retired"])
        self.assertTrue(closed["page_closed"])
        self.assertIsNone(closed["lease_id"])

    def test_hard_deleted_account_retires_each_owned_page_for_exact_cleanup(self):
        attempt, checkpoint = self.retained_page()
        self.purge("accounts", self.fixture.account)
        self.assertTrue(self.fixture.row(checkpoint["id"])["retired"])
        recovery = self.store.claim_checkpoint_recovery()
        self.assertIsNotNone(recovery)
        self.assertEqual(recovery["id"], checkpoint["id"])
        self.assertEqual(recovery["account_id"], self.fixture.account)
        closed = self.fixture.update(recovery, "page_closed", {"page": recovery["page"]})
        self.assertTrue(closed["retired"])
        self.assertTrue(closed["page_closed"])
        self.assertIsNone(closed["lease_id"])
        account = self.store.add_account({"name": "生成的另一个账号"})
        self.store.integration.bind_account(account, {"expected_revision": 1, "handle": "fixture_after_account_purge"})
        work = self.store.create_work({"title": "删除账号收尾后的新作品", "account_id": account,
                                      "asset_ids": [asset["id"] for asset in self.fixture.assets]})
        plan = self.store.create_plan({"work_id": work["id"], "expected_revision": 1,
                                       "idempotency_key": uuid4().hex})
        self.store.start_plan(plan["id"], {"expected_revision": 1})
        self.assertIsNotNone(self.store.claim_execution())

    def test_deleting_the_cancelled_plan_keeps_its_uploaded_candidate_for_a_new_plan(self):
        attempt, checkpoint = self.retained_page()
        self.purge("publication-plans", attempt["id"])
        self.fixture.plan()
        resumed = self.fixture.claim()["checkpoint"]
        self.assertEqual(resumed["id"], checkpoint["id"])
        self.assertEqual(resumed["state"], "uploaded")
        self.assertFalse(resumed["retired"])
        self.assertNotEqual(resumed["lease_id"], checkpoint["lease_id"])


if __name__ == "__main__":
    unittest.main()
