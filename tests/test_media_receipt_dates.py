import base64
import csv
import io
import json
import tempfile
import unittest
import zipfile
from pathlib import Path

from workbench.media import Media


GIF = base64.b64decode("R0lGODdhAQABAIEAABEeKgAAAAAAAAAAACwAAAAAAQABAAAIBAABBAQAOw==")


class ReceiptDateExportTests(unittest.TestCase):
    def setUp(self):
        root = Path(__file__).resolve().parents[1]
        temporary_root = root / "output" / "tests"
        temporary_root.mkdir(parents=True, exist_ok=True)
        self.temporary = tempfile.TemporaryDirectory(dir=temporary_root)
        self.media = Media(Path(self.temporary.name), root / "web")
        asset = self.media.save("evidence.gif", GIF)
        self.receipt = {"id": "receipt", "account_id": "account", "source": "manual", "status": "submitted",
                        "url": "https://www.douyin.com/video/123", "screenshots": [],
                        "snapshot": {"title": "日期测试作品", "body": "正文", "tags": [], "kind": "image", "assets": [asset]}}

    def tearDown(self):
        self.temporary.cleanup()

    def state(self):
        return {"accounts": [{"id": "account", "name": "账号"}], "receipts": [self.receipt]}

    def exported(self):
        with zipfile.ZipFile(io.BytesIO(self.media.export_receipts(self.state()))) as archive:
            row = next(csv.DictReader(io.StringIO(archive.read("发布清单.csv").decode("utf-8-sig"))))
            return row, json.loads(archive.read("记录.json"))[0], archive.read("发布回执.html").decode(), archive.read("字段说明.txt").decode()

    def test_submission_requested_date_and_platform_schedule_are_exported_separately(self):
        self.receipt.update(submitted_at="2026-11-06T11:20:00+08:00", published_at="2026-11-01T10:00:00+08:00",
                            requested_publish_date="2030-12-20", platform_publish_at="2030-12-20T12:30:00+08:00")
        row, record, html, description = self.exported()
        self.assertEqual(row["提交时间"], "2026-11-06T11:20:00+08:00")
        self.assertEqual(row["登记时间"], "2026-11-01T10:00:00+08:00")
        self.assertEqual(row["请求公开日期"], "2030-12-20")
        self.assertEqual(row["实际平台预约时间"], "2030-12-20T12:30:00+08:00")
        self.assertEqual(row["提交时间字段来源"], "submitted_at")
        self.assertEqual(row["作品状态"], "已提交")
        self.assertEqual(record["status"], "submitted")
        self.assertEqual(self.receipt["status"], "submitted")
        self.assertIn("投稿提交时间：2026-11-06T11:20:00+08:00", html)
        self.assertIn("请求公开日期：2030-12-20", html)
        self.assertIn("实际平台预约时间：2030-12-20T12:30:00+08:00", html)
        self.assertIn("历史投稿时间", description)

    def test_legacy_published_at_is_labeled_as_historical_submission_time(self):
        self.receipt["published_at"] = "2026-11-04T09:15:00+08:00"
        row, record, html, _ = self.exported()
        self.assertEqual(row["提交时间"], "2026-11-04T09:15:00+08:00")
        self.assertEqual(record["submitted_at"], "2026-11-04T09:15:00+08:00")
        self.assertEqual(record["published_at"], "2026-11-04T09:15:00+08:00")
        self.assertEqual(record["submitted_at_source"], "published_at")
        self.assertIn("旧字段 published_at（历史投稿时间）", row["提交时间字段来源"])
        self.assertIn("提交时间兼容旧字段 published_at，按历史投稿时间记录", html)
        self.receipt = record
        _, exported_again, _, _ = self.exported()
        self.assertEqual(exported_again["submitted_at_source"], "published_at")

    def test_new_submission_time_requires_no_legacy_field_or_optional_schedule(self):
        self.receipt["submitted_at"] = "2026-11-06T11:20:00+08:00"
        self.receipt["status"] = "reviewing"
        self.assertEqual(self.media.preview_export(self.state())["pending"], [])
        row, record, _, _ = self.exported()
        self.assertEqual(row["登记时间"], row["提交时间"])
        self.assertEqual(row["请求公开日期"], "")
        self.assertEqual(row["实际平台预约时间"], "")
        self.assertEqual(row["作品状态"], "审核中")
        self.assertEqual(record["submitted_at_source"], "submitted_at")

    def test_export_keeps_approved_title_and_original_name_separate(self):
        self.receipt["submitted_at"] = "2026-11-06T11:20:00+08:00"
        snapshot = self.receipt["snapshot"]
        for title in ("", "当时的公开标题", snapshot["title"]):
            with self.subTest(title=title):
                snapshot["platform_title"] = title
                self.assertTrue(self.media.preview_export(self.state())["delivery_ready"])
                row, record, html, _ = self.exported()
                self.assertEqual(row["标题"], title)
                self.assertEqual(row["抖音短标题"], title)
                former = snapshot["title"] if snapshot["title"] != title else ""
                self.assertEqual(row["原作品名称"], former)
                self.assertIn(f'<h2>{title or "当时未填写投稿标题"}</h2>', html)
                self.assertEqual("原作品名称：" in html, bool(former))
                self.assertEqual(record["snapshot"], snapshot)

    def test_description_only_receipt_exports_the_frozen_description_and_keeps_the_authored_body(self):
        self.receipt["submitted_at"] = "2026-11-06T11:20:00+08:00"
        snapshot = self.receipt["snapshot"]
        title = "雨落山间"
        for body, sent in ((title, title), ("散步时拍的", title + "\n散步时拍的"),
                           ("\n雨落山间 \r\n停一会儿", "\n雨落山间 \r\n停一会儿")):
            with self.subTest(body=body):
                snapshot.update(title=title, platform_title="", description_body=sent, body=body, tags=["日常"])
                row, record, html, _ = self.exported()
                self.assertEqual(row["标题"], title)
                self.assertEqual(row["正文"], sent)
                self.assertEqual(row["标签"], "日常")
                self.assertEqual(row["原作品名称"], "")
                self.assertEqual(html.count(title), 1)
                self.assertNotIn("当时未填写投稿标题", html)
                self.assertIn(body.splitlines()[-1], html)
                self.assertEqual(record["snapshot"], snapshot)

    def test_future_requested_date_does_not_replace_missing_submission_time(self):
        self.receipt.update(requested_publish_date="2030-12-20", platform_publish_at="2030-12-20T12:30:00+08:00")
        preview = self.media.preview_export(self.state())
        self.assertEqual(preview["missing"], [])
        self.assertEqual(preview["pending"][0]["code"], "submitted_at_missing")
        self.assertEqual(self.receipt["status"], "submitted")
        with self.assertRaisesRegex(ValueError, "投稿提交时间未填写"):
            self.media.export_receipts(self.state())

    def test_display_name_does_not_create_an_unrequested_platform_title(self):
        self.receipt["submitted_at"] = "2026-11-06T11:20:00+08:00"
        snapshot = self.receipt["snapshot"]
        for title, short_title in (("", ""), ("正文首行", ""), ("手填短标题", "手填短标题")):
            with self.subTest(title=title):
                body = "正文首行\n第二段"
                snapshot.update(body=body, title=title, description_body=body, platform_title=short_title)
                row, record, html, _ = self.exported()
                self.assertEqual(row["标题"], title or "正文首行")
                self.assertEqual(row["抖音短标题"], short_title)
                self.assertEqual(row["正文"], body)
                self.assertEqual(record["snapshot"]["title"], title)
                self.assertEqual(record["snapshot"]["platform_title"], short_title)
                self.assertIn("已填写抖音短标题" if short_title else "仅发布作品描述", html)
                self.assertEqual(html.count("正文首行"), 1)


if __name__ == "__main__":
    unittest.main()
