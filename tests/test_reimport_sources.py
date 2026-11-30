"""A confirmed replacement applies only to the original import at that path."""

import tempfile
import unittest
from pathlib import Path

from test_import_formats import archive
from test_import_http import png
from workbench.errors import DomainError
from workbench.import_conflicts import source_key
from workbench.media import Media
from workbench.store import Store


class ReimportSourceTests(unittest.TestCase):
    def test_old_container_detected_by_structure_even_with_a_misleading_suffix(self):
        asset = {"local_source_path": "D:/甲/稿件.bin/图/一.png", "source_relative_path": "图/一.png",
                 "source_reference": "甲/稿件.bin/图/一.png", "source_label": "稿件.bin"}
        self.assertEqual(source_key(asset), source_key({**asset, "source": 0}))
        direct = {"local_source_path": "D:/普通.zip/一.png", "source_relative_path": "一.png",
                  "source_reference": "普通.zip/一.png", "source_label": "本机文件"}
        self.assertEqual(source_key(direct)[0], "file")

    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        root = Path(directory.name)
        self.store = Store(root)
        self.media = Media(root, root)

    def preview(self, paths, value=1):
        uploads = [(path.rsplit("/", 1)[-1], archive([("图/封面.png", png(value))]) if path.endswith(".zip")
                    else png(value)) for path in paths]
        return self.media.preview_import(uploads, grouping="file", origins=paths)

    def save(self, preview, choices=None):
        with self.media.transaction():
            return self.store.commit_import(preview["id"], preview["groups"], None, media=self.media, choices=choices)

    def decisions(self, preview, mode):
        with self.assertRaises(DomainError) as context:
            self.save(preview)
        self.assertEqual(context.exception.code, "import_source_conflict")
        return {index: {"id": record["id"], "revision": record["revision"], "action": mode}
                for index, record in context.exception.details["conflicts"].items()}

    def works(self):
        return {work["id"]: work for work in self.store.state()["drafts"]}

    def test_different_origins_survive_reordering_and_only_target_is_replaced(self):
        for ext in ("png", "zip"):
            paths = [f"D:/{name}/shared/封面.{ext}" for name in ("甲", "乙")]
            first = self.preview(paths)
            initial_sources = {file["local_source_path"] for file in first["files"]}
            self.assertEqual(len(initial_sources), 2)
            expected_category = ["封面", "图"] if ext == "zip" else ["shared"]
            for path in paths:
                single = self.preview([path])
                self.assertEqual(single["groups"][0]["category_path"], expected_category)
                self.assertIn(single["files"][0]["local_source_path"], initial_sources)
                self.media.discard_import(single["id"])
            a, b = self.save(first)["ids"]
            self.store.update_draft(a, {"expected_revision": 1, "title": "手填标题", "body": "原稿正文",
                                        "tags": ["原稿"], "music_name": "旧曲目", "music_category": "旧分类"})
            original = self.works()
            copy_id = self.store.copy_work(a)["id"]
            second = self.preview(paths[::-1], 2)
            self.assertEqual(initial_sources, {file["local_source_path"] for file in second["files"]})
            for group in second["groups"]:
                group.update(body="新正文", tags=["新话题"], music_category="新分类", music_name="新曲目")
            choices = self.decisions(second, "skip")
            next(choice for choice in choices.values() if choice["id"] == a)["action"] = "media"
            result = self.save(second, choices)
            self.assertEqual((result["ids"], result["created"], result["replaced"], result["skipped"]), ([a], 0, 1, 1))
            self.assertEqual(self.save(second, choices), result)
            works = self.works()
            self.assertEqual(works[b], original[b])
            self.assertEqual(works[copy_id]["assets"], original[a]["assets"])
            for field in ("title", "body", "tags", "music_category", "category_path"):
                self.assertEqual(works[a][field], original[a][field])
            self.assertNotEqual(works[a]["assets"], original[a]["assets"])
            third = self.preview([paths[0]], 3)
            third["groups"][0].update(body="正文三", tags=["三"], music_category="节奏", music_name="指定三")
            self.save(third, self.decisions(third, "media_and_copy"))
            saved = self.works()[a]
            self.assertEqual([saved[k] for k in ("title", "body", "tags", "music_category")],
                             ["手填标题", "正文三", ["三"], "节奏"])
            self.assertFalse(saved.get("music_name"))
            self.store.deletions.retry()
            self.assertTrue((self.media.directory / original[a]["assets"][0]["file"]).exists())
            self.assertFalse((self.media.directory / works[a]["assets"][0]["file"]).exists())

    def test_concurrent_edit_and_active_plan_need_new_decision_while_other_files_can_import(self):
        path = "D:/素材/一.png"
        target, = self.save(self.preview([path]))["ids"]
        mixed = self.preview([path, "D:/素材/二.png"])
        choices = self.decisions(mixed, "media")
        account = self.store.add_account({"name": "验收"})
        self.store.update_draft(target, {"expected_revision": 1, "account_id": account})
        self.store.queue(target)
        with self.assertRaises(DomainError) as caught:
            self.save(mixed, choices)
        collisions = caught.exception.details["conflicts"]
        self.assertTrue(all("发布计划" in item["reason"] for item in collisions.values()))
        self.assertEqual(len(self.works()), 1)
        protected = self.works()[target]
        result = self.save(mixed, self.decisions(mixed, "skip"))
        self.assertEqual((result["created"], result["skipped"], result["replaced"]), (1, 1, 0))
        self.assertEqual(self.works()[target], protected)
