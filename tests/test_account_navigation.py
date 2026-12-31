"""Fixed account destinations use owned Chrome profiles and isolated tabs."""

from concurrent.futures import ThreadPoolExecutor
from http.client import HTTPConnection
import json
from pathlib import Path
import sys
import threading
from types import SimpleNamespace
import unittest
from unittest.mock import MagicMock, Mock, patch
from uuid import uuid4

import test_browser_affinity as browser_fixtures
import test_integration as integration_fixtures
from server import WorkbenchServer
from workbench.browser import CREATOR_HOME_URL
from workbench.creator_moderation import CREATOR_MANAGE_URL
from workbench.errors import DomainError
from tests import driver_fixture


IDENTITY = {"source": "browser_login", "handle": "fixture_handle", "sec_uid": "fixture_public_sec_uid"}
HOME_URL = "https://www.douyin.com/user/fixture_public_sec_uid"


def cdp_fixture(pages=None, context_count=1, window_state="normal"):
    page = Mock()
    context = Mock(pages=pages or [])
    context.new_page.return_value = page
    context.new_cdp_session.return_value.send.return_value = {"windowId": 7, "bounds": {"windowState": window_state}}
    browser = Mock(contexts=[context] * context_count)
    playwright = Mock()
    playwright.chromium.connect_over_cdp.return_value = browser
    manager = MagicMock()
    manager.__enter__.return_value = playwright
    module = SimpleNamespace(sync_playwright=Mock(return_value=manager))
    return module, context, browser, page


class BrowserAccountNavigationTests(unittest.TestCase):
    install = browser_fixtures.BrowserAffinityTests.install
    record = browser_fixtures.BrowserAffinityTests.record
    version_connection = browser_fixtures.BrowserAffinityTests.version_connection

    def setUp(self):
        browser_fixtures.BrowserAffinityTests.setUp(self)
        self.install(self.chrome)
        self.record(r"C:\previous-install\chrome.exe")

    def test_existing_editor_is_preserved_and_destination_opens_in_a_new_tab(self):
        editor = Mock(url="https://creator.douyin.com/creator-micro/content/upload?fixture=editing")
        module, context, browser, page = cdp_fixture([editor])
        with patch.object(self.manager, "execution_endpoint", return_value="http://127.0.0.1:12345"), \
                patch.dict(sys.modules, {driver_fixture.SYNC_API: module}), \
                patch.object(self.manager, "launch_spec") as resolve, \
                patch("workbench.browser.subprocess.Popen") as launch:
            message = self.manager.open_homepage(self.account_id, IDENTITY)
        page.goto.assert_called_once_with(HOME_URL, wait_until="domcontentloaded", timeout=15000)
        page.bring_to_front.assert_called_once()
        context.new_page.assert_called_once()
        editor.goto.assert_not_called()
        editor.close.assert_not_called()
        editor.bring_to_front.assert_not_called()
        context.close.assert_not_called()
        browser.close.assert_not_called()
        resolve.assert_not_called()
        launch.assert_not_called()
        self.assertIn("新标签页", message)

    def test_existing_destination_tab_is_reused_without_navigating_it(self):
        home = Mock(url=HOME_URL)
        module, context, browser, page = cdp_fixture([home])
        with patch.object(self.manager, "execution_endpoint", return_value="http://127.0.0.1:12345"), \
                patch.dict(sys.modules, {driver_fixture.SYNC_API: module}):
            self.manager.open_homepage(self.account_id, IDENTITY)
        home.bring_to_front.assert_called_once()
        home.goto.assert_not_called()
        home.close.assert_not_called()
        context.new_page.assert_not_called()
        browser.close.assert_not_called()

    def test_repeated_destination_open_creates_and_navigates_only_one_tab(self):
        destinations = ((HOME_URL, lambda: self.manager.open_homepage(self.account_id, IDENTITY)),
                        (CREATOR_HOME_URL, lambda: self.manager.open_creator(self.account_id)))
        for destination, open_page in destinations:
            with self.subTest(destination=destination):
                editor = Mock(url="https://creator.douyin.com/creator-micro/content/upload")
                module, context, browser, page = cdp_fixture([editor])
                page.url = destination
                page.goto.side_effect = lambda *args, **kwargs: context.pages.append(page)
                with patch.object(self.manager, "execution_endpoint", return_value="http://127.0.0.1:12345"), \
                        patch.dict(sys.modules, {driver_fixture.SYNC_API: module}):
                    open_page()
                    open_page()
                context.new_page.assert_called_once()
                page.goto.assert_called_once()
                self.assertEqual(page.bring_to_front.call_count, 2)
                editor.goto.assert_not_called()
                editor.close.assert_not_called()

    def test_zero_or_multiple_cdp_contexts_are_rejected_before_opening_a_tab(self):
        for count in (0, 2):
            with self.subTest(contexts=count):
                module, context, browser, page = cdp_fixture(context_count=count)
                with patch.object(self.manager, "execution_endpoint", return_value="http://127.0.0.1:12345"), \
                        patch.dict(sys.modules, {driver_fixture.SYNC_API: module}), \
                        patch("workbench.browser.subprocess.Popen") as launch:
                    with self.assertRaises(DomainError) as error:
                        self.manager.open_creator(self.account_id)
                self.assertEqual(error.exception.code, "browser_ambiguous")
                context.new_page.assert_not_called()
                launch.assert_not_called()

    def test_navigation_failure_closes_only_the_new_tab_and_never_launches_a_replacement(self):
        editor = Mock(url="https://creator.douyin.com/creator-micro/content/upload")
        module, context, browser, page = cdp_fixture([editor])
        page.goto.side_effect = RuntimeError("fixture navigation failed")
        with patch.object(self.manager, "execution_endpoint", return_value="http://127.0.0.1:12345"), \
                patch.dict(sys.modules, {driver_fixture.SYNC_API: module}), \
                patch("workbench.browser.subprocess.Popen") as launch:
            with self.assertRaises(DomainError) as error:
                self.manager.open_creator(self.account_id)
        self.assertEqual(error.exception.code, "browser_unavailable")
        page.close.assert_called_once()
        editor.close.assert_not_called()
        editor.goto.assert_not_called()
        context.close.assert_not_called()
        browser.close.assert_not_called()
        launch.assert_not_called()

    def test_missing_profile_is_reported_without_creating_a_new_directory(self):
        identifier = "b" * 32
        profile = self.manager.directory / identifier
        with patch("workbench.browser.subprocess.Popen") as launch:
            with self.assertRaises(DomainError) as error:
                self.manager.open_creator(identifier)
        self.assertEqual(error.exception.code, "account_profile_missing")
        self.assertFalse(profile.exists())
        launch.assert_not_called()

    def test_closed_browser_launches_chrome_with_the_original_profile_and_guard(self):
        before = (self.profile / "Last Browser").read_bytes()
        with patch.object(self.manager, "execution_endpoint", return_value=None), \
                patch("workbench.browser.subprocess.Popen") as launch:
            self.manager.open_homepage(self.account_id, IDENTITY)
        arguments = launch.call_args.args[0]
        self.assertEqual(arguments[0], str(self.chrome))
        self.assertIn("--disable-features=AutofillAiWalletPrivatePasses", arguments)
        self.assertIn("--user-data-dir=" + str(self.profile.resolve()), arguments)
        self.assertIn("--new-tab", arguments)
        self.assertEqual(arguments[-1], HOME_URL)
        self.assertEqual((self.profile / "Last Browser").read_bytes(), before)
        self.assertEqual(list(self.manager.directory.iterdir()), [self.profile])

    def test_closed_browser_cannot_fall_back_to_edge(self):
        self.chrome.unlink()
        self.install(self.edge)
        with patch.object(self.manager, "execution_endpoint", return_value=None), \
                patch("workbench.browser.subprocess.Popen") as launch:
            with self.assertRaisesRegex(ValueError, "Chrome"):
                self.manager.open_creator(self.account_id)
        launch.assert_not_called()

    def test_existing_edge_endpoint_is_rejected_before_tab_or_process_creation(self):
        connection = self.version_connection(user_agent="Mozilla/5.0 Chrome/153.0.0.0 Edg/153.0.0.0")
        with patch.object(self.manager, "endpoint", return_value="http://127.0.0.1:12345"), \
                patch("workbench.browser.HTTPConnection", return_value=connection), \
                patch("workbench.browser.subprocess.Popen") as launch:
            with self.assertRaisesRegex(ValueError, "Edge"):
                self.manager.open_creator(self.account_id)
        launch.assert_not_called()

    def test_starting_process_without_cdp_reports_busy(self):
        process = Mock()
        process.poll.return_value = None
        self.manager.processes[self.account_id] = process
        with patch.object(self.manager, "execution_endpoint", return_value=None), \
                patch("workbench.browser.subprocess.Popen") as launch:
            with self.assertRaises(DomainError) as error:
                self.manager.open_creator(self.account_id)
        self.assertEqual(error.exception.code, "browser_busy")
        launch.assert_not_called()

    def test_validation_and_busy_callbacks_can_stop_a_launch(self):
        with patch.object(self.manager, "execution_endpoint", return_value=None), \
                patch("workbench.browser.subprocess.Popen") as launch:
            with self.assertRaises(DomainError):
                self.manager.open_creator(self.account_id, before_launch=Mock(side_effect=DomainError("fixture busy", "browser_busy", 409)))
            with self.assertRaises(DomainError):
                self.manager.open_creator(self.account_id, validate=Mock(side_effect=DomainError("fixture removed", "not_found", 404)))
        launch.assert_not_called()

    def test_homepage_uses_only_verified_public_ids(self):
        invalid = [None, {}, {"nickname": "同名账号"}, {"handle": "fixture_handle"},
                   {"sec_uid": "fixture_public_uid"}, {"source": "browser_login", "sec_uid": "../other"},
                   {"source": "browser_login", "uid": True}, {"source": "browser_login", "uid": "0"}]
        with patch.object(self.manager, "_open_destination") as navigate:
            for identity in invalid:
                with self.subTest(identity=identity), self.assertRaises(DomainError) as error:
                    self.manager.open_homepage(self.account_id, identity)
                self.assertEqual(error.exception.code, "account_public_identity_missing")
        navigate.assert_not_called()
        with patch.object(self.manager, "_open_destination") as navigate:
            self.manager.open_homepage(self.account_id, {"source": "browser_login", "uid": "123456789"})
        self.assertEqual(navigate.call_args.args[1], "https://www.douyin.com/user/123456789")

    def test_rejected_view_leaves_any_existing_creator_and_editor_tabs_untouched(self):
        old_management = Mock(url=CREATOR_MANAGE_URL)
        editor = Mock(url="https://creator.douyin.com/creator-micro/content/upload")
        module, context, browser, opened = cdp_fixture([old_management, editor])
        with patch.object(self.manager, "execution_endpoint", return_value="http://127.0.0.1:12345"), \
                patch.dict(sys.modules, {driver_fixture.SYNC_API: module}), \
                patch("workbench.creator_moderation.show_rejected") as filter_page, \
                patch("workbench.browser.subprocess.Popen") as launch:
            self.manager.open_rejected(self.account_id, IDENTITY)
        opened.goto.assert_called_once_with(CREATOR_MANAGE_URL, wait_until="domcontentloaded", timeout=4000)
        filter_page.assert_called_once_with(opened, IDENTITY)
        self.assertEqual(old_management.mock_calls, [])
        self.assertEqual(editor.mock_calls, [])
        launch.assert_not_called()

    def test_rejected_navigation_and_filter_do_not_block_publication_connections(self):
        other = uuid4().hex
        (self.profile.parent / other).mkdir()
        endpoints = {self.account_id: "http://127.0.0.1:12345", other: "http://127.0.0.1:12346"}
        for waiting_stage in ("navigation", "filter"):
            with self.subTest(waiting_stage=waiting_stage):
                reached, release = threading.Event(), threading.Event()
                editor = Mock(url="https://creator.douyin.com/creator-micro/content/upload")
                module, context, browser, page = cdp_fixture([editor])

                def hold(*args, **kwargs):
                    reached.set()
                    self.assertTrue(release.wait(4), "Review fixture did not release its blocked operation")

                if waiting_stage == "navigation":
                    page.goto.side_effect = hold
                with patch.object(self.manager, "execution_endpoint", side_effect=endpoints.__getitem__), \
                        patch.dict(sys.modules, {driver_fixture.SYNC_API: module}), \
                        patch("workbench.creator_moderation.show_rejected", side_effect=hold if waiting_stage == "filter" else None), \
                        patch("workbench.browser.subprocess.Popen") as launch, ThreadPoolExecutor(max_workers=1) as review:
                    pending = review.submit(self.manager.open_rejected, self.account_id, IDENTITY)
                    try:
                        self.assertTrue(reached.wait(2), "Review fixture did not reach its blocked operation")
                        for account_id, endpoint in endpoints.items():
                            self.assertEqual(self.manager.ensure_execution_browser(account_id, timeout=0.25), endpoint)
                        self.assertFalse(pending.done())
                    finally:
                        release.set()
                    self.assertIn("未通过", pending.result(timeout=2))
                context.new_page.assert_called_once()
                self.assertEqual(editor.mock_calls, [])
                browser.close.assert_not_called()
                launch.assert_not_called()

    def test_cold_rejected_view_uses_only_original_chrome_then_creator_management(self):
        module, context, browser, opened = cdp_fixture()
        endpoint = "http://127.0.0.1:12345"
        before_launch = Mock()
        with patch.object(self.manager, "execution_endpoint", side_effect=[None, endpoint, endpoint]), \
                patch.dict(sys.modules, {driver_fixture.SYNC_API: module}), \
                patch("workbench.creator_moderation.show_rejected"), \
                patch("workbench.browser.subprocess.Popen") as launch:
            self.manager.open_rejected(self.account_id, IDENTITY, before_launch=before_launch)
        before_launch.assert_called_once()
        self.assertEqual(launch.call_args.args[0][-1], "about:blank")
        self.assertIn("--disable-features=AutofillAiWalletPrivatePasses", launch.call_args.args[0])
        self.assertIn("--user-data-dir=" + str(self.profile.resolve()), launch.call_args.args[0])
        opened.goto.assert_called_once_with(CREATOR_MANAGE_URL, wait_until="domcontentloaded", timeout=4000)


class AccountNavigationHTTPTests(unittest.TestCase):
    def setUp(self):
        self.fixture = integration_fixtures.IntegrationTests()
        self.fixture.setUp()
        self.addCleanup(self.fixture.doCleanups)
        self.addCleanup(self.fixture.tearDown)
        self.fixture.connect_and_bind()
        self.directory = self.fixture.directory
        self.account = self.fixture.account_id
        self.server = WorkbenchServer(("127.0.0.1", 0), self.directory, credentials=self.fixture.credentials,
                                     bridge_transport=self.fixture.bridge, start_workers=False)
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()
        self.addCleanup(self.stop)
        self.store = self.server.store
        self.profile = self.server.browsers.directory / self.account
        self.profile.mkdir(parents=True)
        endpoint = patch.object(self.server.browsers, "execution_endpoint", return_value=None)
        self.endpoint = endpoint.start()
        self.addCleanup(endpoint.stop)
        spec = patch.object(self.server.browsers, "launch_spec", return_value={"channel": "chrome", "executable_path": "C:/fixture/chrome.exe"})
        self.spec = spec.start()
        self.addCleanup(spec.stop)
        launch = patch("workbench.browser.subprocess.Popen")
        self.launch = launch.start()
        self.addCleanup(launch.stop)

    def stop(self):
        self.server.shutdown()
        self.server.server_close()
        self.thread.join(timeout=5)

    def request(self, operation, data=None, *, identifier=None, expected=200, version="v2", method="POST"):
        identifier = self.account if identifier is None else identifier
        connection = HTTPConnection("127.0.0.1", self.server.server_port, timeout=10)
        try:
            connection.request(method, f"/api/{version}/accounts/{identifier}/{operation}",
                               json.dumps({"idempotency_key": uuid4().hex} if data is None else data).encode(),
                               {"X-Workspace-Token": self.server.workspace_token, "Content-Type": "application/json"})
            response = connection.getresponse()
            result = json.loads(response.read())
            self.assertEqual(response.status, expected, result)
            return result
        finally:
            connection.close()

    def test_homepage_and_creator_routes_accept_standard_intent_keys_and_fixed_targets(self):
        before = self.store.state()["executor"]
        self.assertIn("主页", self.request("open-homepage")["message"])
        self.assertEqual(self.launch.call_args.args[0][-1], "https://www.douyin.com/user/" + integration_fixtures.CENTRAL_ACCOUNT["sec_uid"])
        self.assertIn("创作者中心", self.request("open-creator")["message"])
        self.assertEqual(self.launch.call_args.args[0][-1], CREATOR_HOME_URL)
        self.assertEqual(self.store.state()["executor"], before)
        self.assertEqual(self.store.state()["tasks"], [])

    def test_disabled_account_can_open_both_read_only_destinations(self):
        account = self.store.get_account(self.account)
        self.store.update_account(self.account, {"expected_revision": account["revision"], "status": "disabled"})
        self.request("open-homepage")
        self.request("open-creator")
        self.assertEqual(self.launch.call_count, 2)
        self.assertEqual(self.store.get_account(self.account)["status"], "disabled")

    def test_trashed_and_missing_accounts_are_rejected_without_browser_actions(self):
        account = self.store.get_account(self.account)
        self.store.recycle("accounts", self.account, {"expected_revision": account["revision"]})
        for operation in ("open-homepage", "open-creator"):
            self.assertEqual(self.request(operation, expected=404)["code"], "not_found")
            self.assertEqual(self.request(operation, identifier="b" * 32, expected=404)["code"], "not_found")
        self.endpoint.assert_not_called()
        self.launch.assert_not_called()

    def test_missing_public_uid_reports_the_required_reverification(self):
        other = self.store.add_account({"name": "同名昵称", "handle": "fixture_without_uid"})
        result = self.request("open-homepage", identifier=other, expected=409)
        self.assertEqual(result["code"], "account_public_identity_missing")
        self.assertIn("核验", result["error"])
        self.launch.assert_not_called()

    def test_route_rejects_arbitrary_urls_and_page_parameters(self):
        for operation in ("open-homepage", "open-creator"):
            for data in ({"url": "https://other.invalid/"}, {"destination": CREATOR_HOME_URL}, {"items": []}):
                result = self.request(operation, data, expected=422)
                self.assertEqual(result["code"], "invalid_destination")
        self.endpoint.assert_not_called()
        self.launch.assert_not_called()

    def running_publication(self):
        plan = self.fixture.plan()
        self.store.start_plan(plan["id"], {"expected_revision": 1})
        attempt = self.store.claim_execution()
        self.assertIsNotNone(attempt)
        return attempt

    def test_running_publication_without_cdp_reports_busy_without_relaunch(self):
        attempt = self.running_publication()
        result = self.request("open-creator", expected=409)
        self.assertEqual(result["code"], "browser_busy")
        self.spec.assert_not_called()
        self.launch.assert_not_called()
        self.assertEqual(self.store.state()["tasks"][0]["status"], "running")
        self.assertEqual(self.store.state()["tasks"][0]["id"], attempt["id"])

    def test_running_publication_with_cdp_opens_a_new_tab_and_preserves_its_editor(self):
        self.running_publication()
        self.endpoint.return_value = "http://127.0.0.1:12345"
        editor = Mock(url="https://creator.douyin.com/creator-micro/content/upload?fixture=publishing")
        module, context, browser, opened = cdp_fixture([editor])
        with patch.dict(sys.modules, {driver_fixture.SYNC_API: module}):
            self.request("open-homepage")
            self.request("open-creator")
        self.assertEqual(context.new_page.call_count, 2)
        editor.goto.assert_not_called()
        editor.close.assert_not_called()
        editor.bring_to_front.assert_not_called()
        context.close.assert_not_called()
        browser.close.assert_not_called()
        self.launch.assert_not_called()
        self.assertEqual(self.store.state()["tasks"][0]["status"], "running")

    def test_running_capture_without_cdp_does_not_launch_another_chrome(self):
        task = self.fixture.plan()
        receipt = self.fixture.manual_receipt(task)
        self.store.update_receipt(receipt["id"], {"expected_revision": 1,
            "url": "https://www.douyin.com/note/" + integration_fixtures.POST_ID})
        self.store.captures.schedule(receipt["id"])
        self.assertIsNotNone(self.store.captures.claim())
        self.assertEqual(self.request("open-creator", expected=409)["code"], "browser_busy")
        self.launch.assert_not_called()

    def test_original_open_route_remains_available(self):
        self.assertIn("message", self.request("open"))
        self.assertEqual(self.launch.call_args.args[0][-1], "https://creator.douyin.com/creator-micro/content/upload")

    def test_rejected_route_opens_only_known_identity_and_reports_verified_filter(self):
        with patch.object(self.server.browsers, "open_rejected", return_value="fixture selected") as action:
            self.assertEqual(self.request("open-rejected", version="v4"), {"ok": True, "filtered": True, "message": "fixture selected"})
        self.assertEqual(action.call_args.args[0], self.account)
        self.assertEqual(action.call_args.args[1]["sec_uid"], integration_fixtures.CENTRAL_ACCOUNT["sec_uid"])
        self.launch.assert_not_called()

    def test_rejected_route_rejects_urls_wrong_method_and_missing_account_before_browser_action(self):
        with patch.object(self.server.browsers, "open_rejected") as action:
            self.assertEqual(self.request("open-rejected", {"url": "https://other.invalid/"},
                                          version="v4", expected=422)["code"], "invalid_destination")
            self.assertEqual(self.request("open-rejected", version="v4", method="PATCH", expected=405)["code"], "method_not_allowed")
            self.assertEqual(self.request("open-rejected", identifier="b" * 32,
                                          version="v4", expected=404)["code"], "not_found")
        action.assert_not_called()
        self.launch.assert_not_called()

    def test_completed_task_link_accepts_same_frozen_handle_when_no_sec_uid_was_recorded(self):
        task = self.fixture.plan()
        self.fixture.manual_receipt(task)
        with self.store.write() as db:
            frozen = {"handle": integration_fixtures.CENTRAL_ACCOUNT["handle"].upper()}
            db.execute("UPDATE tasks SET snapshot=json_set(snapshot,'$.publisher_identity',json(?)) WHERE id=?",
                       (json.dumps(frozen), task["id"]))
        row, = self.store.publication_queue("completed")["items"]
        self.assertIn("open-rejected", row["allowed_actions"])
        with patch.object(self.server.browsers, "open_rejected", return_value="fixture selected") as action:
            result = self.request("open-rejected", {"task_id": task["id"]}, version="v4")
        self.assertTrue(result["filtered"])
        self.assertEqual(action.call_args.args[0], self.account)
        self.launch.assert_not_called()

    def test_completed_task_link_rejects_wrong_account_disabled_account_or_missing_frozen_identity(self):
        task = self.fixture.plan()
        other = self.store.add_account({"name": "另一个隔离账号", "handle": "different-creator"})
        endpoint = {"task_id": task["id"]}
        with patch.object(self.server.browsers, "open_rejected") as action:
            self.assertEqual(self.request("open-rejected", endpoint, version="v4", expected=409)["code"], "queue_account_unavailable")
            self.fixture.manual_receipt(task)
            self.assertEqual(self.request("open-rejected", endpoint, identifier=other, version="v4", expected=409)["code"],
                             "queue_account_unavailable")
            self.assertEqual(self.request("open-rejected", {"task_id": None}, version="v4", expected=422)["field"], "task_id")
            account = self.store.get_account(self.account)
            self.store.update_account(self.account, {"expected_revision": account["revision"], "status": "disabled"})
            self.assertNotIn("open-rejected", self.store.publication_queue("completed")["items"][0]["allowed_actions"])
            self.assertEqual(self.request("open-rejected", endpoint, version="v4", expected=409)["code"], "queue_account_unavailable")
            self.store.update_account(self.account, {"expected_revision": self.store.get_account(self.account)["revision"], "status": "active"})
            with self.store.write() as db:
                db.execute("UPDATE tasks SET snapshot=json_remove(snapshot,'$.publisher_identity') WHERE id=?", (task["id"],))
            self.assertNotIn("open-rejected", self.store.publication_queue("completed")["items"][0]["allowed_actions"])
            self.assertEqual(self.request("open-rejected", endpoint, version="v4", expected=409)["code"], "queue_account_unavailable")
        action.assert_not_called()

    def test_completed_task_link_rechecks_binding_immediately_before_opening(self):
        task = self.fixture.plan()
        self.fixture.manual_receipt(task)
        endpoint = {"task_id": task["id"]}
        attempted_launch = Mock()

        def attempt_open(_, _identity, *, validate, before_launch):
            validate()
            account = self.store.get_account(self.account)
            self.store.integration.bind_account(self.account, {"expected_revision": account["revision"], "handle": "rebound-other-creator"})
            before_launch()
            attempted_launch()

        with patch.object(self.server.browsers, "open_rejected", side_effect=attempt_open):
            self.assertEqual(self.request("open-rejected", endpoint, version="v4", expected=409)["code"], "queue_account_unavailable")
        attempted_launch.assert_not_called()
        self.assertNotIn("open-rejected", self.store.publication_queue("completed")["items"][0]["allowed_actions"])
        with patch.object(self.server.browsers, "open_rejected") as action:
            self.assertEqual(self.request("open-rejected", endpoint, version="v4", expected=409)["code"], "queue_account_unavailable")
        action.assert_not_called()


if __name__ == "__main__":
    unittest.main()
