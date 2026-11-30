"""Exercise one generated Chrome profile across closed, real launches."""

import base64
from http.server import ThreadingHTTPServer
import json
from pathlib import Path
import tempfile
import threading
import unittest
from unittest.mock import patch
from urllib.parse import urlsplit

from tests.test_douyin import Handler
from workbench.browser import BrowserManager
from workbench.douyin import DouyinPublisher


ROOT = Path(__file__).resolve().parents[1]
GUARD = "--disable-features=AutofillAiWalletPrivatePasses"


class ChromeProfileReuseTests(unittest.TestCase):
    def test_closed_profile_is_reused_by_the_actual_publisher_executable_path(self):
        from playwright.sync_api import BrowserType, sync_playwright

        directory = ROOT / "output/tests"
        directory.mkdir(parents=True, exist_ok=True)
        with tempfile.TemporaryDirectory(prefix="chrome-profile-reuse-", dir=directory) as temporary:
            workspace = Path(temporary).resolve()
            self.assertEqual(workspace.parent, directory.resolve())
            manager = BrowserManager(workspace)
            account_id = "c" * 32
            profile = workspace / "profiles" / account_id
            first_spec = manager.launch_spec(account_id, "chrome")
            self.assertEqual(first_spec["channel"], "chrome")
            self.assertTrue(Path(first_spec["executable_path"]).is_file(), "Installed Chrome is required")

            http = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
            http.events = []
            thread = threading.Thread(target=http.serve_forever, daemon=True)
            thread.start()
            origin = ("http", "127.0.0.1", http.server_port)
            base_url = f"http://127.0.0.1:{http.server_port}/success"
            marker_key = "xuzuo-generated-non-auth-marker"
            marker_value = "generated-local-fixture-value"
            forwarded = []
            browser_products = []

            def confirm_chrome(context):
                session = context.new_cdp_session(context.pages[0])
                try:
                    version = session.send("Browser.getVersion")
                finally:
                    session.detach()
                self.assertRegex(version["product"], r"^(?:Headless)?Chrome/\d")
                self.assertRegex(version["userAgent"], r"\b(?:Headless)?Chrome/\d")
                self.assertNotRegex(version["userAgent"], r"\b(?:Edg|Edge)/")
                browser_products.append(version["product"])

            def localhost_only(route):
                location = urlsplit(route.request.url)
                if (location.scheme, location.hostname, location.port) == origin:
                    forwarded.append(route.request.url)
                    route.continue_()
                else:
                    route.abort()

            try:
                with sync_playwright() as playwright:
                    # WINDOWS ACCOUNT-LOCKOUT GUARD (Chromium 541310282): fresh Chrome/Edge profiles may lock the local Windows account. KEEP the disable-features flag.
                    context = playwright.chromium.launch_persistent_context(
                        str(profile), executable_path=first_spec["executable_path"], headless=True,
                        args=["--disable-features=AutofillAiWalletPrivatePasses"])
                    try:
                        confirm_chrome(context)
                        context.route("**/*", localhost_only)
                        page = context.pages[0]
                        page.goto(base_url)
                        # This single localhost-only value is generated here and carries no authentication data.
                        page.evaluate("([key, value]) => localStorage.setItem(key, value)", [marker_key, marker_value])
                    finally:
                        context.close()

                browser_marker = profile / "Last Browser"
                marker_created = browser_marker.is_file()
                # Chrome headless may omit this marker. Existing markers still
                # pass through launch_spec's strict brand classification.
                second_spec = manager.launch_spec(account_id, "msedge")
                self.assertEqual(second_spec, first_spec)

                image = workspace / "generated.png"
                image.write_bytes(base64.b64decode(
                    "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mP8/x8AAwMCAO+jWmcAAAAASUVORK5CYII="))
                publisher = DouyinPublisher(
                    workspace / "profiles", channel=second_spec["channel"],
                    executable_path=second_spec["executable_path"], headless=True,
                    timeout_ms=5000, base_url=base_url)
                snapshot = {"kind": "image", "body": "生成 Chrome 复用正文", "tags": ["生成话题"],
                            "platform_title": "", "assets": [{"path": str(image)}],
                            "music_category": "卡点", "music_name": "",
                            "publication": {"mode": "immediate"}}
                actual_launches = []
                original_launch = BrowserType.launch_persistent_context

                def observe_actual_launch(browser_type, user_data_dir, **options):
                    self.assertEqual(Path(user_data_dir).resolve(), profile.resolve())
                    self.assertEqual(options.get("executable_path"), first_spec["executable_path"])
                    self.assertNotIn("channel", options)
                    self.assertIn(GUARD, options.get("args", []))
                    actual_launches.append(str(user_data_dir))
                    context = original_launch(browser_type, user_data_dir, **options)
                    try:
                        confirm_chrome(context)
                        context.route("**/*", localhost_only)
                    except BaseException:
                        context.close()
                        raise
                    return context

                stages = []
                with patch.object(BrowserType, "launch_persistent_context", observe_actual_launch):
                    result = publisher.publish(snapshot, account_id=account_id,
                        expected_identity={"handle": "fixture_handle", "sec_uid": "fixture_sec_uid"},
                        on_stage=stages.append)
                self.assertEqual(len(actual_launches), 1)
                self.assertEqual(len(http.events), 1)
                event = http.events[0]
                self.assertEqual(event["caption"], "生成 Chrome 复用正文\n#生成话题")
                self.assertEqual((event["kind"], event["category"], event["clicks"]), ("image", "卡点", 1))
                self.assertEqual(result["evidence"]["text"], "发布成功")
                self.assertEqual(stages[-1], "submitting")
                self.assertTrue(any(urlsplit(address).path == "/events" for address in forwarded))
                self.assertTrue(all((urlsplit(address).scheme, urlsplit(address).hostname,
                                     urlsplit(address).port) == origin for address in forwarded))

                third_spec = manager.launch_spec(account_id, "msedge")
                self.assertEqual(third_spec, first_spec)
                with sync_playwright() as playwright:
                    # WINDOWS ACCOUNT-LOCKOUT GUARD (Chromium 541310282): fresh Chrome/Edge profiles may lock the local Windows account. KEEP the disable-features flag.
                    context = playwright.chromium.launch_persistent_context(
                        str(profile), executable_path=third_spec["executable_path"], headless=True,
                        args=["--disable-features=AutofillAiWalletPrivatePasses"])
                    try:
                        confirm_chrome(context)
                        context.route("**/*", localhost_only)
                        page = context.pages[0]
                        page.goto(base_url)
                        self.assertEqual(page.evaluate("key => localStorage.getItem(key)", marker_key), marker_value)
                    finally:
                        context.close()
            finally:
                http.shutdown()
                http.server_close()
                thread.join(3)
            self.assertEqual(len(browser_products), 3)
            print(json.dumps({"simulation": "localhost_chrome_profile_reuse", "same_profile_launches": 3,
                              "browser_products": browser_products,
                              "publisher_executable_path_exercised": True,
                              "legacy_edge_request_kept_chrome": True, "fictitious_submissions": 1,
                              "publication_requests_localhost_only": True,
                              "headless_last_browser_marker_created": marker_created,
                              "generated_non_auth_marker_preserved": True}))
