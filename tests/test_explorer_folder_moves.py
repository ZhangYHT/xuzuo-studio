"""Multi-folder arrangement is atomic, ordered and retains shared locations."""

from pathlib import Path
import tempfile
import unittest
from uuid import uuid4

from workbench.errors import DomainError
from workbench.store import Store


class ExplorerFolderMoveTests(unittest.TestCase):
    def setUp(self):
        root = Path(__file__).resolve().parents[1] / "output/tests"
        root.mkdir(parents=True, exist_ok=True)
        self.temporary = tempfile.TemporaryDirectory(prefix="explorer-folder-", dir=root)
        self.directory = Path(self.temporary.name)
        self.store = Store(self.directory)

    def tearDown(self):
        self.temporary.cleanup()

    def command(self, operation, **values):
        return self.store.library.command({"operation": operation,
            "expected_revision": self.store.state()["library"]["revision"],
            "idempotency_key": uuid4().hex, **values})

    def folder(self, name, parent_id=None):
        return self.command("create_folder", name=name, parent_id=parent_id)["id"]

    def folders(self):
        return {folder["id"]: folder for folder in self.store.state()["library"]["folders"]}

    def test_multiple_folders_move_in_requested_order_and_keep_descendant_paths(self):
        first, second, destination = self.folder("甲"), self.folder("乙"), self.folder("目标")
        child = self.folder("子目录", first)
        existing = self.folder("已有", destination)
        work = self.store.create_work({"title": "生成作品", "kind": "image", "category_path": ["甲", "子目录"]})
        result = self.command("move_folders", ids=[second, first], parent_id=destination, before_id=existing)
        self.assertEqual(result["ids"], [second, first])
        self.store = Store(self.directory)
        folders = self.folders()
        order = sorted((folder for folder in folders.values() if folder["parent_id"] == destination),
                       key=lambda folder: folder["position"])
        self.assertEqual([folder["id"] for folder in order], [second, first, existing])
        self.assertEqual(folders[child]["parent_id"], first)
        current = next(item for item in self.store.state()["drafts"] if item["id"] == work["id"])
        self.assertEqual(current["category_path"], ["目标", "甲", "子目录"])
        self.assertEqual(current["revision"], 1)

    def test_selected_parent_and_child_move_as_one_subtree(self):
        parent, other, destination = self.folder("父"), self.folder("另一"), self.folder("目标")
        child = self.folder("子", parent)
        result = self.command("move_folders", ids=[child, parent, other], parent_id=destination)
        self.assertEqual(result["ids"], [parent, other])
        folders = self.folders()
        self.assertEqual(folders[child]["parent_id"], parent)
        self.assertEqual(folders[parent]["parent_id"], destination)
        self.assertEqual(folders[other]["parent_id"], destination)

    def test_duplicate_names_from_different_parents_reject_the_entire_move(self):
        first_parent, second_parent, destination = self.folder("来源一"), self.folder("来源二"), self.folder("目标")
        first, second = self.folder("Folder", first_parent), self.folder("folder", second_parent)
        before = self.store.state()["library"]
        with self.assertRaises(DomainError) as caught:
            self.command("move_folders", ids=[first, second], parent_id=destination)
        self.assertEqual(caught.exception.code, "duplicate_folder")
        self.assertEqual(self.store.state()["library"], before)

    def test_existing_destination_collision_rejects_all_selected_folders(self):
        parent, destination = self.folder("来源"), self.folder("目标")
        first, second = self.folder("相同", parent), self.folder("另一", parent)
        self.folder("相同", destination)
        before = self.store.state()["library"]
        with self.assertRaises(DomainError):
            self.command("move_folders", ids=[second, first], parent_id=destination)
        self.assertEqual(self.store.state()["library"], before)

    def test_cycle_in_any_selected_folder_rolls_back_every_move(self):
        first, second = self.folder("甲"), self.folder("乙")
        child = self.folder("子", first)
        before = self.store.state()["library"]
        with self.assertRaises(DomainError) as caught:
            self.command("move_folders", ids=[second, first], parent_id=child)
        self.assertEqual(caught.exception.code, "folder_cycle")
        self.assertEqual(self.store.state()["library"], before)

    def test_one_locked_descendant_rejects_the_whole_folder_move(self):
        first, second, destination = self.folder("甲"), self.folder("乙"), self.folder("目标")
        account = self.store.add_account({"name": "隔离生成账号"})
        asset = {"id": "a" * 32, "file": "a" * 32 + ".png", "name": "生成.png", "mime": "image/png", "url": "/media/" + "a" * 32 + ".png"}
        self.store.register_assets([asset])
        work = self.store.create_work({"title": "生成锁定作品", "kind": "image", "category_path": ["乙"],
                                       "account_id": account, "asset_ids": [asset["id"]]})
        self.store.queue(work["id"], 1)
        before = self.store.state()["library"]
        with self.assertRaises(DomainError) as caught:
            self.command("move_folders", ids=[first, second], parent_id=destination)
        self.assertEqual(caught.exception.code, "work_locked")
        self.assertEqual(self.store.state()["library"], before)

    def test_move_replay_after_restart_uses_one_result_and_revision(self):
        first, second, destination = self.folder("甲"), self.folder("乙"), self.folder("目标")
        payload = {"operation": "move_folders", "ids": [first, second], "parent_id": destination,
                   "expected_revision": self.store.state()["library"]["revision"], "idempotency_key": uuid4().hex}
        result = self.store.library.command(payload)
        self.store = Store(self.directory)
        self.assertEqual(self.store.library.command(payload), result)
        self.assertEqual(self.store.state()["library"]["revision"], result["revision"])

    def test_folder_locations_follow_current_names_without_requiring_works(self):
        first = self.folder("旧名称")
        child = self.folder("子目录", first)
        self.command("rename_folder", id=first, name="新名称")
        with self.store.connect() as database:
            locations = self.store.library.folder_locations(database)
        self.assertEqual(locations[child]["category_path"], ["新名称", "子目录"])
        self.assertEqual(locations[child]["folder_id"], child)
        self.assertNotIn(None, locations)
        self.assertTrue(locations[child]["library_sort_key"])

    def test_invalid_folder_selection_or_before_position_is_atomic(self):
        first, second, destination = self.folder("甲"), self.folder("乙"), self.folder("目标")
        before = self.store.state()["library"]
        for identifiers in ([], [first, first], [None], "invalid", ["missing"]):
            with self.subTest(identifiers=identifiers), self.assertRaises(DomainError):
                self.command("move_folders", ids=identifiers, parent_id=destination)
            self.assertEqual(self.store.state()["library"], before)
        with self.assertRaises(DomainError):
            self.command("move_folders", ids=[first], parent_id=destination, before_id=second)
        self.assertEqual(self.store.state()["library"], before)


if __name__ == "__main__":
    unittest.main()
