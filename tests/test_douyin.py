"""Real browser interactions against a fictitious, localhost-only creator page."""

from datetime import datetime, timedelta
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import importlib.util
import json
import os
from pathlib import Path
import socket
import subprocess
import tempfile
import threading
import time
import unittest
from unittest.mock import patch
from urllib.request import urlopen
from urllib.parse import urlsplit

from workbench.douyin import DouyinPublisher, LOCAL_TIMEZONE
from workbench.publisher_types import PublicationPaused, SubmissionUncertain


ROOT = Path(__file__).resolve().parents[1]
HAS_PLAYWRIGHT = importlib.util.find_spec("playwright") is not None
FIXTURE = Path(__file__).with_name("fixtures") / "douyin.html"


class Handler(BaseHTTPRequestHandler):
    def do_GET(self):
        if urlsplit(self.path).path == "/web/api/media/user/info/":
            scenario = urlsplit(self.headers.get("Referer", "")).path.split("/")[1]
            user = {"sec_uid": "fixture_sec_uid", "unique_id": "fixture_handle", "nickname": "虚构测试账号"}
            if scenario == "wrong-identity":
                user.update(sec_uid="wrong_uid", unique_id="wrong_handle")
            body = json.dumps({"status_code": 0, "user_info": None, "user": user}).encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "application/json;charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
            return
        body = FIXTURE.read_bytes() if self.path != "/manage" else "<h1>内容管理</h1><a href='https://www.douyin.com/note/999'>旧作品</a>".encode("utf-8")
        self.send_response(200)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_POST(self):
        event = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        self.server.events.append(event)
        self.send_response(204)
        self.end_headers()

    def log_message(self, *args):
        pass


class ValidationTests(unittest.TestCase):
    def test_missing_identity_stops_before_launch_or_asset_access(self):
        publisher = DouyinPublisher(ROOT / "output" / "unused-fixture-profiles")
        with self.assertRaises(PublicationPaused) as caught:
            publisher.publish({}, account_id="fixture", expected_identity={})
        self.assertEqual(caught.exception.code, "identity_missing")

    def test_fixture_and_cdp_addresses_are_restricted(self):
        for arguments in ({"base_url": "https://example.org"}, {"cdp_endpoint": "http://example.org:9222"}, {"cdp_endpoint": "http://user:secret@127.0.0.1:9222"}):
            with self.assertRaises(ValueError):
                DouyinPublisher(ROOT / "output" / "unused-fixture-profiles", **arguments)


@unittest.skipUnless(HAS_PLAYWRIGHT, "Install the project's Playwright publishing dependency to run browser fixtures")
class BrowserFixtureTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.http = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        cls.http.events = []
        cls.thread = threading.Thread(target=cls.http.serve_forever, daemon=True)
        cls.thread.start()

    @classmethod
    def tearDownClass(cls):
        cls.http.shutdown()
        cls.http.server_close()
        cls.thread.join()

    def setUp(self):
        directory = ROOT / "output" / "tests"
        directory.mkdir(parents=True, exist_ok=True)
        self.temp = tempfile.TemporaryDirectory(dir=directory)
        self.root = Path(self.temp.name)
        self.http.events.clear()
        self.images = [self.root / name for name in ("fixture-one.png", "fixture-two.png")]
        for image in self.images:
            # Valid 1x1 PNG; no real user material or account identifiers.
            import base64
            image.write_bytes(base64.b64decode("iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mP8/x8AAwMCAO+jWmcAAAAASUVORK5CYII="))

    def tearDown(self):
        self.temp.cleanup()

    def publisher(self, scenario="success", cls=DouyinPublisher):
        return cls(self.root / "profiles", channel="msedge", headless=True, timeout_ms=1500,
                   base_url=f"http://127.0.0.1:{self.http.server_port}/{scenario}")

    def snapshot(self, kind="image", **values):
        files = self.images
        if kind == "video":
            video = self.root / "fixture-video.mp4"
            video.write_bytes(b"fixture video placeholder; the fake DOM does not decode media")
            files = [video]
        return {"kind": kind, "body": "虚构投稿正文", "tags": ["测试", "演示"], "platform_title": "",
                "assets": [{"path": str(path)} for path in files], "music_category": "卡点", "music_name": "",
                "publication": {"mode": "immediate"}, **values}

    def run_publish(self, publisher=None, snapshot=None, **arguments):
        return (publisher or self.publisher()).publish(snapshot or self.snapshot(), account_id="fictional-account",
            expected_identity={"sec_uid": "fixture_sec_uid", "handle": "fixture_handle"}, **arguments)

    def test_image_order_copy_category_and_explicit_success(self):
        stages = []
        result = self.run_publish(on_stage=stages.append)
        self.assertEqual(stages, ["checking_identity", "uploading", "filling", "music", "scheduling", "verifying", "submitting"])
        event = self.http.events[0]
        self.assertEqual(event["files"], [image.name for image in self.images])
        self.assertEqual(event["caption"], "虚构投稿正文\n#测试 #演示")
        self.assertEqual(event["title"], "")
        self.assertEqual((event["category"], event["music"], event["clicks"]), ("卡点", "Fixture Beat", 1))
        self.assertEqual(result["evidence"]["kind"], "success_toast")
        self.assertEqual(result["evidence"]["text"], "发布成功")
        self.assertNotIn("url", result, "An old management-row link is not this publication's URL")

    def test_video_entry_and_scheduled_minute_are_read_back(self):
        scheduled = (datetime.now(LOCAL_TIMEZONE) + timedelta(days=2)).replace(hour=12, minute=34, second=0, microsecond=0)
        snapshot = self.snapshot("video", platform_title="可选短标题", music_name="Fixture Beat",
            publication={"mode": "platform_scheduled", "date": scheduled.date().isoformat()})
        result = self.run_publish(snapshot=snapshot, platform_publish_at=scheduled.isoformat())
        self.assertEqual(self.http.events[0]["kind"], "video")
        self.assertEqual(self.http.events[0]["music"], "")
        self.assertIsNone(result["selected_music"])
        self.assertEqual(self.http.events[0]["at"], scheduled.strftime("%Y-%m-%dT%H:%M"))
        self.assertEqual(result["platform_publish_at"], scheduled.isoformat(timespec="seconds"))

    def test_scheduling_callback_refreshes_the_same_day_minute_before_filling(self):
        initial = (datetime.now(LOCAL_TIMEZONE) + timedelta(days=1)).replace(hour=12, minute=0, second=0, microsecond=0)
        refreshed = initial.replace(hour=13)
        snapshot = self.snapshot("video", publication={"mode": "platform_scheduled", "date": initial.date().isoformat()})

        def on_stage(stage):
            if stage == "scheduling":
                return {"platform_publish_at": refreshed.isoformat()}

        result = self.run_publish(snapshot=snapshot, platform_publish_at=initial.isoformat(), on_stage=on_stage)
        self.assertEqual(self.http.events[0]["at"], refreshed.strftime("%Y-%m-%dT%H:%M"))
        self.assertEqual(result["platform_publish_at"], refreshed.isoformat(timespec="seconds"))

    def test_invalid_scheduling_callback_values_never_reach_submission(self):
        initial = (datetime.now(LOCAL_TIMEZONE) + timedelta(days=1)).replace(hour=12, minute=0, second=0, microsecond=0)
        snapshot = self.snapshot(publication={"mode": "platform_scheduled", "date": initial.date().isoformat()})
        invalid_values = ((initial + timedelta(days=1)).isoformat(), initial.replace(tzinfo=None).isoformat(),
                          initial.replace(second=30).isoformat(), "not a platform minute")
        for value in invalid_values:
            stages = []

            def on_stage(stage, chosen=value):
                stages.append(stage)
                if stage == "scheduling":
                    return {"platform_publish_at": chosen}

            with self.subTest(value=value), self.assertRaises(PublicationPaused) as caught:
                self.run_publish(snapshot=snapshot, platform_publish_at=initial.isoformat(), on_stage=on_stage)
            self.assertEqual(caught.exception.code, "schedule_invalid")
            self.assertNotIn("submitting", stages)
        self.assertEqual(self.http.events, [])

    def test_expiring_last_minute_of_requested_day_does_not_record_submit_intent(self):
        scheduled = (datetime.now(LOCAL_TIMEZONE) + timedelta(days=1)).replace(hour=23, minute=59, second=0, microsecond=0)
        snapshot = self.snapshot(publication={"mode": "platform_scheduled", "date": scheduled.date().isoformat()})
        expired = False
        stages = []

        class Clock(datetime):
            @classmethod
            def now(cls, timezone=None):
                if expired:
                    return scheduled - timedelta(hours=2) + timedelta(seconds=1)
                return datetime.now(timezone)

        class Publisher(DouyinPublisher):
            def _check_identity(inner, page, expected):
                nonlocal expired
                super()._check_identity(page, expected)
                inner.checks = getattr(inner, "checks", 0) + 1
                if inner.checks == 2:
                    expired = True

        with patch("workbench.douyin.datetime", Clock), self.assertRaises(PublicationPaused) as caught:
            self.run_publish(self.publisher(cls=Publisher), snapshot=snapshot,
                platform_publish_at=scheduled.isoformat(), on_stage=stages.append)
        self.assertEqual(caught.exception.code, "schedule_invalid")
        self.assertNotIn("submitting", stages)
        self.assertEqual(self.http.events, [])

    def test_wrong_identity_and_login_pause_before_upload(self):
        for scenario, code in (("wrong-identity", "identity_mismatch"), ("login", "login_required")):
            with self.subTest(scenario=scenario), self.assertRaises(PublicationPaused) as caught:
                self.run_publish(self.publisher(scenario))
            self.assertEqual(caught.exception.code, code)
        self.assertEqual(self.http.events, [])

    def test_missing_or_unconfirmed_music_never_submits(self):
        for scenario, code in (("missing-music", "music_not_found"), ("wrong-music", "music_unconfirmed")):
            with self.subTest(scenario=scenario), self.assertRaises(PublicationPaused) as caught:
                self.run_publish(self.publisher(scenario))
            self.assertEqual(caught.exception.code, code)
        self.assertEqual(self.http.events, [])

    def test_old_plan_with_named_track_draws_from_its_saved_category(self):
        result = self.run_publish(snapshot=self.snapshot(music_category="推荐", music_name="No Such Fixture Song"))
        self.assertEqual(result["selected_music"], {"name": "Fixture Recommendation", "category": "推荐"})
        self.assertEqual(len(self.http.events), 1)

    def test_cdp_connection_leaves_its_owned_native_browser_and_other_tab_open(self):
        executable = Path(r"C:\Program Files\Google\Chrome\Application\chrome.exe")
        if not executable.is_file():
            self.skipTest("The local Chrome channel is unavailable for the dedicated CDP fixture")
        with socket.socket() as reservation:
            reservation.bind(("127.0.0.1", 0))
            port = reservation.getsockname()[1]
        endpoint = f"http://127.0.0.1:{port}"
        # WINDOWS ACCOUNT-LOCKOUT GUARD (Chromium 541310282): fresh Chrome/Edge profiles may lock the local Windows account. KEEP the disable-features flag.
        process = subprocess.Popen([str(executable), "--disable-features=AutofillAiWalletPrivatePasses", "--headless=new", f"--remote-debugging-port={port}",
            "--remote-debugging-address=127.0.0.1", f"--user-data-dir={self.root / 'cdp-fixture-profile'}",
            "--no-first-run", "--no-default-browser-check", "about:blank"],
            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
            creationflags=subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0)
        try:
            deadline = time.monotonic() + 10
            while True:
                try:
                    with urlopen(endpoint + "/json/list", timeout=1) as response:
                        before = json.load(response)
                    if before:
                        break
                except OSError:
                    if time.monotonic() >= deadline:
                        raise
                time.sleep(0.05)
            # Allow background CDP animation frames to reach Playwright's stability check.
            publisher = DouyinPublisher(self.root / "unused-launch-profiles", headless=True, timeout_ms=5000,
                base_url=f"http://127.0.0.1:{self.http.server_port}/success", cdp_endpoint=endpoint)
            result = self.run_publish(publisher)
            self.assertIn("submitted_at", result)
            with urlopen(endpoint + "/json/list", timeout=2) as response:
                after = json.load(response)
            self.assertTrue({tab["id"] for tab in before if tab["type"] == "page"}.issubset(
                {tab["id"] for tab in after if tab["type"] == "page"}))
            self.assertFalse(any(f"127.0.0.1:{self.http.server_port}/success" in tab["url"] for tab in after),
                "The adapter must close its own publishing tab")
        finally:
            # This endpoint was launched by this test, never a user browser.
            # A browser may delegate its launch process; close that known fixture
            # browser through CDP instead of relying on the launcher PID.
            from playwright.sync_api import Error, sync_playwright
            try:
                with sync_playwright() as playwright:
                    fixture_browser = playwright.chromium.connect_over_cdp(endpoint, timeout=2000)
                    fixture_browser.new_browser_cdp_session().send("Browser.close")
            except Error:
                pass
            if process.poll() is None:
                try:
                    process.wait(timeout=5)
                except subprocess.TimeoutExpired:
                    process.terminate()
            process.wait(timeout=10)

    def test_atomic_submitting_callback_can_prevent_click(self):
        class WorkerDenied(Exception):
            pass

        def on_stage(stage):
            if stage == "submitting":
                raise WorkerDenied()

        with self.assertRaises(WorkerDenied):
            self.run_publish(on_stage=on_stage)
        self.assertEqual(self.http.events, [])

    def test_cancel_check_stops_before_submission(self):
        with self.assertRaises(PublicationPaused) as caught:
            self.run_publish(should_cancel=lambda: True)
        self.assertEqual(caught.exception.code, "cancelled")
        self.assertEqual(self.http.events, [])

    def test_post_click_page_loss_is_uncertain_and_clicks_once(self):
        with self.assertRaises(SubmissionUncertain):
            self.run_publish(self.publisher("disconnected"))
        self.assertEqual(len(self.http.events), 1)
        self.assertEqual(self.http.events[0]["clicks"], 1)

    def test_music_list_is_scrolled_before_a_random_track_is_used(self):
        result = self.run_publish(self.publisher("music-list"), snapshot=self.snapshot(music_category="卡点"))
        event = self.http.events[0]
        self.assertGreater(event["scrolls"], 0)
        self.assertRegex(event["music"], r"^Fixture Beat [1-8]$")
        self.assertEqual(result["selected_music"], {"name": event["music"], "category": "卡点"})

    def test_category_from_the_more_menu_is_used(self):
        result = self.run_publish(snapshot=self.snapshot(music_category="纯音乐"))
        event = self.http.events[0]
        self.assertEqual(event["category"], "纯音乐")
        self.assertGreater(event["menu"], 0)
        self.assertEqual(result["selected_music"]["category"], "纯音乐")
        self.assertTrue(result["selected_music"]["name"])

    def test_unknown_music_category_pauses_with_the_tabs_the_page_offers(self):
        with self.assertRaises(PublicationPaused) as caught:
            self.run_publish(snapshot=self.snapshot(music_category="不存在的分类"))
        self.assertEqual(caught.exception.code, "music_category_missing")
        self.assertIn("推荐", caught.exception.message)
        self.assertEqual(self.http.events, [])

    def test_transient_notice_or_redirect_confirms_submission(self):
        result = self.run_publish(self.publisher("transient"))
        self.assertIn(result["evidence"]["kind"], {"success_toast", "editor_returned"})
        self.assertTrue(result["evidence"]["text"])
        self.assertNotIn("url", result)

    def test_success_is_reported_once_without_an_unmanaged_confirmation_image(self):
        accepted = []
        result = self.run_publish(on_accepted=accepted.append)
        self.assertEqual(accepted, [result])
        self.assertFalse((self.root / "submission-evidence").exists())

    def test_old_success_toast_cannot_complete_a_new_submission(self):
        with self.assertRaises(PublicationPaused) as caught:
            self.run_publish(self.publisher("stale-toast"))
        self.assertEqual(caught.exception.code, "stale_confirmation")
        self.assertEqual(self.http.events, [])

    def test_platform_limit_and_wrong_requested_day_pause_before_browser(self):
        for values, publish_at, code in (({"body": "长" * 1001}, None, "content_too_long"),
                ({"publication": {"mode": "platform_scheduled", "date": "2020-01-01"}}, "2020-01-02T12:00:00+08:00", "schedule_invalid")):
            with self.subTest(code=code), self.assertRaises(PublicationPaused) as caught:
                self.run_publish(snapshot=self.snapshot(**values), platform_publish_at=publish_at)
            self.assertEqual(caught.exception.code, code)
        self.assertEqual(self.http.events, [])


if __name__ == "__main__":
    unittest.main()
