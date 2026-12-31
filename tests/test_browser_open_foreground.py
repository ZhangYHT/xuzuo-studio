"""Explicit account opens restore only their destination window using fake CDP."""

import sys
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, call, patch

import test_browser_affinity as browser_fixtures
from test_account_navigation import CREATOR_HOME_URL, HOME_URL, IDENTITY, cdp_fixture
from workbench.errors import DomainError
from tests import driver_fixture


UPLOAD_URL = "https://creator.douyin.com/creator-micro/content/upload"


class BrowserOpenForegroundTests(unittest.TestCase):
    def setUp(self):
        browser_fixtures.BrowserAffinityTests.setUp(self)
        self.endpoint = patch.object(self.manager, "execution_endpoint", return_value="http://127.0.0.1:43210")
        self.endpoint.start()
        self.addCleanup(self.endpoint.stop)
        self.popen = patch("workbench.browser.subprocess.Popen")
        self.launch = self.popen.start()
        self.addCleanup(self.popen.stop)

    def test_only_blank_pages_open_a_creator_tab_and_repeated_open_reuses_it(self):
        blank = Mock(url="about:blank")
        module, context, browser, opened = cdp_fixture([blank])

        def navigated(destination, **options):
            opened.url = destination
            context.pages.append(opened)

        opened.goto.side_effect = navigated
        with patch.dict(sys.modules, {driver_fixture.SYNC_API: module}):
            first = self.manager.open(self.account_id)
            self.manager.open(self.account_id)
        self.assertIn("新标签页", first)
        context.new_page.assert_called_once()
        opened.goto.assert_called_once_with(UPLOAD_URL, wait_until="domcontentloaded", timeout=15000)
        self.assertEqual(opened.bring_to_front.call_count, 2)
        blank.goto.assert_not_called()
        blank.close.assert_not_called()
        context.close.assert_not_called()
        browser.close.assert_not_called()
        self.launch.assert_not_called()

    def test_existing_creator_window_is_restored_before_bringing_its_page_forward(self):
        creator = Mock(url=UPLOAD_URL + "?fixture=editing")
        module, context, browser, opened = cdp_fixture([creator], window_state="minimized")
        session = context.new_cdp_session.return_value
        operations = Mock()
        operations.attach_mock(session.send, "send")
        operations.attach_mock(creator.bring_to_front, "front")
        with patch.dict(sys.modules, {driver_fixture.SYNC_API: module}):
            self.manager.open(self.account_id)
        self.assertEqual(operations.mock_calls, [call.send("Browser.getWindowForTarget"),
            call.send("Browser.setWindowBounds", {"windowId": 7, "bounds": {"windowState": "normal"}}), call.front()])
        context.new_cdp_session.assert_called_once_with(creator)
        session.detach.assert_called_once()
        creator.goto.assert_not_called()
        creator.close.assert_not_called()
        context.new_page.assert_not_called()
        browser.close.assert_not_called()

    def test_homepage_and_creator_shortcuts_restore_minimized_exact_destination_tabs(self):
        for destination, open_page in ((HOME_URL, lambda: self.manager.open_homepage(self.account_id, IDENTITY)),
                                       (CREATOR_HOME_URL, lambda: self.manager.open_creator(self.account_id))):
            with self.subTest(destination=destination):
                page = Mock(url=destination)
                editor = Mock(url=UPLOAD_URL)
                module, context, browser, opened = cdp_fixture([editor, page], window_state="minimized")
                with patch.dict(sys.modules, {driver_fixture.SYNC_API: module}):
                    open_page()
                session = context.new_cdp_session.return_value
                session.send.assert_has_calls([call("Browser.getWindowForTarget"),
                    call("Browser.setWindowBounds", {"windowId": 7, "bounds": {"windowState": "normal"}})])
                page.bring_to_front.assert_called_once()
                page.goto.assert_not_called()
                editor.goto.assert_not_called()
                editor.bring_to_front.assert_not_called()
                context.new_page.assert_not_called()

    def test_normal_maximized_and_fullscreen_windows_keep_their_current_state(self):
        for state in ("normal", "maximized", "fullscreen"):
            with self.subTest(state=state):
                creator = Mock(url=UPLOAD_URL)
                module, context, browser, opened = cdp_fixture([creator], window_state=state)
                with patch.dict(sys.modules, {driver_fixture.SYNC_API: module}):
                    self.manager.open(self.account_id)
                context.new_cdp_session.return_value.send.assert_called_once_with("Browser.getWindowForTarget")
                creator.bring_to_front.assert_called_once()

    def test_open_rejects_zero_or_multiple_contexts_without_claiming_success(self):
        for count in (0, 2):
            with self.subTest(count=count):
                module, context, browser, opened = cdp_fixture(context_count=count)
                with patch.dict(sys.modules, {driver_fixture.SYNC_API: module}), self.assertRaises(DomainError) as failure:
                    self.manager.open(self.account_id)
                self.assertEqual(failure.exception.code, "browser_ambiguous")
                context.new_page.assert_not_called()
        self.launch.assert_not_called()

    def test_connection_failure_is_reported_without_launching_a_replacement(self):
        module = SimpleNamespace(sync_playwright=Mock(side_effect=RuntimeError("generated disconnected CDP")))
        with patch.dict(sys.modules, {driver_fixture.SYNC_API: module}), self.assertRaises(DomainError) as failure:
            self.manager.open(self.account_id)
        self.assertEqual(failure.exception.code, "browser_unavailable")
        self.launch.assert_not_called()

    def test_window_query_restore_and_foreground_errors_are_reported_for_existing_tabs(self):
        for failed_operation in ("query", "restore", "front"):
            with self.subTest(operation=failed_operation):
                creator = Mock(url=UPLOAD_URL)
                module, context, browser, opened = cdp_fixture([creator], window_state="minimized")
                session = context.new_cdp_session.return_value
                if failed_operation == "query":
                    session.send.side_effect = RuntimeError("generated window query failure")
                elif failed_operation == "restore":
                    session.send.side_effect = [{"windowId": 7, "bounds": {"windowState": "minimized"}},
                                                RuntimeError("generated window restore failure")]
                else:
                    creator.bring_to_front.side_effect = RuntimeError("generated foreground failure")
                with patch.dict(sys.modules, {driver_fixture.SYNC_API: module}), self.assertRaises(DomainError) as failure:
                    self.manager.open(self.account_id)
                self.assertEqual(failure.exception.code, "browser_unavailable")
                session.detach.assert_called_once()
                creator.close.assert_not_called()
                context.close.assert_not_called()
                browser.close.assert_not_called()
                context.new_page.assert_not_called()
        self.launch.assert_not_called()

    def test_failed_new_creator_tab_is_closed_without_touching_original_pages(self):
        for failed_operation in ("navigate", "restore"):
            with self.subTest(operation=failed_operation):
                blank = Mock(url="about:blank")
                module, context, browser, opened = cdp_fixture([blank], window_state="minimized")
                if failed_operation == "navigate":
                    opened.goto.side_effect = RuntimeError("generated navigation failure")
                else:
                    context.new_cdp_session.return_value.send.side_effect = [
                        {"windowId": 7, "bounds": {"windowState": "minimized"}}, RuntimeError("generated restore failure")]
                with patch.dict(sys.modules, {driver_fixture.SYNC_API: module}), self.assertRaises(DomainError) as failure:
                    self.manager.open(self.account_id)
                self.assertEqual(failure.exception.code, "browser_unavailable")
                opened.close.assert_called_once()
                blank.close.assert_not_called()
                blank.goto.assert_not_called()
                context.close.assert_not_called()
                browser.close.assert_not_called()
        self.launch.assert_not_called()

    def test_original_account_validation_is_rechecked_after_connecting(self):
        module, context, browser, opened = cdp_fixture()
        problem = DomainError("生成的账号已回收", "not_found", 404)
        validate = Mock(side_effect=[None, problem])
        with patch.dict(sys.modules, {driver_fixture.SYNC_API: module}), self.assertRaises(DomainError) as failure:
            self.manager.open(self.account_id, validate=validate)
        self.assertIs(failure.exception, problem)
        context.new_page.assert_not_called()
        self.launch.assert_not_called()


if __name__ == "__main__":
    unittest.main()
