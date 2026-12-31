"""Preview creation retries reuse one staged import across response loss."""

from concurrent.futures import ThreadPoolExecutor
import json
import os
from pathlib import Path
import shutil
import tempfile
import threading
import unittest
from unittest.mock import patch
from urllib.error import HTTPError
from urllib.request import Request, urlopen

from server import Handler, WorkbenchServer
from test_import_http import png


class ImportRetryTests(unittest.TestCase):
    def setUp(self):
        root = Path(__file__).resolve().parents[1] / "output/tests"
        root.mkdir(parents=True, exist_ok=True)
        self.temporary = tempfile.TemporaryDirectory(prefix="import-retry-", dir=root)
        self.directory = Path(self.temporary.name)
        self.start()

    def start(self):
        self.server = WorkbenchServer(("127.0.0.1", 0), self.directory, start_workers=False)
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()
        self.base = f"http://127.0.0.1:{self.server.server_port}"

    def stop(self):
        self.server.shutdown()
        self.server.server_close()
        self.thread.join(5)

    def tearDown(self):
        self.stop()
        self.temporary.cleanup()

    def upload(self, key="fixture-import", red=7):
        boundary = "fixture-import-boundary"
        body = (f'--{boundary}\r\nContent-Disposition: form-data; name="files"; filename="fixture.png"\r\n'
                'Content-Type: application/octet-stream\r\n\r\n').encode() + png(red) + f"\r\n--{boundary}--\r\n".encode()
        request = Request(self.base + "/api/v2/imports", body, {"Content-Type": "multipart/form-data; boundary=" + boundary,
            "X-Workspace-Token": self.server.workspace_token, "X-Import-Key": key}, method="POST")
        with urlopen(request) as response:
            return json.load(response)

    def post(self, path, data=None):
        request = Request(self.base + path, json.dumps(data or {}).encode(),
            {"Content-Type": "application/json", "X-Workspace-Token": self.server.workspace_token}, method="POST")
        with urlopen(request) as response:
            return json.load(response)

    def commit(self, preview):
        return self.post(f'/api/v2/imports/{preview["id"]}/commit', {"groups": preview["groups"]})

    def test_preview_file_read_is_locked_but_http_response_does_not_block_commit(self):
        preview = self.upload()
        staged = self.server.media.staging / preview["id"] / preview["files"][0]["file"]
        url = preview["files"][0]["preview_url"]
        reading, finish_reading = threading.Event(), threading.Event()
        sending, finish_sending = threading.Event(), threading.Event()
        original_read, original_reply = Path.read_bytes, Handler.reply

        def read(path):
            if path == staged and not reading.is_set():
                with path.open("rb") as stream:
                    reading.set()
                    if not finish_reading.wait(10):
                        raise TimeoutError("Preview read was never released")
                    return stream.read()
            return original_read(path)

        def reply(handler, *args, **kwargs):
            if handler.path == url:
                sending.set()
                if not finish_sending.wait(10):
                    raise TimeoutError("Preview response was never released")
            return original_reply(handler, *args, **kwargs)

        def get():
            request = Request(self.base + url, headers={"X-Workspace-Token": self.server.workspace_token})
            with urlopen(request, timeout=15) as response:
                return response.read()

        with patch.object(Path, "read_bytes", read), patch.object(Handler, "reply", reply), ThreadPoolExecutor(max_workers=2) as pool:
            fetch = pool.submit(get)
            try:
                self.assertTrue(reading.wait(5))
                lock = self.server.media.lock
                unlocked = lock.acquire(blocking=False)
                if unlocked:
                    lock.release()
                self.assertFalse(unlocked, "Staging cleanup can race the preview reader")
                finish_reading.set()
                self.assertTrue(sending.wait(5))
                self.assertEqual(pool.submit(self.commit, preview).result(timeout=5)["count"], 1)
            finally:
                finish_reading.set()
                finish_sending.set()
            self.assertEqual(fetch.result(timeout=5), png(7))
        self.assertFalse(staged.parent.exists())

    def test_committed_import_survives_a_sharing_violation_and_expiry_retries_cleanup(self):
        preview = self.upload()
        staging = self.server.media.staging
        busy = staging / preview["id"]
        other = staging / self.upload(key="other-expired")["id"]
        remove = shutil.rmtree

        def busy_until_released(path):
            if path == busy:
                error = PermissionError("Fixture sharing violation")
                error.winerror = 32
                raise error
            return remove(path)

        with patch.object(shutil, "rmtree", busy_until_released):
            confirmed = self.commit(preview)
            self.assertEqual(confirmed["count"], 1)
            self.assertEqual(self.commit(preview), confirmed)
            self.assertEqual(len(self.server.store.state()["drafts"]), 1)
            self.assertTrue(busy.exists())
            with self.assertRaises(HTTPError) as closed:
                self.upload()
            self.assertEqual(closed.exception.code, 409)
            for directory in (busy, other):
                os.utime(directory, (1, 1))
            self.upload(key="next-with-busy")
            self.assertTrue(busy.exists())
            self.assertFalse(other.exists())
        self.upload(key="next-after-release")
        self.assertFalse(busy.exists())

    def test_sharing_error_before_commit_fails_and_the_same_preview_can_be_retried(self):
        preview = self.upload()
        error = PermissionError("Fixture locked source")
        error.winerror = 32
        with patch.object(self.server.media, "_save_preview_asset", side_effect=error), self.assertRaises(HTTPError) as failed:
            self.commit(preview)
        self.assertEqual(failed.exception.code, 500)
        self.assertEqual(len(self.server.store.state()["drafts"]), 0)
        self.assertEqual(self.commit(preview)["count"], 1)

    def test_cleanup_access_denied_is_reported_even_after_commit(self):
        preview = self.upload()
        error = PermissionError("Fixture ACL denial")
        error.winerror = 5
        with patch.object(shutil, "rmtree", side_effect=error), self.assertRaises(HTTPError) as failed:
            self.commit(preview)
        self.assertEqual(failed.exception.code, 500)
        self.assertEqual(self.commit(preview)["count"], 1)
        self.assertEqual(len(self.server.store.state()["drafts"]), 1)

    def test_lost_preview_response_replays_one_directory_after_restart(self):
        first = self.upload()
        self.stop()
        self.start()
        second = self.upload()
        self.assertEqual(first["id"], second["id"])
        self.assertEqual(len(list(self.server.media.staging.iterdir())), 1)
        result = self.post(f'/api/v2/imports/{first["id"]}/commit', {"groups": first["groups"], "categories": [["空目录"]]})
        self.assertEqual(result["count"], 1)
        self.assertEqual(len(self.server.store.state()["drafts"]), 1)

    def test_changed_bytes_cannot_reuse_a_preview_creation_key(self):
        first = self.upload()
        with self.assertRaises(HTTPError) as caught:
            self.upload(red=8)
        self.assertEqual(caught.exception.code, 409)
        self.assertEqual(self.upload()["id"], first["id"])
        self.assertEqual(len(list(self.server.media.staging.iterdir())), 1)

    def test_discarded_or_expired_preview_cannot_replay_as_usable(self):
        first = self.upload()
        self.post(f'/api/v2/imports/{first["id"]}/discard')
        with self.assertRaises(HTTPError) as discarded:
            self.upload()
        self.assertEqual(discarded.exception.code, 409)
        second = self.upload(key="fixture-expired")
        manifest_path = self.server.media.staging / second["id"] / "manifest.json"
        manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
        manifest["created_at"] = 0
        manifest_path.write_text(json.dumps(manifest), encoding="utf-8")
        with self.assertRaises(HTTPError) as expired:
            self.upload(key="fixture-expired")
        self.assertEqual(expired.exception.code, 409)


if __name__ == "__main__":
    unittest.main()
