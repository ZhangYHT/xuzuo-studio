"""Account Chrome ownership and readiness use fake processes, HTTP and time."""

from concurrent.futures import ThreadPoolExecutor
import ctypes
from ctypes import wintypes
from pathlib import Path
import tempfile
import threading
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

from workbench.browser import BrowserManager
from workbench.errors import DomainError


ENDPOINT = "http://127.0.0.1:43210"
BACKGROUND_FLAGS = {"--disable-background-timer-throttling", "--disable-backgrounding-occluded-windows",
                    "--disable-renderer-backgrounding"}


class Clock:
    def __init__(self):
        self.value = 0.0

    def monotonic(self):
        return self.value

    def sleep(self, seconds):
        self.value += seconds


class ExecutionBrowserTests(unittest.TestCase):
    def setUp(self):
        root = Path(__file__).resolve().parents[1] / "output" / "tests"
        root.mkdir(parents=True, exist_ok=True)
        temporary = tempfile.TemporaryDirectory(prefix="execution-browser-", dir=root)
        self.addCleanup(temporary.cleanup)
        self.manager = BrowserManager(Path(temporary.name) / "workspace")
        self.account_id = "a" * 32
        self.profile = self.manager.directory / self.account_id
        self.profile.mkdir(parents=True)
        self.clock = Clock()
        self.process = Mock()
        self.process.poll.return_value = None
        self.endpoint = self.start_patch(patch.object(self.manager, "execution_endpoint", return_value=None))
        self.owner = self.start_patch(patch.object(self.manager, "_profile_has_owner", return_value=False))
        self.spec = self.start_patch(patch.object(self.manager, "launch_spec", return_value={
            "channel": "chrome", "executable_path": "C:/generated/Chrome/Application/chrome.exe"}))
        self.popen = self.start_patch(patch("workbench.browser.subprocess.Popen", return_value=self.process))
        self.start_patch(patch("workbench.browser.time.monotonic", side_effect=self.clock.monotonic))
        self.sleep = self.start_patch(patch("workbench.browser.time.sleep", side_effect=self.clock.sleep))

    def start_patch(self, patcher):
        value = patcher.start()
        self.addCleanup(patcher.stop)
        return value

    def assert_kept_original_profile(self):
        self.assertEqual(list(self.manager.directory.iterdir()), [self.profile])
        self.process.terminate.assert_not_called()
        self.process.kill.assert_not_called()

    def test_live_verified_endpoint_is_reused_without_resolving_an_executable(self):
        self.endpoint.return_value = ENDPOINT
        validate = Mock()
        self.assertEqual(self.manager.ensure_execution_browser(self.account_id, validate=validate), ENDPOINT)
        self.assertGreaterEqual(validate.call_count, 2)
        self.spec.assert_not_called()
        self.popen.assert_not_called()
        self.owner.assert_not_called()

    def test_closed_profile_launches_once_with_exact_original_path_and_guard(self):
        self.endpoint.side_effect = lambda identifier: ENDPOINT if self.clock.value >= 0.2 else None
        self.assertEqual(self.manager.ensure_execution_browser(self.account_id), ENDPOINT)
        self.popen.assert_called_once()
        arguments = self.popen.call_args.args[0]
        self.assertEqual(arguments[0], "C:/generated/Chrome/Application/chrome.exe")
        self.assertIn("--user-data-dir=" + str(self.profile.resolve()), arguments)
        self.assertIn("--disable-features=AutofillAiWalletPrivatePasses", arguments)
        self.assertIn("--enable-features=CDPScreenshotNewSurface", arguments)
        self.assertIn("--remote-debugging-address=127.0.0.1", arguments)
        self.assertIn("--remote-debugging-port=0", arguments)
        self.assertTrue(BACKGROUND_FLAGS.issubset(arguments))
        self.assertEqual([argument for argument in arguments if argument.startswith("--disable-features=")],
                         ["--disable-features=AutofillAiWalletPrivatePasses"])
        self.assertEqual(arguments[-1], "about:blank")
        self.spec.assert_called_once_with(self.account_id, "chrome")
        self.assert_kept_original_profile()

    def test_execution_launch_sets_windows_minimized_noactivate_startupinfo(self):
        self.endpoint.side_effect = [None, ENDPOINT]
        startup = SimpleNamespace(dwFlags=0x100, wShowWindow=0)
        with patch("workbench.browser.os.name", "nt"), \
                patch("workbench.browser.subprocess.STARTUPINFO", return_value=startup, create=True) as make_startup, \
                patch("workbench.browser.subprocess.STARTF_USESHOWWINDOW", 1, create=True):
            self.assertEqual(self.manager.ensure_execution_browser(self.account_id), ENDPOINT)
        make_startup.assert_called_once()
        self.assertIs(self.popen.call_args.kwargs["startupinfo"], startup)
        self.assertEqual(startup.dwFlags, 0x101)
        self.assertEqual(startup.wShowWindow, 7)
        arguments = self.popen.call_args.args[0]
        self.assertTrue(BACKGROUND_FLAGS.issubset(arguments))
        self.assertNotIn("--headless", arguments)
        self.assertEqual(arguments[-1], "about:blank")

    def test_explicit_login_launch_keeps_normal_display_parameters(self):
        self.manager.open(self.account_id)
        arguments = self.popen.call_args.args[0]
        self.assertTrue(BACKGROUND_FLAGS.isdisjoint(arguments))
        self.assertNotIn("startupinfo", self.popen.call_args.kwargs)
        self.assertIn("--new-window", arguments)
        self.assertIn("--enable-features=CDPScreenshotNewSurface", arguments)
        self.assertEqual([argument for argument in arguments if argument.startswith("--disable-features=")],
                         ["--disable-features=AutofillAiWalletPrivatePasses"])
        self.assert_kept_original_profile()

    def test_explicit_homepage_and_creator_launches_do_not_request_minimization(self):
        identity = {"source": "browser_login", "sec_uid": "fixture-public-sec"}
        for operation in (lambda: self.manager.open_homepage(self.account_id, identity),
                          lambda: self.manager.open_creator(self.account_id)):
            with self.subTest(operation=operation):
                self.manager.processes.clear()
                self.popen.reset_mock()
                operation()
                arguments = self.popen.call_args.args[0]
                self.assertTrue(BACKGROUND_FLAGS.isdisjoint(arguments))
                self.assertNotIn("startupinfo", self.popen.call_args.kwargs)
                self.assertIn("--new-tab", arguments)
                self.assertIn("--disable-features=AutofillAiWalletPrivatePasses", arguments)
                self.assertIn("--enable-features=CDPScreenshotNewSurface", arguments)

    def test_background_launch_keeps_its_flags_without_windows_startupinfo_on_other_platforms(self):
        with patch("workbench.browser.os.name", "posix"):
            self.manager._launch(self.account_id, self.profile, "generated-chrome", "about:blank", background=True)
        self.assertTrue(BACKGROUND_FLAGS.issubset(self.popen.call_args.args[0]))
        self.assertNotIn("startupinfo", self.popen.call_args.kwargs)

    def test_existing_starting_process_is_awaited_without_a_second_launch(self):
        self.manager.processes[self.account_id] = self.process
        self.endpoint.side_effect = lambda identifier: ENDPOINT if self.clock.value >= 0.2 else None
        self.assertEqual(self.manager.ensure_execution_browser(self.account_id), ENDPOINT)
        self.spec.assert_not_called()
        self.popen.assert_not_called()
        self.assert_kept_original_profile()

    def test_restarted_manager_reuses_the_live_profile_endpoint(self):
        restarted = BrowserManager(self.manager.workspace)
        self.assertEqual(restarted.processes, {})
        with patch.object(restarted, "execution_endpoint", return_value=ENDPOINT), \
                patch.object(restarted, "launch_spec") as spec, \
                patch.object(restarted, "_profile_has_owner", return_value=True):
            self.assertEqual(restarted.ensure_execution_browser(self.account_id), ENDPOINT)
        spec.assert_not_called()
        self.popen.assert_not_called()

    def test_restarted_owner_without_cdp_is_preserved_and_reports_a_bounded_error(self):
        self.owner.return_value = True
        with self.assertRaises(DomainError) as failure:
            self.manager.ensure_execution_browser(self.account_id, timeout=0.25)
        self.assertEqual(failure.exception.code, "browser_busy")
        self.assertAlmostEqual(self.clock.value, 0.25)
        self.spec.assert_not_called()
        self.popen.assert_not_called()
        self.assert_kept_original_profile()

    def test_zero_exit_can_handoff_to_a_late_verified_endpoint(self):
        self.process.poll.return_value = 0
        self.endpoint.side_effect = lambda identifier: ENDPOINT if self.clock.value >= 0.2 else None
        self.assertEqual(self.manager.ensure_execution_browser(self.account_id), ENDPOINT)
        self.popen.assert_called_once()
        self.assert_kept_original_profile()

    def test_nonzero_exit_without_an_owner_fails_without_relaunching(self):
        self.process.poll.return_value = 7
        with self.assertRaises(DomainError) as failure:
            self.manager.ensure_execution_browser(self.account_id)
        self.assertEqual(failure.exception.code, "browser_unavailable")
        self.assertIn("退出码 7", str(failure.exception))
        self.popen.assert_called_once()
        self.assertEqual(self.clock.value, 0)
        self.assert_kept_original_profile()

    def test_nonzero_launcher_exit_does_not_override_a_verified_handoff(self):
        self.process.poll.return_value = 9
        self.endpoint.side_effect = [None, ENDPOINT]
        self.assertEqual(self.manager.ensure_execution_browser(self.account_id), ENDPOINT)
        self.popen.assert_called_once()

    def test_live_or_zero_exit_timeout_keeps_the_original_browser(self):
        for exit_code, expected_code in ((None, "browser_busy"), (0, "browser_unavailable")):
            with self.subTest(exit_code=exit_code):
                self.clock.value = 0
                self.manager.processes.clear()
                self.process.poll.return_value = exit_code
                with self.assertRaises(DomainError) as failure:
                    self.manager.ensure_execution_browser(self.account_id, timeout=0.2)
                self.assertEqual(failure.exception.code, expected_code)
                self.assertAlmostEqual(self.clock.value, 0.2)
                self.assert_kept_original_profile()

    def test_missing_profile_is_reported_without_creating_an_empty_directory(self):
        missing = "b" * 32
        with self.assertRaises(DomainError) as failure:
            self.manager.ensure_execution_browser(missing)
        self.assertEqual(failure.exception.code, "account_profile_missing")
        self.assertFalse((self.manager.directory / missing).exists())
        self.popen.assert_not_called()

    def test_unverified_or_disappearing_endpoint_cannot_trigger_another_launch(self):
        for message in ("原窗口为 Edge", "无法确认原 Chrome", "原浏览器连接暂时中断"):
            with self.subTest(message=message):
                self.endpoint.side_effect = ValueError(message)
                with self.assertRaises(DomainError) as failure:
                    self.manager.ensure_execution_browser(self.account_id)
                self.assertEqual(failure.exception.code, "browser_unavailable")
                self.assertIn(message, str(failure.exception))
        self.popen.assert_not_called()

    def test_failed_installation_or_process_start_preserves_the_profile(self):
        self.spec.side_effect = ValueError("未找到 Chrome")
        with self.assertRaises(DomainError) as failure:
            self.manager.ensure_execution_browser(self.account_id)
        self.assertEqual(failure.exception.code, "browser_unavailable")
        self.popen.assert_not_called()
        self.spec.side_effect = None
        self.popen.side_effect = OSError("generated launch failure")
        with self.assertRaises(DomainError) as failure:
            self.manager.ensure_execution_browser(self.account_id)
        self.assertEqual(failure.exception.code, "browser_unavailable")
        self.assert_kept_original_profile()

    def test_cancellation_before_or_during_start_does_not_terminate_chrome(self):
        with self.assertRaises(DomainError) as failure:
            self.manager.ensure_execution_browser(self.account_id, should_cancel=lambda: True)
        self.assertEqual(failure.exception.code, "browser_cancelled")
        self.popen.assert_not_called()
        with self.assertRaises(DomainError) as failure:
            self.manager.ensure_execution_browser(self.account_id, should_cancel=lambda: self.clock.value >= 0.1)
        self.assertEqual(failure.exception.code, "browser_cancelled")
        self.popen.assert_called_once()
        self.assert_kept_original_profile()

    def test_validation_is_rechecked_before_returning_an_endpoint(self):
        problem = DomainError("生成的账号已停用", "account_disabled", 409)
        validate = Mock(side_effect=[None, None, problem])
        self.endpoint.return_value = ENDPOINT
        with self.assertRaises(DomainError) as failure:
            self.manager.ensure_execution_browser(self.account_id, validate=validate)
        self.assertIs(failure.exception, problem)
        self.popen.assert_not_called()

    def test_validation_failure_during_wait_preserves_its_original_error(self):
        problem = DomainError("生成的计划已取消", "execution_stopped", 409)

        def validate():
            if self.clock.value >= 0.1:
                raise problem

        with self.assertRaises(DomainError) as failure:
            self.manager.ensure_execution_browser(self.account_id, validate=validate)
        self.assertIs(failure.exception, problem)
        self.popen.assert_called_once()
        self.assert_kept_original_profile()

    def test_lock_contention_is_included_in_the_timeout_and_can_be_cancelled(self):
        lock = Mock()
        lock.acquire.side_effect = lambda *, timeout: self.clock.sleep(timeout) or False
        self.manager.lock = lock
        with self.assertRaises(DomainError) as failure:
            self.manager.ensure_execution_browser(self.account_id, timeout=0.25)
        self.assertEqual(failure.exception.code, "browser_operation_busy")
        self.assertAlmostEqual(self.clock.value, 0.25)
        lock.release.assert_not_called()
        self.clock.value = 0
        with self.assertRaises(DomainError) as failure:
            self.manager.ensure_execution_browser(self.account_id, should_cancel=lambda: self.clock.value >= 0.1)
        self.assertEqual(failure.exception.code, "browser_cancelled")
        self.popen.assert_not_called()

    def test_concurrent_ensure_requests_launch_only_one_process(self):
        started, ready = threading.Event(), threading.Event()
        self.endpoint.side_effect = lambda identifier: ENDPOINT if ready.is_set() else None

        def launch(*args, **kwargs):
            started.set()
            return self.process

        def wait_for_ready(seconds):
            ready.wait(timeout=1)
            self.clock.sleep(seconds)

        self.popen.side_effect = launch
        self.sleep.side_effect = wait_for_ready
        with ThreadPoolExecutor(max_workers=2) as pool:
            first = pool.submit(self.manager.ensure_execution_browser, self.account_id)
            try:
                self.assertTrue(started.wait(timeout=1))
                second = pool.submit(self.manager.ensure_execution_browser, self.account_id)
            finally:
                ready.set()
            self.assertEqual(first.result(timeout=2), ENDPOINT)
            self.assertEqual(second.result(timeout=2), ENDPOINT)
        self.popen.assert_called_once()

    def test_manual_open_start_is_shared_with_the_execution_wait(self):
        self.manager.open(self.account_id)
        self.endpoint.side_effect = lambda identifier: ENDPOINT if self.clock.value >= 0.2 else None
        self.assertEqual(self.manager.ensure_execution_browser(self.account_id), ENDPOINT)
        self.popen.assert_called_once()
        self.spec.assert_called_once_with(self.account_id, "chrome")

    def test_manual_open_and_navigation_do_not_launch_over_a_non_cdp_owner(self):
        self.owner.return_value = True
        for operation in (lambda: self.manager.open(self.account_id), lambda: self.manager.open_creator(self.account_id)):
            with self.subTest(operation=operation), self.assertRaises(DomainError) as failure:
                operation()
            self.assertEqual(failure.exception.code, "browser_busy")
        self.popen.assert_not_called()

    def test_non_cdp_owner_is_running_and_cannot_be_discarded_or_claimed_closed(self):
        self.owner.return_value = True
        with patch.object(self.manager, "endpoint", return_value=None):
            self.assertTrue(self.manager.is_running(self.account_id))
            with self.assertRaisesRegex(ValueError, "先关闭"):
                self.manager.close(self.account_id)
            with self.assertRaisesRegex(ValueError, "先关闭"):
                self.manager.discard_profile(self.account_id)
        self.assertTrue(self.profile.is_dir())
        self.assert_kept_original_profile()

    def test_closed_proof_rejects_a_retained_live_process_even_without_cdp(self):
        self.manager.processes[self.account_id] = self.process
        with patch.object(self.manager, "endpoint", return_value=None), patch("workbench.browser.os.name", "nt"):
            self.assertFalse(self.manager.execution_browser_closed(self.account_id))
        self.assert_kept_original_profile()

    def test_lost_or_missing_cdp_does_not_prove_exit_while_the_profile_owner_remains(self):
        self.owner.return_value = True
        with patch.object(self.manager, "endpoint", return_value=None), patch("workbench.browser.os.name", "nt"):
            self.assertEqual(self.manager.processes, {})
            self.assertFalse(self.manager.execution_browser_closed(self.account_id))
        self.owner.assert_called_once_with(self.profile)
        self.popen.assert_not_called()

    def test_live_endpoint_does_not_allow_closed_proof_after_the_launcher_exits(self):
        self.process.poll.return_value = 0
        self.manager.processes[self.account_id] = self.process
        with patch.object(self.manager, "endpoint", return_value=ENDPOINT), patch("workbench.browser.os.name", "nt"):
            self.assertFalse(self.manager.execution_browser_closed(self.account_id))

    def test_only_windows_can_prove_exit_after_restart_without_a_retained_process(self):
        with patch.object(self.manager, "endpoint", return_value=None):
            with patch("workbench.browser.os.name", "nt"):
                self.assertTrue(self.manager.execution_browser_closed(self.account_id))
            with patch("workbench.browser.os.name", "posix"):
                self.assertFalse(self.manager.execution_browser_closed(self.account_id))
        self.assertEqual(self.manager.processes, {})
        self.popen.assert_not_called()

    def test_other_platforms_require_the_retained_process_to_have_exited(self):
        self.manager.processes[self.account_id] = self.process
        with patch.object(self.manager, "endpoint", return_value=None), patch("workbench.browser.os.name", "posix"):
            self.assertFalse(self.manager.execution_browser_closed(self.account_id))
            self.process.poll.return_value = 0
            self.assertTrue(self.manager.execution_browser_closed(self.account_id))

    def test_windows_owner_probe_uses_only_the_exact_profile_message_window(self):
        find_window = Mock(return_value=123)
        native = SimpleNamespace(FindWindowExW=find_window)
        with patch("workbench.browser.os.name", "nt"), \
                patch("workbench.browser.ctypes.WinDLL", return_value=native, create=True) as library:
            self.assertTrue(BrowserManager._profile_has_owner(self.manager, self.profile))
        library.assert_called_once_with("user32", use_last_error=True)
        arguments = find_window.call_args.args
        self.assertEqual(arguments[0].value, ctypes.c_void_p(-3).value)
        self.assertEqual(arguments[1:], (None, "Chrome_MessageWindow", str(self.profile.resolve())))
        self.assertEqual(find_window.argtypes, [wintypes.HWND, wintypes.HWND, wintypes.LPCWSTR, wintypes.LPCWSTR])
        self.assertIs(find_window.restype, wintypes.HWND)

    def test_failed_native_owner_check_does_not_allow_a_launch(self):
        self.owner.side_effect = DomainError("生成的窗口检查失败", "browser_unavailable", 409)
        with self.assertRaises(DomainError) as failure:
            self.manager.ensure_execution_browser(self.account_id)
        self.assertEqual(failure.exception.code, "browser_unavailable")
        self.popen.assert_not_called()

    def test_invalid_timeout_or_callbacks_are_rejected_before_starting(self):
        for timeout in (0, -1, True, "10", float("inf"), float("nan")):
            with self.subTest(timeout=timeout), self.assertRaises(ValueError):
                self.manager.ensure_execution_browser(self.account_id, timeout=timeout)
        for options in ({"validate": False}, {"should_cancel": None}):
            with self.subTest(options=options), self.assertRaises(ValueError):
                self.manager.ensure_execution_browser(self.account_id, **options)
        self.popen.assert_not_called()


if __name__ == "__main__":
    unittest.main()
