"""Local browser tests for work-page identity and screenshot evidence."""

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
from types import SimpleNamespace
import unittest
from unittest.mock import MagicMock, Mock, patch
from urllib.request import urlopen

from workbench.evidence import DouyinEvidence
from workbench.publisher_types import PublicationPaused
from tests import driver_fixture


ROOT = Path(__file__).resolve().parents[1]
FIXTURE = Path(__file__).with_name("fixtures") / "douyin_evidence.html"
POST_ID = "1111111111111111111"
HAS_PLAYWRIGHT = importlib.util.find_spec("playwright") is not None


class EvidenceHandler(BaseHTTPRequestHandler):
    def do_GET(self):
        parts = self.path.split("/")
        if len(parts) > 3 and parts[1] == "redirect-id" and parts[3] == POST_ID:
            self.send_response(302)
            self.send_header("Location", f"/redirect-id/{parts[2]}/2222222222222222222")
            self.end_headers()
            return
        if "/user/" in self.path:
            handle = "wrong_handle" if parts[1] == "profile-wrong-handle" else "fixture_handle"
            body = f'<div data-testid="profile-info">虚构公开主页 抖音号：{handle}</div>'.encode("utf-8")
        else:
            body = FIXTURE.read_bytes()
        self.send_response(200)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *args):
        pass


class EvidenceValidationTests(unittest.TestCase):
    def test_cancel_during_a_timed_out_operation_closes_the_capture_context(self):
        cancelled = threading.Event()
        engine = MagicMock()
        context = engine.chromium.launch_persistent_context.return_value
        context.pages = []
        page = context.new_page.return_value

        def timeout_during_navigation(*arguments, **keywords):
            cancelled.set()
            raise RuntimeError("fictitious navigation timeout")

        page.goto.side_effect = timeout_during_navigation
        start_playwright = MagicMock()
        start_playwright.return_value.__enter__.return_value = engine
        fake_api = SimpleNamespace(Error=RuntimeError, sync_playwright=start_playwright)
        adapter = DouyinEvidence(ROOT / "output" / "unused-evidence-fixture", should_cancel=cancelled.is_set)
        job = {"account_id": "fictional", "kind": "image", "expected_identity": {"handle": "fictional"},
               "url": "https://www.douyin.com/note/" + POST_ID}
        with patch.dict("sys.modules", {driver_fixture.SYNC_API: fake_api}), self.assertRaises(PublicationPaused) as caught:
            adapter.capture(job, ROOT / "output" / "unused-evidence.png")
        self.assertEqual(caught.exception.code, "capture_cancelled")
        context.close.assert_called_once()

    def test_cancelled_initial_capture_does_not_start_playwright(self):
        start_playwright = Mock()
        fake_api = SimpleNamespace(Error=RuntimeError, sync_playwright=start_playwright)
        adapter = DouyinEvidence(ROOT / "output" / "unused-evidence-fixture", should_cancel=lambda: True)
        job = {"account_id": "fictional", "kind": "image", "expected_identity": {"handle": "fictional"},
               "url": "https://www.douyin.com/note/" + POST_ID}
        with patch.dict("sys.modules", {driver_fixture.SYNC_API: fake_api}), self.assertRaises(PublicationPaused) as caught:
            adapter.capture(job, ROOT / "output" / "unused-evidence.png")
        self.assertEqual(caught.exception.code, "capture_cancelled")
        self.assertEqual(str(caught.exception), "截图已停止，可稍后独立重试")
        start_playwright.assert_not_called()

    def test_only_canonical_douyin_work_urls_and_matching_ids_are_accepted(self):
        capture = DouyinEvidence(ROOT / "output" / "unused-evidence-fixture")
        base = {"account_id": "fictional", "kind": "video", "expected_identity": {"handle": "fictional"}}
        urls = [None, [], "https://example.org/video/" + POST_ID,
                "http://www.douyin.com/video/" + POST_ID,
                "https://creator.douyin.com/creator-micro/content/manage",
                "https://www.douyin.com/", "https://www.douyin.com/video/123",
                "https://user:password@www.douyin.com/video/" + POST_ID,
                "https://www.douyin.com:bad/video/" + POST_ID]
        for url in urls:
            with self.subTest(url=url), self.assertRaises(PublicationPaused):
                capture.capture({**base, "url": url}, ROOT / "output" / "unused-evidence.png")
        with self.assertRaises(PublicationPaused) as caught:
            capture.capture({**base, "url": "https://www.douyin.com/video/" + POST_ID,
                             "platform_post_id": "2222222222222222222"}, ROOT / "output" / "unused-evidence.png")
        self.assertEqual(caught.exception.code, "evidence_post_mismatch")

    def test_arbitrary_capture_hosts_and_cdp_endpoints_are_rejected(self):
        for values in ({"base_url": "https://example.org"}, {"cdp_endpoint": "http://example.org:9222"}):
            with self.assertRaises(ValueError):
                DouyinEvidence(ROOT / "output" / "unused-evidence-fixture", **values)


@unittest.skipUnless(HAS_PLAYWRIGHT, "Install the project's Playwright dependency to run browser evidence fixtures")
class EvidenceBrowserTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.server = ThreadingHTTPServer(("127.0.0.1", 0), EvidenceHandler)
        cls.thread = threading.Thread(target=cls.server.serve_forever, daemon=True)
        cls.thread.start()

    @classmethod
    def tearDownClass(cls):
        cls.server.shutdown()
        cls.server.server_close()
        cls.thread.join()

    def setUp(self):
        directory = ROOT / "output" / "tests"
        directory.mkdir(parents=True, exist_ok=True)
        self.temp = tempfile.TemporaryDirectory(dir=directory)
        self.directory = Path(self.temp.name)
        self.output = self.directory / "work-evidence.png"

    def tearDown(self):
        self.temp.cleanup()

    def capture(self, scenario="success", kind="image", identity=None, endpoint=None, should_cancel=lambda: False):
        adapter = DouyinEvidence(self.directory / "profiles", headless=True, timeout_ms=1300,
            base_url=f"http://127.0.0.1:{self.server.server_port}/{scenario}", cdp_endpoint=endpoint,
            should_cancel=should_cancel)
        job = {"account_id": "fictional-account", "kind": kind, "platform_post_id": POST_ID,
               "url": f"https://www.douyin.com/{'note' if kind == 'image' else 'video'}/{POST_ID}",
               "expected_identity": identity or {"sec_uid": "fixture_sec_uid", "handle": "fixture_handle"}}
        return adapter.capture(job, self.output)

    def test_visible_image_and_video_produce_verified_pngs(self):
        for kind in ("image", "video"):
            with self.subTest(kind=kind):
                result = self.capture(kind=kind)
                self.assertEqual(result["platform_post_id"], POST_ID)
                self.assertEqual(Path(result["path"]), self.output)
                self.assertTrue(self.output.read_bytes().startswith(b"\x89PNG\r\n\x1a\n"))
                self.assertIn("observed_at", result)
                self.output.unlink()

    def test_handle_only_can_be_checked_on_the_public_author_profile(self):
        result = self.capture("handle-only", identity={"handle": "fixture_handle"})
        self.assertTrue(Path(result["path"]).is_file())

    def test_cancel_after_screenshot_removes_temporary_and_final_evidence(self):
        from playwright.sync_api import Locator
        cancelled = threading.Event()
        screenshot = Locator.screenshot

        def stop_after_capture(locator, *arguments, **keywords):
            result = screenshot(locator, *arguments, **keywords)
            cancelled.set()
            return result

        with patch.object(Locator, "screenshot", stop_after_capture), self.assertRaises(PublicationPaused) as caught:
            self.capture(should_cancel=cancelled.is_set)
        self.assertEqual(caught.exception.code, "capture_cancelled")
        self.assertTrue(cancelled.is_set(), "Cancellation must occur after the actual browser screenshot")
        self.assertFalse(self.output.exists())
        self.assertEqual(list(self.directory.glob(".capture-*.png")), [])

    def test_wrong_author_cannot_be_replaced_by_the_logged_in_viewer(self):
        with self.assertRaises(PublicationPaused) as caught:
            self.capture("wrong-author")
        self.assertEqual(caught.exception.code, "identity_mismatch")
        self.assertFalse(self.output.exists())

    def test_author_profile_handle_mismatch_prevents_evidence(self):
        with self.assertRaises(PublicationPaused) as caught:
            self.capture("profile-wrong-handle", identity={"handle": "fixture_handle"})
        self.assertEqual(caught.exception.code, "identity_mismatch")
        self.assertFalse(self.output.exists())

    def test_redirect_and_container_id_mismatch_prevent_evidence(self):
        for scenario, code in (("redirect-id", "evidence_redirected"), ("wrong-container", "evidence_post_mismatch")):
            with self.subTest(scenario=scenario):
                with self.assertRaises(PublicationPaused) as caught:
                    self.capture(scenario)
                self.assertEqual(caught.exception.code, code)
                self.assertFalse(self.output.exists())

    def test_private_hidden_offscreen_missing_media_and_login_do_not_complete(self):
        for scenario in ("private", "hidden", "offscreen", "no-media", "login", "no-author"):
            with self.subTest(scenario=scenario), self.assertRaises(PublicationPaused):
                self.capture(scenario)
            self.assertFalse(self.output.exists())
        self.assertEqual(list(self.directory.glob(".capture-*.png")), [])

    def test_capture_keeps_existing_cdp_page_and_browser_alive(self):
        executable = Path(r"C:\Program Files\Google\Chrome\Application\chrome.exe")
        if not executable.is_file():
            self.skipTest("Chrome is unavailable for the dedicated CDP lifecycle fixture")
        with socket.socket() as reservation:
            reservation.bind(("127.0.0.1", 0))
            port = reservation.getsockname()[1]
        endpoint = f"http://127.0.0.1:{port}"
        # WINDOWS ACCOUNT-LOCKOUT GUARD (Chromium 541310282): fresh Chrome/Edge profiles may lock the local Windows account. KEEP the disable-features flag.
        process = subprocess.Popen([str(executable), "--disable-features=AutofillAiWalletPrivatePasses", "--headless=new", f"--remote-debugging-port={port}",
            "--remote-debugging-address=127.0.0.1", f"--user-data-dir={self.directory / 'cdp-fixture'}",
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
            self.capture("handle-only", identity={"handle": "fixture_handle"}, endpoint=endpoint)
            with urlopen(endpoint + "/json/list", timeout=2) as response:
                after = json.load(response)
            self.assertTrue({page["id"] for page in before if page["type"] == "page"}.issubset(
                {page["id"] for page in after if page["type"] == "page"}))
            self.assertFalse(any(f"127.0.0.1:{self.server.server_port}" in page["url"] for page in after))
        finally:
            from playwright.sync_api import Error, sync_playwright
            try:
                with sync_playwright() as playwright:
                    browser = playwright.chromium.connect_over_cdp(endpoint, timeout=2000)
                    browser.new_browser_cdp_session().send("Browser.close")
            except Error:
                pass
            if process.poll() is None:
                try:
                    process.wait(timeout=5)
                except subprocess.TimeoutExpired:
                    process.terminate()
            process.wait(timeout=10)


if __name__ == "__main__":
    unittest.main()
