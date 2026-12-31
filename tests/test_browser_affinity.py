"""Keep each generated account profile with its original browser brand."""

import codecs
from contextlib import nullcontext
import json
import os
from pathlib import Path
import sys
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

from workbench.browser import BrowserManager
from workbench.channels import ChannelRegistry
from workbench.evidence_worker import EvidenceWorker
from workbench.execution import ExecutionWorker
from tests import driver_fixture


ROOT = Path(__file__).resolve().parents[1]


class BrowserAffinityTests(unittest.TestCase):
    def setUp(self):
        directory = ROOT / "output/tests"
        directory.mkdir(parents=True, exist_ok=True)
        self.temporary = tempfile.TemporaryDirectory(prefix="browser-affinity-", dir=directory)
        self.addCleanup(self.temporary.cleanup)
        self.root = Path(self.temporary.name)
        self.account_id = "a" * 32
        self.manager = BrowserManager(self.root / "workspace")
        self.profile = self.manager.directory / self.account_id
        self.profile.mkdir(parents=True)
        self.program_files = self.root / "Program Files"
        self.program_files_x86 = self.root / "Program Files (x86)"
        self.local_app_data = self.root / "Local"
        self.chrome = self.program_files / "Google/Chrome/Application/chrome.exe"
        self.edge = self.program_files_x86 / "Microsoft/Edge/Application/msedge.exe"
        self.environment = patch.dict(os.environ, {
            "PROGRAMFILES": str(self.program_files),
            "PROGRAMFILES(X86)": str(self.program_files_x86),
            "LOCALAPPDATA": str(self.local_app_data),
        })
        self.environment.start()
        self.addCleanup(self.environment.stop)
        self.which = patch("workbench.browser.shutil.which", return_value=None)
        self.which.start()
        self.addCleanup(self.which.stop)

    def install(self, executable):
        executable.parent.mkdir(parents=True, exist_ok=True)
        executable.touch()

    def record(self, value, encoding="utf-16-le", prefix=b""):
        (self.profile / "Last Browser").write_bytes(prefix + value.encode(encoding))

    def version_connection(self, browser="Chrome/153.0.0.0", user_agent="Mozilla/5.0 Chrome/153.0.0.0 Safari/537.36"):
        response = Mock(status=200)
        response.read.return_value = json.dumps({"Browser": browser, "User-Agent": user_agent}).encode("utf-8")
        connection = Mock()
        connection.getresponse.return_value = response
        return connection

    def test_requested_x86_edge_precedes_chrome_in_program_files(self):
        self.install(self.chrome)
        self.install(self.edge)
        self.assertEqual(self.manager.executable("msedge"), str(self.edge))
        self.assertEqual(self.manager.launch_spec(self.account_id, "msedge"),
                         {"channel": "chrome", "executable_path": str(self.chrome)})

    def test_new_profile_always_uses_chrome(self):
        self.install(self.chrome)
        self.assertEqual(self.manager.launch_spec(self.account_id, "msedge"),
                         {"channel": "chrome", "executable_path": str(self.chrome)})

    def test_edge_alone_does_not_report_chrome_available_or_launch_it(self):
        self.install(self.edge)
        self.assertIsNone(self.manager.executable())
        self.assertEqual(self.manager.executable("msedge"), str(self.edge))
        with self.assertRaisesRegex(ValueError, "安装或恢复 Chrome"):
            self.manager.launch_spec(self.account_id, "msedge")

    def test_existing_edge_profile_is_rejected_without_changing_its_marker(self):
        self.install(self.chrome)
        self.record(r"C:\old\msedge.exe")
        marker = self.profile / "Last Browser"
        original = marker.read_bytes()
        with self.assertRaisesRegex(ValueError, "原使用 Edge"):
            self.manager.launch_spec(self.account_id, "chrome")
        self.assertEqual(marker.read_bytes(), original)

    def test_old_chrome_profile_stays_chrome_when_edge_is_requested(self):
        self.install(self.chrome)
        self.install(self.edge)
        self.record(r"C:\previous-location\chrome.exe")
        self.assertEqual(self.manager.launch_spec(self.account_id, "msedge"),
                         {"channel": "chrome", "executable_path": str(self.chrome)})

    def test_marker_path_is_never_used_as_the_executable(self):
        self.install(self.chrome)
        self.record(r"Z:\untrusted-location\chrome.exe")
        self.assertEqual(self.manager.launch_spec(self.account_id, "msedge")["executable_path"], str(self.chrome))

    def test_required_brand_missing_does_not_fall_back(self):
        self.install(self.edge)
        self.record(r"C:\previous-location\chrome.exe")
        with self.assertRaisesRegex(ValueError, "Chrome"):
            self.manager.launch_spec(self.account_id, "msedge")

    def test_utf8_bom_and_utf16_bom_markers_are_supported(self):
        self.install(self.chrome)
        for encoding, prefix in (("utf-8", codecs.BOM_UTF8), ("utf-16-le", codecs.BOM_UTF16_LE)):
            with self.subTest(encoding=encoding):
                self.record(r"C:\old\CHROME.EXE", encoding, prefix)
                self.assertEqual(self.manager.launch_spec(self.account_id, "chrome")["channel"], "chrome")

    def test_unknown_marker_is_rejected(self):
        self.install(self.chrome)
        self.record(r"C:\arbitrary\another-browser.exe")
        with self.assertRaisesRegex(ValueError, "无法识别"):
            self.manager.launch_spec(self.account_id, "chrome")

    def test_oversized_and_directory_markers_are_rejected(self):
        marker = self.profile / "Last Browser"
        marker.write_bytes(b"x" * 4097)
        with self.assertRaisesRegex(ValueError, "格式异常"):
            self.manager.launch_spec(self.account_id)
        marker.unlink()
        marker.mkdir()
        with self.assertRaisesRegex(ValueError, "格式异常"):
            self.manager.launch_spec(self.account_id)

    def test_symlink_marker_is_rejected_without_reading_it(self):
        self.record(r"C:\old\chrome.exe")
        marker = self.profile / "Last Browser"
        original = Path.is_symlink
        with patch.object(Path, "is_symlink", lambda path: path == marker or original(path)):
            with self.assertRaisesRegex(ValueError, "格式异常"):
                self.manager.launch_spec(self.account_id)

    def test_open_uses_the_same_spec_and_keeps_the_lockout_guard(self):
        self.install(self.chrome)
        self.record(r"C:\old\chrome.exe")
        expected = self.manager.launch_spec(self.account_id, "msedge")
        with patch.object(self.manager, "endpoint", return_value=None), patch("workbench.browser.subprocess.Popen") as launch:
            self.manager.open(self.account_id, "msedge")
        self.assertEqual(launch.call_args.args[0][0], expected["executable_path"])
        self.assertIn("--disable-features=AutofillAiWalletPrivatePasses", launch.call_args.args[0])

    def test_open_existing_endpoint_does_not_resolve_or_launch_a_browser(self):
        page = Mock(url="https://creator.douyin.com/creator-micro/content/upload")
        context = Mock(pages=[page])
        context.new_cdp_session.return_value.send.return_value = {"windowId": 7, "bounds": {"windowState": "normal"}}
        playwright = Mock()
        playwright.chromium.connect_over_cdp.return_value = Mock(contexts=[context])
        module = SimpleNamespace(sync_playwright=lambda: nullcontext(playwright))
        with patch.object(self.manager, "execution_endpoint", return_value="http://127.0.0.1:12345"), \
                patch.object(self.manager, "launch_spec") as resolve, \
                patch("workbench.browser.subprocess.Popen") as launch, \
                patch.dict(sys.modules, {driver_fixture.SYNC_API: module}):
            self.manager.open(self.account_id, "msedge")
        resolve.assert_not_called()
        launch.assert_not_called()

    def test_publication_worker_uses_profile_brand_and_reuses_existing_cdp(self):
        self.install(self.chrome)
        self.record(r"C:\old\chrome.exe")
        media = self.manager.workspace / "media"
        media.mkdir()
        (media / "generated.png").write_bytes(b"generated fixture")
        plan = {"id": "fixture-plan", "attempt_id": "fixture-attempt", "account_id": self.account_id, "platform_id": "douyin",
                "draft_id": "b" * 32,
                "channel": "msedge", "platform_publish_at": None,
                "execution_options": {"action_delay_min_ms": 0, "action_delay_max_ms": 0},
                "snapshot": {"title": "generated", "kind": "image", "assets": [{"id": "e" * 32, "file": "generated.png"}],
                             "publisher_identity": {"handle": "fixture-account"}}}
        reserved = {"id": "c" * 32, "work_id": plan["draft_id"], "account_id": self.account_id,
                    "task_id": plan["id"], "source_attempt_id": plan["attempt_id"],
                    "lease_id": "d" * 32, "state": "reserved", "kind": "image", "asset_ids": ["e" * 32],
                    "page": {"target_id": "", "nonce": "f" * 32}, "media_evidence": None,
                    "page_closed": True, "upload_pending": False, "retired": False, "media_matches": True}
        plan["checkpoint"] = reserved
        attached_page = {"target_id": "fixture-editor-target", "nonce": reserved["page"]["nonce"]}
        attached = {**reserved, "state": "uploading", "page": attached_page,
                    "page_closed": False, "upload_pending": True}
        endpoint = "http://127.0.0.1:12345"
        store = Mock(directory=self.manager.workspace, channels=ChannelRegistry())
        store.claim_checkpoint_recovery.return_value = None
        store.claim_execution.return_value = plan
        store.execution_should_cancel.return_value = False
        store.checkpoint_update.return_value = attached
        store.execution_feedback.return_value = {"status": "recorded", "last_error": None}

        def publish(snapshot, **callbacks):
            self.assertEqual(callbacks["checkpoint"], reserved)
            updated = callbacks["on_checkpoint"]("editor_attached", {"page": attached_page})
            self.assertEqual(updated, attached)
            return {"evidence": {"kind": "success_toast", "text": "投稿成功"}}

        with patch.object(self.manager, "ensure_execution_browser", return_value=endpoint) as ensure, \
                patch.object(self.manager, "launch_spec") as resolve, \
                patch("workbench.douyin.DouyinPublisher") as publisher:
            publisher.return_value.publish.side_effect = publish
            self.assertTrue(ExecutionWorker(store, self.manager).tick())
        self.assertEqual(ensure.call_args.args, (self.account_id,))
        self.assertEqual(ensure.call_count, 1)
        keywords = publisher.call_args.kwargs
        self.assertEqual(keywords["channel"], "chrome")
        self.assertIsNone(keywords.get("executable_path"))
        self.assertEqual(keywords["cdp_endpoint"], endpoint)
        resolve.assert_not_called()
        store.checkpoint_update.assert_called_once_with(reserved["id"], reserved["lease_id"],
                                                       "editor_attached", {"page": attached_page})
        self.assertEqual(plan["checkpoint"], attached)
        store.complete_execution.assert_called_once()
        store.fail_execution.assert_not_called()

    def test_evidence_worker_uses_profile_brand_and_reuses_existing_cdp(self):
        self.install(self.chrome)
        self.record(r"C:\old\chrome.exe")
        job = {"id": "fixture-capture", "account_id": self.account_id,
               "channel": "msedge", "platform_post_id": "fixture-post"}

        def capture(given_job, destination):
            destination.write_bytes(b"generated screenshot fixture")
            return {"path": str(destination), "platform_post_id": given_job["platform_post_id"]}

        endpoint = "http://127.0.0.1:12345"
        store = Mock(directory=self.manager.workspace)
        store.captures.claim.return_value = job
        media = Mock()
        media.transaction.return_value = nullcontext()
        with patch.object(self.manager, "ensure_execution_browser", return_value=endpoint) as ensure, \
                patch.object(self.manager, "launch_spec") as resolve, \
                patch("workbench.evidence.DouyinEvidence") as evidence:
            evidence.return_value.capture.side_effect = capture
            self.assertTrue(EvidenceWorker(store, self.manager, media).tick())
        self.assertEqual(ensure.call_args.args, (self.account_id,))
        self.assertEqual(ensure.call_count, 1)
        keywords = evidence.call_args.kwargs
        self.assertEqual(keywords["channel"], "chrome")
        self.assertIsNone(keywords.get("executable_path"))
        self.assertEqual(keywords["cdp_endpoint"], endpoint)
        resolve.assert_not_called()
        store.captures.complete.assert_called_once()
        store.captures.fail.assert_not_called()

    def test_live_chrome_is_reused_without_requiring_an_installed_executable(self):
        endpoint = "http://127.0.0.1:12345"
        connection = self.version_connection()
        page = Mock(url="https://creator.douyin.com/creator-micro/content/upload")
        context = Mock(pages=[page])
        context.new_cdp_session.return_value.send.return_value = {"windowId": 7, "bounds": {"windowState": "normal"}}
        playwright = Mock()
        playwright.chromium.connect_over_cdp.return_value = Mock(contexts=[context])
        module = SimpleNamespace(sync_playwright=lambda: nullcontext(playwright))
        with patch.object(self.manager, "endpoint", return_value=endpoint), \
                patch("workbench.browser.HTTPConnection", return_value=connection), \
                patch.object(self.manager, "launch_spec") as resolve, \
                patch("workbench.browser.subprocess.Popen") as launch, \
                patch.dict(sys.modules, {driver_fixture.SYNC_API: module}):
            self.manager.open(self.account_id)
        resolve.assert_not_called()
        launch.assert_not_called()
        connection.request.assert_called_once_with("GET", "/json/version")
        connection.getresponse.return_value.read.assert_called_once_with(16385)
        connection.close.assert_called_once()

    def test_edge_browser_or_user_agent_is_rejected_before_any_launch(self):
        for browser, agent in (("Edg/153.0.0.0", "Mozilla/5.0 Chrome/153.0.0.0 Edg/153.0.0.0"),
                               ("Chrome/153.0.0.0", "Mozilla/5.0 Chrome/153.0.0.0 Edg/153.0.0.0")):
            with self.subTest(browser=browser):
                connection = self.version_connection(browser, agent)
                with patch.object(self.manager, "endpoint", return_value="http://127.0.0.1:12345"), \
                        patch("workbench.browser.HTTPConnection", return_value=connection), \
                        patch.object(self.manager, "launch_spec") as resolve, \
                        patch("workbench.browser.subprocess.Popen") as launch:
                    with self.assertRaisesRegex(ValueError, "Edge"):
                        self.manager.open(self.account_id)
                resolve.assert_not_called()
                launch.assert_not_called()

    def test_unknown_live_brand_is_rejected(self):
        connection = self.version_connection("Unknown/1.0", "Unknown Browser")
        with patch.object(self.manager, "endpoint", return_value="http://127.0.0.1:12345"), \
                patch("workbench.browser.HTTPConnection", return_value=connection):
            with self.assertRaisesRegex(ValueError, "无法确认"):
                self.manager.execution_endpoint(self.account_id)

    def test_disappearing_cdp_does_not_fall_back_to_a_new_browser(self):
        connection = self.version_connection()
        connection.getresponse.side_effect = OSError("generated connection disappeared")
        with patch.object(self.manager, "endpoint", return_value="http://127.0.0.1:12345"), \
                patch("workbench.browser.HTTPConnection", return_value=connection), \
                patch.object(self.manager, "launch_spec") as resolve, \
                patch("workbench.browser.subprocess.Popen") as launch:
            with self.assertRaisesRegex(ValueError, "连接暂时中断"):
                self.manager.open(self.account_id)
        resolve.assert_not_called()
        launch.assert_not_called()

    def test_raw_status_and_close_keep_access_to_an_old_edge_window(self):
        endpoint = "http://127.0.0.1:12345"
        browser = Mock()
        playwright = Mock()
        playwright.chromium.connect_over_cdp.return_value = browser
        module = SimpleNamespace(sync_playwright=lambda: nullcontext(playwright))
        with patch.object(self.manager, "execution_endpoint", side_effect=AssertionError("raw operations must stay available")):
            with patch.object(self.manager, "endpoint", return_value=endpoint):
                self.assertTrue(self.manager.status(self.account_id))
            with patch.object(self.manager, "endpoint", side_effect=[endpoint, None]), \
                    patch.dict(sys.modules, {driver_fixture.SYNC_API: module}):
                self.assertTrue(self.manager.close(self.account_id))
        browser.new_browser_cdp_session.return_value.send.assert_called_once_with("Browser.close")

    def test_edge_cdp_never_constructs_publication_or_evidence_adapters(self):
        media_directory = self.manager.workspace / "media"
        media_directory.mkdir()
        (media_directory / "generated.png").write_bytes(b"generated fixture")
        store = Mock(directory=self.manager.workspace, channels=ChannelRegistry())
        store.claim_checkpoint_recovery.return_value = None
        store.execution_should_cancel.return_value = False
        store.claim_execution.return_value = {
            "id": "fixture-plan", "attempt_id": "fixture-attempt", "account_id": self.account_id, "platform_id": "douyin",
            "channel": "chrome", "platform_publish_at": None, "checkpoint": None,
            "execution_options": {"action_delay_min_ms": 0, "action_delay_max_ms": 0},
            "snapshot": {"title": "generated", "kind": "image", "assets": [{"file": "generated.png"}],
                         "publisher_identity": {"handle": "fixture-account"}},
        }
        store.execution_feedback.return_value = {"status": "paused", "last_error": None}
        store.captures.claim.return_value = {"id": "fixture-capture", "account_id": self.account_id, "channel": "chrome"}
        connection = self.version_connection(user_agent="Mozilla/5.0 Chrome/153.0.0.0 Edg/153.0.0.0")
        with patch.object(self.manager, "endpoint", return_value="http://127.0.0.1:12345"), \
                patch("workbench.browser.HTTPConnection", return_value=connection), \
                patch("workbench.douyin.DouyinPublisher") as publisher, \
                patch("workbench.evidence.DouyinEvidence") as evidence, \
                patch("workbench.browser.subprocess.Popen") as launch:
            self.assertTrue(ExecutionWorker(store, self.manager).tick())
            self.assertTrue(EvidenceWorker(store, self.manager, Mock()).tick())
        publisher.assert_not_called()
        evidence.assert_not_called()
        launch.assert_not_called()
        self.assertIn("Edge", store.fail_execution.call_args.args[2])
        self.assertIn("Edge", store.captures.fail.call_args.args[1])


if __name__ == "__main__":
    unittest.main()
