"""Run real browser controls against an isolated, localhost-only fake platform."""

import base64
from datetime import datetime, timedelta
from http.client import HTTPConnection
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
from pathlib import Path
import tempfile
import threading
import unittest
from urllib.parse import urlsplit

from server import WorkbenchServer
from workbench.douyin import DouyinPublisher
from workbench.execution import ExecutionWorker
from workbench.publication import LOCAL_TIMEZONE


ROOT = Path(__file__).resolve().parents[1]
PNG = base64.b64decode("iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mNk+A8AAQUBAScY42YAAAAASUVORK5CYII=")


class FakePlatform(BaseHTTPRequestHandler):
    def do_GET(self):
        route = urlsplit(self.headers.get("Referer", "")).path.strip("/").split("/")[0]
        own_route = urlsplit(self.path).path.strip("/").split("/")[0]
        identity = self.server.identities.get(route or own_route, self.server.identities["simulation-0"])
        if urlsplit(self.path).path == "/web/api/media/user/info/":
            body = json.dumps({"status_code": 0, "user": identity}).encode("utf-8")
            content_type = "application/json; charset=utf-8"
        else:
            html = (ROOT / "tests/fixtures/douyin.html").read_text(encoding="utf-8")
            html = html.replace("fixture_sec_uid", identity["sec_uid"]).replace("fixture_handle", identity["unique_id"])
            body, content_type = html.encode("utf-8"), "text/html; charset=utf-8"
        self.send_response(200)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_POST(self):
        self.server.submissions.append(json.loads(self.rfile.read(int(self.headers["Content-Length"]))))
        self.send_response(204)
        self.end_headers()

    def log_message(self, *args):
        pass


class SerialPublicationSimulationTests(unittest.TestCase):
    def test_three_fictitious_accounts_image_video_and_scheduled_submission(self):
        test_root = ROOT / "output/tests"
        test_root.mkdir(parents=True, exist_ok=True)
        with tempfile.TemporaryDirectory(prefix="serial-publication-", dir=test_root) as temporary:
            directory = Path(temporary)
            platform = ThreadingHTTPServer(("127.0.0.1", 0), FakePlatform)
            platform.identities = {f"simulation-{index}": {"sec_uid": f"simulation_sec_uid_{index}",
                "unique_id": f"simulation_handle_{index}", "nickname": f"虚构模拟账号{index}"} for index in range(3)}
            platform.submissions = []
            platform_thread = threading.Thread(target=platform.serve_forever, daemon=True)
            platform_thread.start()
            active, maximum, preview_frames, previews_checked = 0, 0, 0, 0
            feedback_errors, observed_phases, routes = [], {}, {}
            server = None

            def api(path, *, token=True):
                connection = HTTPConnection("127.0.0.1", server.server_port, timeout=10)
                try:
                    headers = {"X-Workspace-Token": server.workspace_token} if token else {}
                    connection.request("GET", path, headers=headers)
                    response = connection.getresponse()
                    return response.status, dict(response.getheaders()), response.read()
                finally:
                    connection.close()

            def factory(plan):
                delegate = DouyinPublisher(directory / "profiles", channel="msedge", headless=True,
                    timeout_ms=3000, base_url=f"http://127.0.0.1:{platform.server_port}/{routes[plan['account_id']]}",
                    action_delay_min_ms=0, action_delay_max_ms=0)

                class Publisher:
                    def publish(inner, snapshot, **callbacks):
                        nonlocal active, maximum, preview_frames, previews_checked
                        active += 1
                        maximum = max(maximum, active)
                        stage_callback, preview_callback = callbacks["on_stage"], callbacks["on_preview"]

                        def stage(phase):
                            result = stage_callback(phase)
                            observed_phases.setdefault(plan["attempt_id"], []).append(phase)
                            other = ExecutionWorker(server.store, server.browsers,
                                publisher_factory=lambda other_plan: self.fail("Concurrent claim reached a publisher"))
                            if other.tick():
                                raise AssertionError("A second worker claimed another account during publication")
                            return result

                        def preview(frame):
                            nonlocal preview_frames, previews_checked
                            preview_callback(frame)
                            if frame is None:
                                return
                            try:
                                monitor = server.worker.monitor.state()
                                path = f"/api/v2/execution/preview?attempt_id={plan['attempt_id']}&revision={monitor['preview_revision']}"
                                status, headers, image = api(path)
                                self.assertEqual(status, 200)
                                self.assertEqual(headers["Content-Type"], "image/jpeg")
                                self.assertTrue(image.startswith(b"\xff\xd8"))
                                self.assertIn("no-store", headers["Cache-Control"])
                                preview_frames += 1
                                if previews_checked == 0:
                                    self.assertEqual(api(path, token=False)[0], 403)
                                    self.assertEqual(api("/api/v2/execution/preview?attempt_id=" + "0" * 32)[0], 404)
                                    self.assertEqual(api(f"/api/v2/execution/preview?attempt_id={plan['attempt_id']}&revision=0")[0], 409)
                                    previews_checked += 1
                            except Exception as error:
                                feedback_errors.append(type(error).__name__ + " " + str(error))

                        try:
                            return delegate.publish(snapshot, **{**callbacks, "on_stage": stage, "on_preview": preview})
                        finally:
                            active -= 1

                return Publisher()

            try:
                server = WorkbenchServer(("127.0.0.1", 0), directory, publisher_factory=factory, start_workers=False)
                server_thread = threading.Thread(target=server.serve_forever, daemon=True)
                server_thread.start()
                server.store.configure_execution({"action_delay_min_ms": 0, "action_delay_max_ms": 0,
                    "post_delay_min_seconds": 0, "post_delay_max_seconds": 0, "preview_enabled": True})
                image = server.media.save("生成模拟图.png", PNG)
                video = server.media.save("生成模拟视频.mp4", (ROOT / "tests/fixtures/native-preview.mp4").read_bytes())
                server.store.register_assets([image, video])
                works = [server.store.create_work({"title": "手填视频标题" if kind == "video" else "", "kind": kind,
                    "body": f"生成模拟{kind}", "tags": ["测试", "演示"], "asset_ids": [asset["id"]],
                    "music_category": "卡点", "category_path": ["模拟分类", kind]})
                    for kind, asset in (("image", image), ("video", video))]
                accounts = []
                for index in range(3):
                    account = server.store.add_account({"name": f"虚构模拟账号{index}"})
                    identity = platform.identities[f"simulation-{index}"]
                    server.store.integration.bind_account(account, {"expected_revision": 1,
                        "handle": identity["unique_id"]})
                    routes[account] = f"simulation-{index}"
                    accounts.append(account)
                tomorrow = (datetime.now(LOCAL_TIMEZONE) + timedelta(days=1)).date().isoformat()
                works[0] = server.store.update_draft(works[0]["id"], {"expected_revision": works[0]["revision"],
                    "publication": {"mode": "platform_scheduled", "date": tomorrow}})
                targets = [{"work_id": works[0]["id"], "expected_revision": works[0]["revision"], "account_id": accounts[0]},
                    {"work_id": works[0]["id"], "expected_revision": works[0]["revision"], "account_id": accounts[1]},
                    {"work_id": works[1]["id"], "expected_revision": 1, "account_id": accounts[2]}]
                batch = server.store.create_batch({"targets": targets, "idempotency_key": "three-fictitious-targets", "start": True})
                self.assertEqual(batch["succeeded"], 3)
                for index in range(3):
                    self.assertTrue(server.worker.tick())
                    self.assertEqual(server.worker.monitor.state()["status"], "completed")
                    self.assertFalse(server.worker.monitor.state()["preview_available"])
                self.assertFalse(server.worker.tick())
                state = server.store.state()
                self.assertEqual(len(state["receipts"]), 3)
                self.assertEqual({task["status"] for task in state["tasks"]}, {"recorded"})
                image_plans = [task for task in state["tasks"] if task["snapshot"]["kind"] == "image"]
                self.assertEqual(len(image_plans), 2)
                self.assertEqual({task["draft_id"] for task in image_plans}, {works[0]["id"]})
                self.assertEqual({task["account_id"] for task in image_plans}, set(accounts[:2]))
                self.assertEqual([event["kind"] for event in platform.submissions], ["image", "image", "video"])
                for event in platform.submissions:
                    if event["kind"] == "image":
                        self.assertEqual((event["title"], event["shortTitleFocus"]), ("", 0))
                    else:
                        self.assertEqual(event["title"], "手填视频标题")
                        self.assertGreater(event["shortTitleFocus"], 0)
                    self.assertEqual(event["caption"], f"生成模拟{event['kind']}\n#测试 #演示")
                self.assertEqual([event["clicks"] for event in platform.submissions], [1, 1, 1])
                self.assertTrue(all(event["category"] == "卡点" and event["music"] == "Fixture Beat" for event in platform.submissions[:2]))
                self.assertEqual(platform.submissions[2]["music"], "")
                for event in platform.submissions[:2]:
                    self.assertEqual(event["when"], "scheduled")
                    self.assertTrue(event["at"].startswith(tomorrow))
                self.assertEqual(platform.submissions[2]["when"], "immediate")
                self.assertEqual(maximum, 1)
                self.assertEqual(feedback_errors, [])
                self.assertGreaterEqual(preview_frames, 3)
                self.assertEqual(previews_checked, 1)
                expected = ["checking_identity", "uploading", "filling", "music", "scheduling", "verifying", "submitting"]
                self.assertEqual(list(observed_phases.values()), [expected, expected, [phase for phase in expected if phase != "music"]])
                print(json.dumps({"simulation": "localhost_dom", "fictitious_accounts": 3, "works": 2,
                    "submitted": 3, "maximum_concurrent_publications": maximum, "preview_frames_checked": preview_frames,
                    "scheduled_submissions": 2, "cross_account_claim_denied": True,
                    "preview_authenticated_and_attempt_owned": True, "frames_cleared_after_success": True}))
            finally:
                if server is not None:
                    server.shutdown()
                    server.server_close()
                    server_thread.join(timeout=5)
                platform.shutdown()
                platform.server_close()
                platform_thread.join(timeout=5)


if __name__ == "__main__":
    unittest.main()
