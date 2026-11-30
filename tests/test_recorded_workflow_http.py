"""Verify the recorded import/copy workflow through the real local HTTP API."""

import base64
import io
import json
import tempfile
import threading
import unittest
import zipfile
from datetime import datetime, timedelta
from pathlib import Path
from urllib.error import HTTPError
from urllib.request import Request, urlopen

from server import WorkbenchServer


PNG = base64.b64decode("iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mNk+A8AAQUBAScY42YAAAAASUVORK5CYII=")


class RecordedWorkflowHTTPTests(unittest.TestCase):
    def setUp(self):
        root = Path(__file__).resolve().parents[1] / "output" / "tests"
        root.mkdir(parents=True, exist_ok=True)
        self.temporary = tempfile.TemporaryDirectory(dir=root)
        self.directory = Path(self.temporary.name)
        self.server = WorkbenchServer(("127.0.0.1", 0), self.directory)
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()
        self.base = f"http://127.0.0.1:{self.server.server_port}"
        self.token = self.state()["workspace_token"]

    def tearDown(self):
        self.server.shutdown()
        self.server.server_close()
        self.thread.join(timeout=5)
        self.temporary.cleanup()

    def request(self, path, data=None, *, method="POST", headers=None, expected=200):
        request_headers = {"X-Workspace-Token": getattr(self, "token", ""), **(headers or {})}
        if isinstance(data, bytes):
            body = data
        elif data is None:
            body = None
        else:
            body = json.dumps(data).encode("utf-8")
            request_headers["Content-Type"] = "application/json"
        request = Request(self.base + path, body, request_headers, method=method)
        try:
            response = urlopen(request, timeout=15)
        except HTTPError as exc:
            response = exc
        with response:
            payload = response.read()
            self.assertEqual(response.status, expected, payload.decode("utf-8", errors="replace")[:500])
            return json.loads(payload) if response.headers.get_content_type() == "application/json" else payload

    def state(self):
        return self.request("/api/state", method="GET")

    def upload(self, path, files):
        boundary = "recorded-workflow-boundary"
        parts = []
        for name, body in files:
            parts.append((f'--{boundary}\r\nContent-Disposition: form-data; name="files"; filename="{name}"\r\nContent-Type: application/octet-stream\r\n\r\n'.encode()
                          + body + b"\r\n"))
        parts.append(f"--{boundary}--\r\n".encode())
        return self.request(path, b"".join(parts), headers={"Content-Type": f"multipart/form-data; boundary={boundary}"})

    def import_preview(self, preview):
        return self.request(f'/api/v2/imports/{preview["id"]}/commit', {"groups": preview["groups"]})["ids"]

    def work(self, work_id):
        return next(item for item in self.state()["drafts"] if item["id"] == work_id)

    def test_directory_and_zip_default_to_one_file_per_work_with_recorded_copy_defaults(self):
        for mode in ("directory", "zip"):
            with self.subTest(mode=mode):
                files = [(f"{mode}/10-城市片刻#城市#生活.png", PNG), (f"{mode}/2-周末散步#日常#生活.png", PNG)]
                before = len(self.state()["drafts"])
                if mode == "zip":
                    output = io.BytesIO()
                    with zipfile.ZipFile(output, "w") as archive:
                        for name, body in files:
                            archive.writestr(name, body)
                    uploaded = [("materials.zip", output.getvalue())]
                else:
                    uploaded = files
                preview = self.upload("/api/v2/imports", uploaded)
                self.assertEqual(preview["grouping"], "file")
                self.assertEqual(len(preview["groups"]), 2)
                self.assertTrue(all(len(group["file_ids"]) == 1 for group in preview["groups"]))
                ids = self.import_preview(preview)
                works = [self.work(work_id) for work_id in ids]
                self.assertEqual(len(self.state()["drafts"]), before + 2)
                self.assertEqual([work["title"] for work in works], ["", ""])
                self.assertEqual([work["body"] for work in works], ["2-周末散步", "10-城市片刻"])
                self.assertEqual([work["tags"] for work in works], [["日常", "生活"], ["城市", "生活"]])
                for work in works:
                    self.assertNotIn("platform_title", work)
                    self.assertEqual(work["music_category"], "卡点")
                    self.assertEqual(work["publication"], {"mode": "immediate"})
                    self.assertEqual(work["kind"], "image")
                    self.assertEqual(len(work["assets"]), 1)
                    self.assertEqual(work["source_name"], work["assets"][0]["source_path"])
                    self.assertIn("#", work["original_name"])

    def test_caption_only_mapping_leaves_title_empty_and_submission_is_separate_from_requested_day(self):
        source = "素材/原始本地名称#旧话题.png"
        work_id = self.import_preview(self.upload("/api/v2/imports", [(source, PNG)]))[0]
        account_id = self.request("/api/v2/accounts", {"name": "测试账号"})["id"]
        self.assertEqual(self.work(work_id)["title"], "")
        current = datetime.fromisoformat(self.state()["platform_scheduling"]["now"])
        requested_day = (current + timedelta(days=3)).date().isoformat()
        self.request(f"/api/v2/works/{work_id}", {
            "expected_revision": self.work(work_id)["revision"], "account_id": account_id,
            "publication": {"mode": "platform_scheduled", "date": requested_day},
        }, method="PATCH")
        mapping = self.upload("/api/v2/title-mappings", [("caption.csv", f"素材路径,文案\n{source},替换后的发布文案#新话题#生活\n".encode())])["rows"][0]
        self.assertNotIn("title", mapping)
        self.assertNotIn("platform_title", mapping)
        self.assertEqual(mapping["source"], source)
        self.assertEqual(mapping["body"], "替换后的发布文案")
        self.assertEqual(mapping["tags"], ["新话题", "生活"])
        preview = self.request("/api/v2/works/batch-preview", {"items": [{
            "id": work_id, "expected_revision": self.work(work_id)["revision"],
            "changes": {"body": mapping["body"], "tags": mapping["tags"]},
        }]})
        self.assertEqual(preview["items"][0]["after"]["title"], "")
        self.request("/api/v2/works/batch-apply", {"preview_id": preview["preview_id"], "idempotency_key": "caption-batch"})
        saved = self.work(work_id)
        self.assertEqual(saved["title"], "")
        self.assertEqual(saved["body"], "替换后的发布文案")
        self.assertEqual(saved["tags"], ["新话题", "生活"])
        self.assertNotIn("platform_title", saved)
        task_id = self.request("/api/v2/publication-plans", {
            "work_id": work_id, "expected_revision": saved["revision"], "idempotency_key": "recorded-plan",
        })["id"]
        submitted_at = current.isoformat(timespec="seconds")
        receipt_id = self.request("/api/v2/receipts", {"task_id": task_id, "submitted_at": submitted_at,
                                  "status": "submitted", "requested_publish_date": "2099-01-01"})["id"]
        state = self.state()
        receipt = next(item for item in state["receipts"] if item["id"] == receipt_id)
        self.assertEqual(receipt["submitted_at"], submitted_at)
        self.assertEqual(receipt["requested_publish_date"], requested_day)
        self.assertEqual(receipt["snapshot"]["platform_title"], "")
        self.assertEqual(receipt["snapshot"]["description_body"], "替换后的发布文案")
        self.assertEqual(receipt["status"], "submitted")
        self.assertEqual(receipt["url"], "")
        self.assertEqual(receipt["screenshots"], [])
        self.assertTrue(receipt["receipt_complete"])
        self.assertTrue(receipt["evidence_complete"])
        self.assertEqual(receipt["source"], "manual")
        self.assertEqual(len(state["tasks"]), 1)
        self.assertEqual(state["tasks"][0]["status"], "recorded")
        self.assertFalse(self.work(work_id)["locked"])


if __name__ == "__main__":
    unittest.main()
