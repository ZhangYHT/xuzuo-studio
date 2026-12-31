import http.client
import json
from contextlib import closing
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Thread
from unittest import TestCase
from uuid import uuid4

from server import WorkbenchServer


class RuntimeControlsTests(TestCase):
    def setUp(self):
        output = Path(__file__).resolve().parents[1] / "output" / "tests"
        output.mkdir(parents=True, exist_ok=True)
        workspace = self.enterContext(TemporaryDirectory(prefix="runtime-controls-", dir=output))
        self.server = self.enterContext(WorkbenchServer(("127.0.0.1", 0), Path(workspace),
                                                        publisher_factory=lambda _: None, start_workers=False))
        thread = Thread(target=self.server.serve_forever, daemon=True)
        thread.start()
        self.addCleanup(thread.join, 5)
        self.addCleanup(self.server.shutdown)

    def request(self, method, path, data=None):
        with closing(http.client.HTTPConnection("127.0.0.1", self.server.server_port, timeout=5)) as client:
            headers = {"Content-Type": "application/json", "X-Workspace-Token": self.server.workspace_token}
            client.request(method, path, body=json.dumps(data) if data is not None else None, headers=headers)
            response = client.getresponse()
            return response.status, json.loads(response.read())

    def test_music_categories_are_published_for_the_editor_dropdown(self):
        status, body = self.request("GET", "/api/v4/music-categories")
        self.assertEqual(status, 200)
        self.assertEqual(body["categories"][0], "推荐")
        self.assertIn("卡点", body["categories"])
        self.assertEqual(body["categories"], list(dict.fromkeys(body["categories"])))

    def test_isolated_runtime_rejects_submission_grants(self):
        store = self.server.store
        account = store.add_account({"name": "隔离账号"})
        store.integration.bind_account(account, {"expected_revision": 1, "handle": "runtime_fixture"})
        asset = uuid4().hex
        store.register_assets([{"id": asset, "file": f"{asset}.png", "name": "测试.png", "mime": "image/png"}])
        work = store.create_work({"title": "隔离稿", "account_id": account, "asset_ids": [asset]})
        plan = store.create_plan({"work_id": work["id"], "expected_revision": work["revision"],
                                  "idempotency_key": uuid4().hex})["id"]
        original = store.publication_queue("processing")["items"][0]
        target = {"work_id": work["id"], "account_id": account, "expected_revision": work["revision"]}

        for mode in ("starting", "isolated"):
            self.server.dispatch_mode = mode
            start = {"expected_revision": original["control_revision"]}
            cases = (
                ("/api/v2/executor", {"enabled": True}),
                (f"/api/v2/publication-plans/{plan}/start", start),
                ("/api/v2/publication-plans/batch/start", {"items": [{"id": plan, **start}]}),
                (f"/api/v2/publication-plans/{plan}/resume", start),
                (f"/api/v2/publication-plans/{plan}/publish-now", start),
                (f"/api/tasks/{plan}", {"status": "ready"}),
                ("/api/v3/publication-batches", {"targets": [target], "start": True}),
                ("/api/v4/native-arrangements", {"operation_id": uuid4().hex, "targets": [target]}),
            )
            for path, body in cases:
                with self.subTest(mode=mode, path=path):
                    status, result = self.request("POST", path, body)
                    self.assertEqual((status, result["code"]), (409, "dispatch_unavailable"))
            self.assertEqual(self.request("GET", "/api/v4/workspace-changes")[1]["dispatch_mode"], mode)
        self.assertEqual(store.publication_queue("processing")["items"], [original])
        self.assertIsNone(store.claim_execution())
        status, runtime = self.request("GET", "/api/v4/runtime-settings")
        self.assertEqual(status, 200)
        self.assertEqual(runtime["dispatch_mode"], "isolated")
        self.assertFalse(runtime["dispatch_enabled"])
        self.assertNotIn("workspace_token", runtime)
        self.assertNotIn("token", runtime["collection"])

    def test_collection_configuration_is_revision_checked_and_keeps_clean_projection(self):
        before = self.request("GET", "/api/v4/runtime-settings")[1]["collection"]
        update = {"endpoint": "https://sync.test", "enabled": False, "expected_revision": before["revision"]}
        self.assertEqual(self.request("POST", "/api/v2/integration/config", update)[0], 200)
        status, result = self.request("POST", "/api/v2/integration/config", update)
        self.assertEqual((status, result["code"]), (409, "revision_conflict"))
        actual = self.request("GET", "/api/v4/runtime-settings")[1]["collection"]
        self.assertEqual(actual["endpoint"], "https://sync.test")
        self.assertEqual(actual["revision"], before["revision"] + 1)
        self.assertFalse(actual["credential_saved"])
