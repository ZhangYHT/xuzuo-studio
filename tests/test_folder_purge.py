"""Purge only the members of a recycled folder, keeping independent trash and publication evidence."""

import unittest
from uuid import uuid4

import test_permanent_deletion as fixtures
from workbench.errors import DomainError


class FolderPurgeTests(unittest.TestCase):
    setUp = fixtures.PermanentDeletionTests.setUp
    tearDown = fixtures.PermanentDeletionTests.tearDown
    asset_file = fixtures.PermanentDeletionTests.asset_file
    plan = fixtures.PermanentDeletionTests.plan
    receipt = fixtures.PermanentDeletionTests.receipt
    command = fixtures.PermanentDeletionTests.command
    preview = fixtures.PermanentDeletionTests.preview
    recycle = fixtures.PermanentDeletionTests.recycle

    def folder(self, *path):
        with self.store.write() as db:
            return self.store.library.ensure_path(db, list(path))

    def add(self, name, folder, asset=None):
        return self.store.create_work({"title": name, "account_id": self.account, "folder_id": folder,
                                       "asset_ids": [(asset or self.asset)["id"]]})

    def recycle_folder(self, folder):
        self.store.library.command({"operation": "remove_folder", "id": folder,
                                    "expected_revision": self.store.state()["library"]["revision"], "idempotency_key": uuid4().hex})
        return next(row for row in self.store.state()["trash"]["folders"] if row["id"] == folder)

    def test_nested_purge_keeps_histories_external_copies_and_previously_recycled_records(self):
        parent = self.folder("待发")
        root = self.folder("待发", "本轮")
        nested = self.folder("待发", "本轮", "图文")
        old_root = self.folder("待发", "本轮", "图文", "先前回收")
        old_child = self.add("先前整夹回收", old_root)
        self.recycle_folder(old_root)
        old = self.add("先前单条回收", nested)
        self.recycle("works", old["id"])
        private = self.asset_file("同批共享.png")
        first = self.add("甲", root, private)
        second = self.add("乙", nested, private)
        external_file = self.asset_file("另有独立副本.png")
        external_work = self.add("与其他作品共享", nested, external_file)
        external = self.store.copy_work(external_work["id"])
        self.store.library.command({"operation": "move_works", "ids": [external["id"]], "parent_id": parent,
                                    "expected_revision": self.store.state()["library"]["revision"], "idempotency_key": uuid4().hex})
        historical_file = self.asset_file("已有发布记录.png")
        published = self.add("已有回执", nested, historical_file)
        plan = self.plan(published)
        receipt = self.receipt(plan)
        self.recycle_folder(root)

        blocked = self.preview("works", first["id"])
        self.assertFalse(blocked["can_delete"])
        self.assertEqual(blocked["blockers"][0]["target_id"], root)
        with self.assertRaises(DomainError):
            self.store.deletions.purge("works", first["id"], self.command(blocked))
        with self.assertRaises(DomainError):
            self.preview("library-folders", nested)
        preview = self.preview("library-folders", root)
        effects = preview["effects"]
        self.assertEqual((effects["delete_folders"], effects["delete_works"], effects["delete_records"]), (2, 4, 6))
        self.assertEqual((effects["retained_plans"], effects["retained_receipts"], effects["retained_files"]), (1, 1, 2))
        self.assertEqual((effects["retained_recycled_works"], effects["retained_recycled_folders"]), (1, 1))
        self.assertEqual((effects["remove_files"], effects["remove_bytes"]), (1, private["size"]))
        command = self.command(preview)
        result = self.store.deletions.purge("library-folders", root, command)
        self.assertEqual(self.store.deletions.purge("library-folders", root, command), result)
        self.assertFalse((self.directory / "media" / private["file"]).exists())
        remaining = self.store.state()
        self.assertEqual({row["id"] for row in remaining["drafts"]}, {external["id"]})
        self.assertEqual(remaining["tasks"][0]["snapshot"]["assets"][0]["id"], historical_file["id"])
        self.assertEqual(remaining["receipts"][0]["id"], receipt["id"])
        self.assertEqual(remaining["receipts"][0]["snapshot"]["library_origin"]["category_path"], ["待发","本轮","图文"])
        for asset in (historical_file, external_file):
            self.assertTrue((self.directory / "media" / asset["file"]).is_file())
        with self.store.connect() as db:
            self.assertEqual(db.execute("SELECT parent_id FROM library_folders WHERE id=?", (old_root,)).fetchone()[0], parent)
            self.assertEqual(db.execute("SELECT folder_id FROM library_placement WHERE work_id=?", (old["id"],)).fetchone()[0], parent)
            self.assertIsNone(db.execute("SELECT id FROM drafts WHERE id=?", (second["id"],)).fetchone())
        independent = remaining["trash"]["folders"][0]
        self.store.recycle("library-folders", old_root, {"expected_revision": independent["revision"]}, restore=True)
        self.store.recycle("works", old["id"], {"expected_revision": old["revision"] + 1}, restore=True)
        locations = {w["id"]: w["category_path"] for w in self.store.state()["drafts"]}
        self.assertEqual(locations[old_child["id"]], ["待发","先前回收"])
        self.assertEqual(locations[old["id"]], ["待发"])

    def test_renaming_after_preview_rolls_back_whole_batch_and_invalidates_single_token(self):
        root = self.folder("旧名称")
        owned = self.add("目录成员", root)
        loose_file = self.asset_file("独立.png")
        loose = self.add("同批独立作品", None, loose_file)
        self.recycle("works", loose["id"])
        root_row = self.recycle_folder(root)
        single = self.preview("library-folders", root)
        batch = self.store.deletions.preview_selection({"items": [
            {"resource": "works", "id": loose["id"], "expected_revision": loose["revision"] + 1},
            {"resource": "library-folders", "id": root, "expected_revision": root_row["revision"]}]})
        self.store.library.rename_recycled(root, {"name": "新名称", "expected_revision": root_row["revision"], "idempotency_key": uuid4().hex})
        with self.assertRaises(DomainError):
            self.store.deletions.purge("library-folders", root, self.command(single))
        confirm = {"confirmed": True, "preview_token": batch["preview_token"], "idempotency_key": uuid4().hex}
        with self.assertRaises(DomainError) as change:
            self.store.deletions.purge_selection(confirm)
        self.assertEqual(change.exception.code, "purge_preview_changed")
        self.assertTrue((self.directory / "media" / loose_file["file"]).exists())
        with self.store.connect() as db:
            self.assertEqual({r[0] for r in db.execute("SELECT id FROM drafts")}, {owned["id"], loose["id"]})
            self.assertEqual(db.execute("SELECT COUNT(*) FROM deletion_cleanup").fetchone()[0], 0)
        updated = self.store.deletions.preview_selection({"items": [
            {"resource": "works", "id": loose["id"], "expected_revision": loose["revision"] + 1},
            {"resource": "library-folders", "id": root, "expected_revision": root_row["revision"] + 1}]})
        confirm = {**confirm, "preview_token": updated["preview_token"]}
        removed = self.store.deletions.purge_selection(confirm)
        self.assertEqual(len(removed["items"]), 2)
        self.assertEqual(removed, self.store.deletions.purge_selection(confirm))
        self.assertFalse((self.directory / "media" / loose_file["file"]).exists())

