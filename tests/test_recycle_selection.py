"""Exercise reversible and permanent batch actions on isolated recycled records."""

import unittest
from uuid import uuid4

import test_permanent_deletion as deletion
from workbench.errors import DomainError


class RecycleSelectionTests(unittest.TestCase):
    setUp = deletion.PermanentDeletionTests.setUp
    tearDown = deletion.PermanentDeletionTests.tearDown
    asset_file = deletion.PermanentDeletionTests.asset_file
    work = deletion.PermanentDeletionTests.work
    plan = deletion.PermanentDeletionTests.plan
    receipt = deletion.PermanentDeletionTests.receipt
    recycle = deletion.PermanentDeletionTests.recycle

    def trashed(self, resource, identifier):
        revision = self.recycle(resource, identifier)
        return {"resource": resource, "id": identifier,
                "expected_revision": revision.get("control_revision", revision.get("revision"))}

    def preview(self, items):
        return self.store.deletions.preview_selection({"items": items}, browsers=self.browsers)

    def confirm(self, preview):
        command = {"confirmed": True, "preview_token": preview["preview_token"], "idempotency_key": uuid4().hex}
        result = self.store.deletions.purge_selection(command, browsers=self.browsers)
        self.assertEqual(result, self.store.deletions.purge_selection(command, browsers=self.browsers))
        return result

    def test_restore_twenty_four_works_including_replay(self):
        items = [self.trashed("works", self.work()["id"]) for _ in range(24)]
        command = {"items": items, "idempotency_key": uuid4().hex}
        recovered = self.store.restore_selection(command)
        self.assertEqual(recovered, self.store.restore_selection(command))
        self.assertEqual(sum(item["ok"] for item in recovered["items"]), 24)
        state = self.store.state()
        self.assertEqual({row["id"] for row in state["drafts"]}, {item["id"] for item in items})
        self.assertEqual(state["tasks"], [])
        self.assertEqual(state["trash"]["drafts"], [])

    def test_restore_reports_changed_record_while_restoring_other_selected_records(self):
        first, second = [self.trashed("works", self.work()["id"]) for _ in range(2)]
        self.store.recycle("works", second["id"], second, restore=True)
        self.recycle("works", second["id"])
        result = self.store.restore_selection({"items": [first, second], "idempotency_key": uuid4().hex})
        self.assertTrue(result["items"][0]["ok"])
        self.assertEqual(result["items"][1]["code"], "revision_conflict")
        self.assertEqual([row["id"] for row in self.store.state()["trash"]["drafts"]], [second["id"]])

    def test_shared_file_is_previewed_once_and_deleted_only_on_confirmation(self):
        items = [self.trashed("works", self.work()["id"]) for _ in range(3)]
        preview = self.preview(items)
        self.assertEqual([r["effects"]["remove_files"] for r in preview["items"]], [0, 0, 1])
        path = self.directory / "media" / self.asset["file"]
        self.assertTrue(path.is_file())
        self.assertEqual(len(self.store.state()["trash"]["drafts"]), 3)
        with self.store.connect() as db:
            self.assertEqual(db.execute("SELECT COUNT(*) FROM deletion_cleanup").fetchone()[0], 0)
        result = self.confirm(preview)
        self.assertTrue(all(r["purged"] and not r["cleanup_pending"] for r in result["items"]))
        self.assertFalse(path.exists())

    def test_impact_change_rolls_back_earlier_rows_and_preserves_files(self):
        first_asset = self.asset_file("另一份虚构图片.png")
        first = self.trashed("works", self.work(first_asset)["id"])
        second = self.trashed("works", self.work()["id"])
        preview = self.preview([first, second])
        self.work()  # The selected second work now shares its file with a live work.
        with self.assertRaises(DomainError) as failure:
            self.confirm(preview)
        self.assertEqual(failure.exception.code, "purge_preview_changed")
        self.assertEqual(len(self.store.state()["trash"]["drafts"]), 2)
        self.assertTrue((self.directory / "media" / first_asset["file"]).is_file())
        with self.store.connect() as db:
            self.assertEqual(db.execute("SELECT COUNT(*) FROM deletion_cleanup").fetchone()[0], 0)
        self.assertEqual(len(self.confirm(self.preview([first, second]))["items"]), 2)
        self.assertTrue((self.directory / "media" / self.asset["file"]).is_file())

    def test_all_four_types_preview_together_and_a_blocked_account_stays_outside_confirmation(self):
        work = self.work()
        plan = self.plan(work)
        receipt = self.receipt(plan)
        items = [self.trashed("accounts", self.account), self.trashed("works", work["id"]),
                 self.trashed("publication-plans", plan["id"]), self.trashed("receipts", receipt["id"])]
        self.browsers.live.add(self.account)
        preview = self.preview(items)
        self.assertEqual(sum(r["can_delete"] for r in preview["items"]), 3)
        self.assertEqual(preview["items"][-1]["blockers"][0]["code"], "browser_open")
        self.browsers.live.clear()  # An initially excluded object never joins an earlier confirmation.
        result = self.confirm(preview)
        self.assertEqual({r["resource"] for r in result["items"]}, {"works", "publication-plans", "receipts"})
        self.assertEqual([r["id"] for r in self.store.state()["trash"]["accounts"]], [self.account])
        self.assertEqual(len(self.confirm(self.preview(items[:1]))["items"]), 1)

    def test_rejects_unconfirmed_unknown_or_repeated_selection(self):
        record = self.trashed("works", self.work()["id"])
        for selection in ([record, record], [{**record, "resource": "other"}], []):
            with self.assertRaises(DomainError):
                self.preview(selection)
        preview = self.preview([record])
        with self.assertRaises(DomainError):
            self.store.deletions.purge_selection({"preview_token": preview["preview_token"], "idempotency_key": uuid4().hex})
        self.assertEqual(len(self.store.state()["trash"]["drafts"]), 1)
