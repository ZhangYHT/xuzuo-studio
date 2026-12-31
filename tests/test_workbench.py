import io
import tempfile
import threading
import unittest
import json
import urllib.request
import urllib.error
import zipfile
import struct
import zlib
from pathlib import Path

from workbench.content_text import work_label
from workbench.media import Media
from workbench.store import Store
from server import WorkbenchServer


def png(red):
    def chunk(kind, data):
        return struct.pack(">I", len(data)) + kind + data + struct.pack(">I", zlib.crc32(kind + data) & 0xffffffff)
    return (b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", struct.pack(">IIBBBBB", 1, 1, 8, 2, 0, 0, 0))
            + chunk(b"IDAT", zlib.compress(bytes([0, red, 0, 0]))) + chunk(b"IEND", b""))


PNG_TWO, PNG_TEN = png(2), png(10)


class WorkbenchTests(unittest.TestCase):
    def setUp(self):
        test_root = Path(__file__).resolve().parents[1] / "output" / "tests"
        test_root.mkdir(parents=True, exist_ok=True)
        self.temp = tempfile.TemporaryDirectory(dir=test_root)
        self.directory = Path(self.temp.name)
        self.store = Store(self.directory)
        self.media = Media(self.directory, Path(__file__).resolve().parents[1] / "web")

    def tearDown(self):
        self.temp.cleanup()

    def draft(self):
        content = self.media.import_files([("一组图片/10.png", PNG_TEN), ("一组图片/2.png", PNG_TWO)])
        draft_id = self.store.add_drafts(content)[0]
        account_id = self.store.add_account({"name": "测试档案"})
        draft = self.store.state()["drafts"][0]
        self.store.update_draft(draft_id, {**draft, "account_id": account_id})
        return self.store.state()["drafts"][0]

    def test_active_plan_locks_draft_until_cancel_and_preserves_snapshot(self):
        draft = self.draft()
        task_id = self.store.queue(draft["id"])
        with self.assertRaises(ValueError):
            self.store.update_draft(draft["id"], {**draft, "title": "修改后的标题"})
        self.store.cancel_task(task_id)
        self.store.update_draft(draft["id"], {**draft, "title": "修改后的标题"})
        restarted = Store(self.directory).state()
        snapshot = restarted["tasks"][0]["snapshot"]
        self.assertEqual((snapshot["title"], snapshot["platform_title"]), ("", ""))
        self.assertEqual(work_label(snapshot), "2.png")
        self.assertEqual(restarted["drafts"][0]["title"], "修改后的标题")
        self.assertEqual(restarted["tasks"][0]["snapshot"]["assets"][0]["name"], "2.png")

    def test_saving_identical_draft_keeps_duplicate_queue_protection(self):
        draft = self.draft()
        self.store.update_draft(draft["id"], draft)
        self.assertEqual(self.store.state()["drafts"][0]["revision"], draft["revision"])
        self.store.queue(draft["id"])
        with self.assertRaisesRegex(ValueError, "已经加入队列"):
            self.store.queue(draft["id"])
        self.assertEqual(len(self.store.state()["tasks"]), 1)

    def test_zip_traversal_rejected_before_media_is_saved(self):
        archive = io.BytesIO()
        with zipfile.ZipFile(archive, "w") as zipped:
            zipped.writestr("good/1.png", PNG_TWO)
            zipped.writestr("../escape.png", PNG_TWO)
        with self.assertRaisesRegex(ValueError, "无效路径"):
            self.media.import_files([("素材.zip", archive.getvalue())])
        self.assertEqual(list(self.media.directory.iterdir()), [])

    def test_retired_local_scheduler_never_assigns_a_time_on_repeat_or_restart(self):
        draft = self.draft()
        self.store.queue(draft["id"])
        for store in (self.store, Store(self.directory)):
            with self.assertRaises(ValueError) as removed:
                store.schedule()
            self.assertEqual(removed.exception.code, "local_schedule_removed")
            self.assertEqual(removed.exception.status, 410)
            self.assertIsNone(store.state()["tasks"][0]["planned_at"])

    def test_separate_archives_with_same_internal_folder_stay_separate(self):
        archive = io.BytesIO()
        with zipfile.ZipFile(archive, "w") as zipped:
            zipped.writestr("images/1.png", PNG_TWO)
        drafts = self.media.import_files([("first.zip", archive.getvalue()), ("second.zip", archive.getvalue())])
        self.assertEqual(len(drafts), 2)
        self.assertEqual([len(draft["assets"]) for draft in drafts], [1, 1])

    def test_receipt_export_contains_media_and_preserves_manual_provenance(self):
        draft = self.draft()
        task_id = self.store.queue(draft["id"])
        self.store.save_receipt({"task_id": task_id, "url": "https://www.douyin.com/video/123",
                                 "published_at": "2026-11-04T10:00:00+08:00", "status": "public"})
        exported = self.media.export_receipts(Store(self.directory).state())
        with zipfile.ZipFile(io.BytesIO(exported)) as archive:
            self.assertIn("发布清单.csv", archive.namelist())
            self.assertIn("001/media/01.png", archive.namelist())
            self.assertIn("手动登记", archive.read("发布回执.html").decode("utf-8"))
            self.assertEqual(archive.read("001/media/01.png"), PNG_TWO)

    def test_http_upload_to_receipt_flow_and_request_validation(self):
        server = WorkbenchServer(("127.0.0.1", 0), self.directory)
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        base = f"http://127.0.0.1:{server.server_port}"

        def post(path, data, token=server.workspace_token, content_type="application/json", extra=None):
            body = json.dumps(data).encode() if isinstance(data, dict) else data
            headers = {"Content-Type": content_type, "X-Workspace-Token": token, **(extra or {})}
            request = urllib.request.Request(base + path, body, headers, method="POST")
            with urllib.request.urlopen(request) as response:
                return json.load(response)

        try:
            with self.assertRaises(urllib.error.HTTPError) as denied:
                post("/api/accounts", {"name": "错误来源"}, token="wrong-token")
            self.assertEqual(denied.exception.code, 403)
            account_id = post("/api/accounts", {"name": "HTTP 测试账号"})["id"]
            body = (b'--boundary\r\nContent-Disposition: form-data; name="files"; filename="image.png"\r\n'
                    b'Content-Type: image/png\r\n\r\n' + PNG_TWO + b'\r\n--boundary--\r\n')
            self.assertEqual(post("/api/import", body, content_type="multipart/form-data; boundary=boundary")["count"], 1)
            draft = self.store.state()["drafts"][0]
            post(f'/api/drafts/{draft["id"]}', {**draft, "account_id": account_id})
            task_id = post(f'/api/drafts/{draft["id"]}/queue', {})["id"]
            post("/api/receipts", {"task_id": task_id, "url": "https://www.douyin.com/video/123",
                                  "published_at": "2026-11-04T10:00:00+08:00", "status": "reviewing"})
            post("/api/receipts/upload", body, content_type="multipart/form-data; boundary=boundary", extra={"X-Task-Id": task_id})
            export = urllib.request.Request(base + "/api/receipts/export",
                                            headers={"X-Workspace-Token": server.workspace_token})
            with urllib.request.urlopen(export) as response:
                exported = response.read()
            with zipfile.ZipFile(io.BytesIO(exported)) as archive:
                self.assertIn("发布回执.html", archive.namelist())
            receipt = self.store.state()["receipts"][0]
            self.assertEqual(len(receipt["screenshots"]), 1)
            self.assertEqual(receipt["status"], "reviewing")
            self.assertEqual(self.store.state()["tasks"][0]["status"], "recorded")
        finally:
            server.shutdown()
            server.server_close()
            thread.join(timeout=5)


if __name__ == "__main__":
    unittest.main()
