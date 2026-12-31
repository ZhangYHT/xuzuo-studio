"""Library hierarchy survives import, editing, retries and workspace restarts."""

from pathlib import Path
from contextlib import closing
import sqlite3
import tempfile
import unittest
from uuid import uuid4

from test_import_formats import archive
from test_import_http import png
from workbench.errors import DomainError
from workbench.media import Media
from workbench.store import Store
from workbench.workspace import SCHEMA


class LibraryOrganizationTests(unittest.TestCase):
    def setUp(self):
        root = Path(__file__).resolve().parents[1] / "output/tests"
        root.mkdir(parents=True, exist_ok=True)
        self.temporary = tempfile.TemporaryDirectory(prefix="library-", dir=root)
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

    def work(self, title="生成作品", path=None):
        return self.store.create_work({"title": title, "kind": "image", "category_path": path or []})["id"]

    def imported_work(self, title, path):
        return self.store.commit_import(uuid4().hex, [], lambda: [
            {"title": title, "kind": "image", "assets": [], "category_path": path}])["ids"][0]

    def item(self, identifier):
        return next(item for item in self.store.state()["drafts"] if item["id"] == identifier)

    def recycled(self, identifier):
        return next(root for root in self.store.state()["trash"]["folders"] if root["id"] == identifier)

    def restore(self, identifier, **overrides):
        return self.store.recycle("library-folders", identifier, {"expected_revision": self.recycled(identifier)["revision"],
                                  "idempotency_key": uuid4().hex, **overrides}, restore=True)

    def test_import_preserves_source_hierarchy_and_empty_categories_after_restart(self):
        contents = [{"title": "合成图文", "kind": "image", "assets": [], "category_path": ["包甲", "内层"]},
                    {"title": "合成视频", "kind": "video", "assets": [], "category_path": ["包乙"]}]
        result = self.store.commit_import("fixture-preview", [], lambda: contents, [["空分类", "子分类"]])
        self.store = Store(self.directory)
        self.assertEqual([self.item(identifier)["category_path"] for identifier in result["ids"]], [["包甲", "内层"], ["包乙"]])
        self.assertIn("子分类", [item["name"] for item in self.store.state()["library"]["folders"]])
        with self.store.connect() as db:
            self.assertEqual(db.execute("PRAGMA user_version").fetchone()[0], SCHEMA)

    def test_preview_commit_retry_cannot_duplicate_or_change_classification(self):
        contents = [{"title": "合成作品", "kind": "image", "assets": [], "category_path": ["保留"]}]
        first = self.store.commit_import("same-preview", [], lambda: contents, [["空目录"]])
        replay = self.store.commit_import("same-preview", [], lambda: self.fail("must replay"), [["空目录"]])
        self.assertEqual(first, replay)
        with self.assertRaises(DomainError) as caught:
            self.store.commit_import("same-preview", [], lambda: contents, [["不同目录"]])
        self.assertEqual(caught.exception.code, "idempotency_conflict")
        self.assertEqual(len(self.store.state()["drafts"]), 1)

    def test_failed_import_rolls_back_folders_works_and_placements_together(self):
        initial = self.store.state()["library"]
        contents = [{"title": "合成作品", "kind": "image", "assets": [], "category_path": ["新分类"]},
                    {"title": 42, "kind": "image", "assets": []}]
        with self.assertRaises(DomainError):
            self.store.commit_import("failure", [], lambda: contents, [["空分类"]])
        self.assertEqual(self.store.state()["library"], initial)
        self.assertEqual(self.store.state()["drafts"], [])
        with self.store.connect() as db:
            self.assertEqual(db.execute("SELECT COUNT(*) FROM library_placement").fetchone()[0], 0)

    def test_old_commit_retry_accepts_an_explicit_empty_category_list(self):
        contents = [{"title": "旧预览合成作品", "kind": "image", "assets": []}]
        first = self.store.commit_import("old-preview", [], lambda: contents)
        replay = self.store.commit_import("old-preview", [], lambda: self.fail("must replay"), [])
        self.assertEqual(replay, first)
        with self.assertRaises(DomainError):
            self.store.commit_import("old-preview", [], lambda: contents, False)

    def test_folder_move_rename_remove_updates_paths_without_changing_copy(self):
        first = self.folder("甲")
        child = self.folder("子", first)
        second = self.folder("乙")
        identifier = self.work(path=["甲", "子"])
        revision = self.item(identifier)["revision"]
        self.command("move", node_type="folder", id=child, parent_id=second)
        self.command("rename_folder", id=second, name="乙改名")
        self.assertEqual(self.item(identifier)["category_path"], ["乙改名", "子"])
        self.command("remove_folder", id=second)
        self.assertEqual(self.store.state()["drafts"], [])
        self.restore(second)
        self.assertEqual(self.item(identifier)["category_path"], ["乙改名","子"])
        self.assertEqual(self.item(identifier)["revision"], revision + 2)
        self.assertEqual(self.item(identifier)["title"], "生成作品")

    def test_bulk_recycle_takes_each_tree_once(self):
        outer = self.folder("外层")
        inner = self.folder("内层", outer)
        other = self.folder("另一支")
        self.work("外层作品", ["外层", "内层"])
        self.work("另一支作品", ["另一支"])
        result = self.command("remove_folders", ids=[outer, inner, other])
        self.assertEqual(result["recycled_folder_count"], 3)
        self.assertEqual(result["recycled_work_count"], 2)
        self.assertEqual({root["id"] for root in self.store.state()["trash"]["folders"]}, {outer, other})

    def test_bulk_rename_applies_one_rule_to_every_folder(self):
        first = self.folder("甲")
        second = self.folder("乙")
        self.command("rename_folders", ids=[first, second], rule={"mode": "prefix", "value": "1201-"})
        names = {item["id"]: item["name"] for item in self.store.state()["library"]["folders"]}
        self.assertEqual((names[first], names[second]), ("1201-甲", "1201-乙"))
        self.command("rename_folders", ids=[first], rule={"mode": "replace", "search": "1201-", "replacement": ""})
        names = {item["id"]: item["name"] for item in self.store.state()["library"]["folders"]}
        self.assertEqual(names[first], "甲")

    def test_bulk_rename_rejects_a_duplicate_or_empty_result(self):
        self.folder("甲")
        second = self.folder("乙")
        with self.assertRaises(DomainError) as duplicate:
            self.command("rename_folders", ids=[second], rule={"mode": "replace", "search": "乙", "replacement": "甲"})
        self.assertEqual(duplicate.exception.code, "duplicate_folder")
        with self.assertRaises(DomainError):
            self.command("rename_folders", ids=[second], rule={"mode": "replace", "search": "乙", "replacement": ""})

    def test_same_level_reorder_and_cross_folder_move_are_persisted(self):
        first, second = self.work("一"), self.work("二")
        parent = self.folder("分类")
        self.command("move", node_type="work", id=second, parent_id=None, before_id=first)
        self.assertLess(self.item(second)["library_position"], self.item(first)["library_position"])
        self.command("move", node_type="work", id=first, parent_id=parent)
        self.store = Store(self.directory)
        self.assertEqual(self.item(first)["folder_id"], parent)
        self.assertEqual(self.item(second)["category_path"], [])

    def test_removing_and_restoring_tree_preserves_namesake_empty_folders_and_child_order(self):
        outer = self.folder("1112")
        inner = self.folder("1112", outer)
        sibling = self.folder("图文", outer)
        work = self.work(path=["1112", "1112"])
        before = self.store.state()["library"]["folders"]
        removal = self.command("remove_folder", id=outer)
        self.assertEqual((removal["folder_count"], removal["work_count"]), (3,1))
        self.assertEqual(self.store.state()["library"]["folders"], [])
        self.store = Store(self.directory)
        tree = self.recycled(outer)
        self.assertEqual([f["id"] for f in tree["folders"]], [outer,inner,sibling])
        self.assertEqual([w["id"] for w in tree["works"]], [work])
        self.restore(outer)
        self.assertEqual(self.store.state()["library"]["folders"], before)
        self.assertEqual(self.item(work)["folder_id"], inner)
        self.assertEqual(self.item(work)["category_path"], ["1112","1112"])

    def test_restore_name_conflict_preserves_entire_tree_and_supports_renaming_either_folder(self):
        outer = self.folder("作品")
        child = self.folder("第一组", outer)
        work = self.work(path=["作品","第一组"])
        self.command("remove_folder", id=outer)
        replacement = self.folder("作品")
        before = self.recycled(outer)
        with self.assertRaises(DomainError) as caught:
            self.restore(outer)
        self.assertEqual(caught.exception.code, "duplicate_folder")
        self.assertIn("请在作品库或回收站给其中一个文件夹改名", str(caught.exception))
        self.assertEqual(self.recycled(outer), before)
        rename = {"name":"旧作品","expected_revision":before["revision"],"idempotency_key":uuid4().hex}
        first = self.store.library.rename_recycled(outer, rename)
        self.assertEqual(first, self.store.library.rename_recycled(outer, rename))
        with self.assertRaises(DomainError):
            self.restore(outer, expected_revision=before["revision"])
        self.restore(outer)
        self.assertEqual(self.item(work)["category_path"], ["旧作品","第一组"])
        self.assertEqual(self.item(work)["folder_id"], child)
        self.command("remove_folder", id=outer)
        self.command("rename_folder", id=replacement, name="旧作品")
        with self.assertRaises(DomainError):
            self.restore(outer)
        self.command("rename_folder", id=replacement, name="新稿")
        self.restore(outer)

    def test_prior_independent_records_remain_independent_and_cannot_restore_into_hidden_parent(self):
        outer = self.folder("批次")
        child = self.folder("先回收", outer)
        own = self.work(path=["批次","先回收"])
        prior = self.work("单独回收", ["批次"])
        active = self.work("随整夹回收", ["批次"])
        self.store.recycle("works", prior, {"expected_revision":1})
        self.command("remove_folder", id=child)
        args = {"operation":"remove_folder","id":outer,"expected_revision":self.store.state()["library"]["revision"],"idempotency_key":uuid4().hex}
        self.assertEqual(self.store.library.command(args), self.store.library.command(args))
        state = self.store.state()
        self.assertEqual([w["id"] for w in self.recycled(outer)["works"]], [active])
        archived = {w["id"]: w for w in state["trash"]["drafts"]}
        self.assertEqual(archived[own]["folder_trash_root_id"], child)
        self.assertNotIn("folder_trash_root_id", archived[prior])
        for identifier in (active, prior):
            with self.assertRaisesRegex(DomainError, "请先恢复文件夹「批次」"):
                self.store.recycle("works", identifier, {"expected_revision":2}, restore=True)
        with self.assertRaisesRegex(DomainError, "请先恢复文件夹「批次」"):
            self.restore(child)
        self.restore(outer)
        self.assertEqual([w["id"] for w in self.store.state()["drafts"]], [active])
        # A new root recycle does not absorb the items already in the recycle bin.
        self.command("remove_folder", id=outer)
        order = [("works",prior,2),("library-folders",child,self.recycled(child)["revision"]),
                 ("library-folders",outer,self.recycled(outer)["revision"])]
        batch = {"items":[{"resource":r,"id":i,"expected_revision":v} for r,i,v in order],"idempotency_key":uuid4().hex}
        results = self.store.restore_selection(batch)
        self.assertEqual([r["id"] for r in results["items"]], [prior,child,outer])
        self.assertTrue(all(r["ok"] for r in results["items"]))
        self.assertEqual(results, self.store.restore_selection(batch))
        self.assertEqual(self.item(own)["folder_id"], child)

    def test_hidden_folder_rejects_creation_moves_rename_and_preserves_its_slot(self):
        first, middle, last = [self.folder(name) for name in ("一","二","三")]
        work = self.work()
        self.command("remove_folder", id=middle)
        for op,values in (("create_folder", {"parent_id":middle,"name":"非法"}),
                          ("move", {"node_type":"work","id":work,"parent_id":middle}),
                          ("rename_folder", {"id":middle,"name":"非法"}),
                          ("move", {"node_type":"folder","id":first,"before_id":middle})):
            with self.assertRaises(DomainError):
                self.command(op, **values)
        self.command("move_folders", ids=[last], before_id=first)
        self.restore(middle)
        self.assertEqual([f["id"] for f in self.store.state()["library"]["folders"]], [last,middle,first])

    def test_folder_order_is_reflected_in_flat_manual_order(self):
        a = self.folder("甲")
        b = self.folder("乙")
        wa = self.work("甲作品", ["甲"])
        wb = self.work("乙作品", ["乙"])
        self.command("move", node_type="folder", id=b, parent_id=None, before_id=a)
        ordered = sorted(self.store.state()["drafts"], key=lambda item: item["library_sort_key"])
        self.assertEqual([item["id"] for item in ordered], [wb, wa])

    def test_cycle_duplicate_and_stale_revision_are_atomic(self):
        parent = self.folder("父")
        child = self.folder("子", parent)
        before = self.store.state()["library"]
        for arguments in ({"operation": "move", "node_type": "folder", "id": parent, "parent_id": child},
                          {"operation": "create_folder", "name": "父", "parent_id": None},
                          {"operation": "create_folder", "name": "另一", "expected_revision": 0}):
            operation = arguments.pop("operation")
            with self.assertRaises(DomainError):
                self.command(operation, **arguments)
            self.assertEqual(self.store.state()["library"], before)

    def test_copy_trash_restore_and_purge_keep_or_remove_only_work_placement(self):
        identifier = self.work(path=["保留分类"])
        copied = self.store.copy_work(identifier)["id"]
        self.assertEqual(self.item(copied)["category_path"], ["保留分类"])
        self.store.recycle("works", identifier, {"expected_revision": 1})
        self.store.recycle("works", identifier, {"expected_revision": 2}, True)
        self.assertEqual(self.item(identifier)["category_path"], ["保留分类"])
        self.store.recycle("works", identifier, {"expected_revision": 3})
        preview = self.store.deletions.preview("works", identifier)
        self.store.deletions.purge("works", identifier, {"expected_revision": 4, "confirmed": True,
            "preview_token": preview["preview_token"], "idempotency_key": uuid4().hex})
        with self.store.connect() as db:
            self.assertIsNone(db.execute("SELECT 1 FROM library_placement WHERE work_id=?", (identifier,)).fetchone())
        self.assertEqual(self.item(copied)["category_path"], ["保留分类"])

    def test_work_restore_brings_back_its_automatically_recycled_folders(self):
        work = self.imported_work("生成作品", ["导入包", "第一组"])
        folders = self.store.state()["library"]["folders"]
        folder_id = self.item(work)["folder_id"]
        command = {"expected_revision": 1, "cleanup_empty_folders": True, "idempotency_key": uuid4().hex}
        result = self.store.recycle("works", work, command)
        self.assertEqual(result["recycled_folder_count"], 2)
        self.assertEqual(self.store.recycle("works", work, command), result)
        self.store = Store(self.directory)
        state = self.store.state()
        self.assertEqual(state["library"]["folders"], [])
        root, = state["trash"]["folders"]
        self.assertEqual(root["work_count"], 0)
        entry, = state["trash"]["drafts"]
        self.assertNotIn("restore_block_reason", entry)
        self.store.recycle("works", work, {"expected_revision": 2}, restore=True)
        self.assertEqual(self.store.state()["library"]["folders"], folders)
        self.assertEqual(self.item(work)["folder_id"], folder_id)

    def test_batch_cleanup_uses_only_successes_and_keeps_unrelated_empty_folders(self):
        one = self.imported_work("一", ["批次", "第一组"])
        two = self.imported_work("二", ["批次", "第二组"])
        other = self.folder("保留的空文件夹")
        command = {"operation_id": uuid4().hex, "cleanup_empty_folders": True,
                   "items": [{"id": one, "expected_revision": 1}, {"id": two, "expected_revision": 999}]}
        result = self.store.trash_works(command)
        self.assertEqual([row["ok"] for row in result["results"]], [True, False])
        self.assertEqual(result["recycled_folder_count"], 1)
        self.assertEqual(self.store.trash_works(command), result)
        with self.assertRaises(DomainError) as caught:
            self.store.trash_works({**command, "cleanup_empty_folders": False})
        self.assertEqual(caught.exception.code, "idempotency_conflict")
        self.assertEqual(self.item(two)["category_path"], ["批次", "第二组"])
        remaining = self.store.state()["library"]["folders"]
        self.assertEqual({item["name"] for item in remaining}, {"批次", "第二组", "保留的空文件夹"})
        self.assertIn(other, {item["id"] for item in remaining})

    def test_batch_restore_name_conflict_rolls_back_only_that_rows_folder_restoration(self):
        old = self.imported_work("原稿", ["素材", "同名"])
        anchor = self.imported_work("锚点", ["素材"])
        self.store.recycle("works", old, {"expected_revision": 1, "cleanup_empty_folders": True})
        replacement = self.imported_work("新稿", ["素材", "同名"])
        self.store.trash_works({"operation_id": uuid4().hex, "cleanup_empty_folders": True, "items": [
            {"id": anchor, "expected_revision": 1}, {"id": replacement, "expected_revision": 1}]})
        self.assertEqual(self.store.state()["library"]["folders"], [])
        independent = self.work("独立稿")
        self.store.recycle("works", independent, {"expected_revision": 1})
        outcome = self.store.restore_selection({"items": [
            {"resource": "works", "id": old, "expected_revision": 2},
            {"resource": "works", "id": independent, "expected_revision": 2}], "idempotency_key": uuid4().hex})
        failed, saved = outcome["items"]
        self.assertFalse(failed["ok"])
        self.assertEqual(failed["code"], "duplicate_folder")
        self.assertTrue(saved["ok"])
        self.assertEqual(self.store.state()["library"]["folders"], [])
        self.assertEqual(self.item(independent)["category_path"], [])

    def test_explicit_folder_recycle_can_restore_its_cleaned_ancestors(self):
        work = self.imported_work("生成作品", ["导入", "分组", "本轮"])
        outer = next(row["id"] for row in self.store.state()["library"]["folders"] if row["name"] == "导入")
        selected = self.item(work)["folder_id"]
        retained = self.folder("其他手工目录")
        before = self.store.state()["library"]
        with self.assertRaises(DomainError) as caught:
            self.command("remove_folder", id=selected, cleanup_empty_folders=1)
        self.assertEqual(caught.exception.field, "cleanup_empty_folders")
        self.assertEqual(self.store.state()["library"], before)

        command = {"operation": "remove_folder", "id": selected, "expected_revision": before["revision"],
                   "cleanup_empty_folders": True, "idempotency_key": uuid4().hex}
        result = self.store.library.command(command)
        self.assertEqual(result, self.store.library.command(command))
        self.assertEqual((result["folder_count"], result["work_count"], result["recycled_folder_count"]), (1, 1, 2))
        self.assertEqual(result["revision"], before["revision"] + 1)
        self.assertEqual([f["id"] for f in self.store.state()["library"]["folders"]], [retained])
        self.assertEqual(self.recycled(selected)["works"][0]["id"], work)
        self.assertNotIn("restore_block_reason", self.recycled(selected))
        effects = self.store.deletions.preview("library-folders", outer)["effects"]
        self.assertEqual((effects["delete_folders"], effects["delete_works"], effects["retained_recycled_folders"]), (2, 0, 1))

        self.restore(selected)
        self.assertEqual(self.store.state()["library"]["folders"], before["folders"])
        self.assertEqual(self.item(work)["category_path"], ["导入", "分组", "本轮"])

    def test_committed_media_import_respects_manually_created_parent_and_existing_leaf(self):
        root = self.folder("手工目录")
        leaf = self.folder("手工已有子目录", root)
        media = Media(self.directory, self.directory)
        preview = media.preview_import([("素材一.png", png(1)), ("素材二.png", png(2))], grouping="file")
        groups = [{**group, "category_path": ["手工目录", folder]} for group, folder in zip(
            preview["groups"], ["手工已有子目录", "新导入子目录"])]
        older, new = self.store.commit_import(preview["id"], groups, None, media=media)["ids"]
        states = {row["id"]: row["created_by_import"] for row in self.store.state()["library"]["folders"]}
        self.assertEqual(states, {root: False, leaf: False, self.item(new)["folder_id"]: True})
        outcome = self.store.trash_works({"operation_id": uuid4().hex, "cleanup_empty_folders": True, "items": [
            {"id": older, "expected_revision": 1}, {"id": new, "expected_revision": 1}]})
        self.assertEqual(outcome["recycled_folder_count"], 1)
        self.assertEqual({row["id"] for row in self.store.state()["library"]["folders"]}, {root, leaf})

    def test_legacy_import_folders_require_exact_drive_path_and_respect_explicit_folders(self):
        protected_root = self.folder("E:")
        self.folder("手工目录", protected_root)
        media = Media(self.directory, self.directory)
        contents = [("素材.zip", archive([("图/封面.png", png(1))])), ("移前.png", png(2)), ("手工.png", png(3))]
        preview = media.preview_import(contents, grouping="file", origins=[
            "C:/从本机导入/素材.zip", "D:/原目录/移前.png", "E:/手工目录/手工.png"])
        legacy_paths = {"C:": ["C:", "从本机导入", "素材", "图"],
                        "D:": ["D:", "原目录"], "E:": ["E:", "手工目录"]}
        sources = {file["id"]: file["local_source_path"] for file in preview["files"]}
        for group in preview["groups"]:
            group["category_path"] = legacy_paths[sources[group["file_ids"][0]][:2]]
        self.store.commit_import(preview["id"], preview["groups"], None, media=media)
        drive_before_move = next(row["id"] for row in self.store.state()["library"]["folders"] if row["name"] == "D:")
        self.command("rename_folder", id=drive_before_move, name="已重命名")
        with self.store.write() as db:
            db.execute("ALTER TABLE library_folders DROP COLUMN created_by_import")
        self.store = Store(self.directory)
        expected = {"C:", "从本机导入", "素材", "图"}
        matched = {row["name"] for row in self.store.state()["library"]["folders"] if row["created_by_import"]}
        self.assertEqual(matched, expected)

    def test_malformed_category_paths_do_not_silently_become_root(self):
        for path in (False, 0, "", {}, None, ["../bad"], ["."]):
            with self.subTest(path=path), self.assertRaises(DomainError):
                self.store.create_work({"title": "合成作品", "category_path": path})
        self.assertEqual(self.store.state()["drafts"], [])

    def test_old_workspace_migrates_existing_works_to_root(self):
        identifier = self.work()
        with closing(sqlite3.connect(self.store.path)) as db, db:
            for table in ("library_placement", "library_folders", "library_state"):
                db.execute("DROP TABLE " + table)
            db.execute("PRAGMA user_version=3")
        self.store = Store(self.directory)
        self.assertEqual(self.item(identifier)["category_path"], [])
        self.assertEqual((self.item(identifier)["title"], self.item(identifier)["body"]), ("", "生成作品"))


if __name__ == "__main__":
    unittest.main()
