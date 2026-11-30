import base64
import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from workbench.media import Media


# A generated one-pixel RGB JPEG, unrelated to the user's recording or material.
JPEG = base64.b64decode(
    "/9j/4AAQSkZJRgABAQAAAQABAAD/2wBDAAgGBgcGBQgHBwcJCQgKDBQNDAsLDBkSEw8UHRofHh0aHBwgJC4nICIsIxwcKDcpLDAxNDQ0Hyc5PTgyPC4zNDL/"
    "2wBDAQkJCQwLDBgNDRgyIRwhMjIyMjIyMjIyMjIyMjIyMjIyMjIyMjIyMjIyMjIyMjIyMjIyMjIyMjIyMjIyMjIyMjL/wAARCAABAAEDASIAAhEBAxEB/"
    "8QAHwAAAQUBAQEBAQEAAAAAAAAAAAECAwQFBgcICQoL/8QAtRAAAgEDAwIEAwUFBAQAAAF9AQIDAAQRBRIhMUEGE1FhByJxFDKBkaEII0KxwRVS0fAkM2JyggkK"
    "FhcYGRolJicoKSo0NTY3ODk6Q0RFRkdISUpTVFVWV1hZWmNkZWZnaGlqc3R1dnd4eXqDhIWGh4iJipKTlJWWl5iZmqKjpKWmp6ipqrKztLW2t7i5usLD"
    "xMXGx8jJytLT1NXW19jZ2uHi4+Tl5ufo6erx8vP09fb3+Pn6/8QAHwEAAwEBAQEBAQEBAQAAAAAAAAECAwQFBgcICQoL/8QAtREAAgECBAQDBAcFBAQAAQJ3"
    "AAECAxEEBSExBhJBUQdhcRMiMoEIFEKRobHBCSMzUvAVYnLRChYkNOEl8RcYGRomJygpKjU2Nzg5OkNERUZHSElKU1RVVldYWVpjZGVmZ2hpanN0dXZ3eHl6"
    "goOEhYaHiImKkpOUlZaXmJmaoqOkpaanqKmqsrO0tba3uLm6wsPExcbHyMnK0tPU1dbX2Nna4uPk5ebn6Onq8vP09fb3+Pn6/9oADAMBAAIRAxEAPwDxqiiitzE//9k="
)


class FilenameImportTests(unittest.TestCase):
    def setUp(self):
        root = Path(__file__).resolve().parents[1]
        temporary_root = root / "output" / "tests"
        temporary_root.mkdir(parents=True, exist_ok=True)
        self.temporary = tempfile.TemporaryDirectory(dir=temporary_root)
        self.directory = Path(self.temporary.name)
        self.media = Media(self.directory, root / "web")

    def tearDown(self):
        self.temporary.cleanup()

    def test_file_grouping_creates_24_independent_image_posts_from_one_directory(self):
        uploads = [(f"日常素材/{number}-日常记录#生活#设计.jpg", JPEG) for number in range(24, 0, -1)]
        preview = self.media.preview_import(uploads, grouping="file")
        self.assertEqual(preview["grouping"], "file")
        self.assertEqual(len(preview["groups"]), 24)
        self.assertTrue(all(len(group["file_ids"]) == 1 for group in preview["groups"]))
        self.assertEqual(preview["files"][0]["name"], "1-日常记录#生活#设计.jpg")
        self.assertEqual(preview["files"][-1]["name"], "24-日常记录#生活#设计.jpg")
        drafts = self.media.commit_import(preview["id"])
        self.assertEqual(len(drafts), 24)
        self.assertEqual([draft["title"] for draft in drafts], [""] * 24)
        self.assertEqual([draft["body"] for draft in drafts], [f"{number}-日常记录" for number in range(1, 25)])
        for draft in drafts:
            self.assertEqual(draft["tags"], ["生活", "设计"])
            self.assertNotIn("platform_title", draft)
            self.assertEqual(len(draft["assets"]), 1)
            self.assertEqual(draft["source_name"], draft["assets"][0]["source_path"])
            self.assertTrue(draft["original_name"].endswith("#生活#设计.jpg"))

    def test_single_image_uses_filename_for_initial_copy_leaving_title_optional(self):
        source = "父目录/周末散步#城市漫步#生活.jpg"
        preview = self.media.preview_import([(source, JPEG)])
        group = preview["groups"][0]
        self.assertEqual(group["title"], "")
        self.assertEqual(group["body"], "周末散步")
        self.assertEqual(group["tags"], ["城市漫步", "生活"])
        self.assertEqual(group["source_name"], source)
        self.assertEqual(group["original_name"], "周末散步#城市漫步#生活.jpg")
        self.assertEqual(group["raw_text"], "周末散步#城市漫步#生活")
        self.assertNotIn("platform_title", group)

    def test_folder_grouping_keeps_natural_order_and_does_not_merge_different_copy(self):
        preview = self.media.preview_import([("一组图片/10-不同文案#话题乙.jpg", JPEG), ("一组图片/2-另一文案#话题甲.jpg", JPEG)])
        self.assertEqual(preview["grouping"], "folder")
        self.assertEqual(len(preview["groups"]), 1)
        group = preview["groups"][0]
        self.assertEqual(group["title"], "")
        self.assertEqual(group["body"], "")
        self.assertEqual(group["tags"], [])
        self.assertIsNone(group["parsed"])
        self.assertTrue(any("不同文案" in warning for warning in group["warnings"]))
        draft = self.media.commit_import(preview["id"])[0]
        self.assertEqual([asset["name"] for asset in draft["assets"]], ["2-另一文案#话题甲.jpg", "10-不同文案#话题乙.jpg"])
        self.assertEqual(draft["body"], "")
        self.assertEqual(draft["tags"], [])

    def test_confirmed_merge_keeps_explicit_copy_order_and_original_sources(self):
        preview = self.media.preview_import([("素材/第一份#话题甲.jpg", JPEG), ("素材/第二份#话题乙.jpg", JPEG)], grouping="file")
        files = list(reversed(preview["files"]))
        group = {"title": "合并后的作品标题", "kind": "image", "file_ids": [item["id"] for item in files],
                 "body": "确认的统一正文", "tags": ["统一话题"], "platform_title": "", "source_name": "伪造来源.jpg"}
        draft = self.media.commit_import(preview["id"], [group])[0]
        self.assertEqual(draft["title"], "合并后的作品标题")
        self.assertEqual(draft["body"], "确认的统一正文")
        self.assertEqual(draft["tags"], ["统一话题"])
        self.assertNotIn("platform_title", draft)
        self.assertEqual(draft["source_names"], [item["source_path"] for item in files])
        self.assertEqual(draft["raw_text"], [item["parsed"]["raw_text"] for item in files])
        self.assertEqual([asset["source_name"] for asset in draft["assets"]], draft["source_names"])
        self.assertNotEqual(draft["source_name"], "伪造来源.jpg")
        self.assertTrue(any("不同文案" in warning for warning in draft["filename_warnings"]))

    def test_conflicting_legacy_import_title_can_be_corrected_without_changing_source_copy(self):
        preview = self.media.preview_import([("目录/原文#话题.jpg", JPEG)], grouping="file")
        group = {**preview["groups"][0], "title": "新标题", "platform_title": "旧发布标题"}
        with self.assertRaises(ValueError):
            self.media.commit_import(preview["id"], [group])
        group.pop("title")
        draft = self.media.commit_import(preview["id"], [group])[0]
        self.assertEqual(draft["title"], "旧发布标题")
        self.assertEqual(draft["body"], "原文")
        self.assertEqual(draft["tags"], ["话题"])
        self.assertEqual(draft["source_name"], "目录/原文#话题.jpg")
        self.assertEqual(draft["raw_text"], "原文#话题")

    def test_commit_uses_parsing_saved_in_preview_instead_of_reparsing_with_new_rules(self):
        preview = self.media.preview_import([("文案#话题.jpg", JPEG)], grouping="file")
        with patch("workbench.media.parse_filename", side_effect=AssertionError("unexpected reparse")):
            draft = self.media.commit_import(preview["id"])[0]
        self.assertEqual(draft["body"], "文案")
        self.assertEqual(draft["tags"], ["话题"])

    def test_legacy_preview_does_not_add_unreviewed_filename_copy_on_commit(self):
        preview = self.media.preview_import([("文案#话题.jpg", JPEG)])
        manifest = self.media.staging / preview["id"] / "manifest.json"
        legacy = json.loads(manifest.read_text(encoding="utf-8"))
        legacy.pop("grouping")
        legacy["groups"] = [{key: group[key] for key in ("title", "kind", "file_ids")} for group in legacy["groups"]]
        for item in legacy["files"]:
            item.pop("parsed")
        manifest.write_text(json.dumps(legacy, ensure_ascii=False), encoding="utf-8")
        draft = self.media.commit_import(preview["id"])[0]
        self.assertEqual(draft["body"], "")
        self.assertEqual(draft["tags"], [])
        self.assertTrue(any("旧导入预览" in warning for warning in draft["filename_warnings"]))

    def test_reopened_legacy_preview_does_not_send_a_generated_filename_as_a_short_title(self):
        preview = self.media.preview_import([("旧导入文案#话题.jpg", JPEG)])
        path = self.media.staging / preview["id"] / "manifest.json"
        staged = json.loads(path.read_text(encoding="utf-8"))
        staged["groups"][0]["title"] = "旧导入文案"
        staged["groups"][0]["platform_title"] = ""
        path.write_text(json.dumps(staged, ensure_ascii=False), encoding="utf-8")
        reopened = self.media.get_preview(preview["id"])["groups"][0]
        self.assertEqual(reopened["title"], "")
        self.assertEqual(reopened["body"], "旧导入文案")
        self.assertIn("旧导入文案", reopened["warnings"][-1])
        self.assertEqual(self.media.commit_import(preview["id"])[0]["title"], "")

    def test_invalid_grouping_does_not_stage_files(self):
        with self.assertRaises(ValueError):
            self.media.preview_import([("one.jpg", JPEG)], grouping="unknown")
        self.assertEqual(list(self.media.staging.iterdir()), [])

    def test_confirmed_topic_text_uses_shared_normalization_and_empty_text_clears(self):
        for text, expected in [("#自定义#生活#自定义", ["自定义", "生活"]), ("", [])]:
            preview = self.media.preview_import([("原文#原话题.jpg", JPEG)], grouping="file")
            group = {**preview["groups"][0], "tags": text}
            draft = self.media.commit_import(preview["id"], [group])[0]
            self.assertEqual(draft["body"], "原文")
            self.assertEqual(draft["tags"], expected)


if __name__ == "__main__":
    unittest.main()
