"""Existing-account display refreshes reuse mocked owned browser endpoints."""

from copy import deepcopy
import json
import unittest
from unittest.mock import patch

import test_account_login as login_fixture
from server import WorkbenchServer


IDENTITY = login_fixture.IDENTITY


class AccountMetadataTests(unittest.TestCase):
    def setUp(self):
        self.fixture = login_fixture.AccountLoginTests("runTest")
        self.fixture.setUp()
        self.addCleanup(self.fixture.doCleanups)
        self.addCleanup(self.fixture.tearDown)
        self.account_id = self.fixture.logged_in_account()
        self.fixture.manager._next_metadata_refresh = 0

    def test_matching_open_account_refreshes_display_without_modifying_publication_history(self):
        self.fixture.submitted_fixture(self.account_id)
        before = self.fixture.store.state()
        opened = deepcopy(self.fixture.browsers.opened)
        self.fixture.authenticate({**IDENTITY, "nickname": "刷新后的平台昵称",
                                   "avatar_url": "https://p3.douyinpic.com/fixture-avatar.jpeg"})
        with patch("workbench.account_login.time.monotonic", return_value=100):
            self.fixture.manager.refresh_metadata()
        after = self.fixture.store.state()
        account = after["accounts"][0]
        self.assertEqual(account["name"], "刷新后的平台昵称")
        self.assertEqual(account["identity"]["avatar_url"], "https://p3.douyinpic.com/fixture-avatar.jpeg")
        self.assertEqual(account["identity"]["handle"], IDENTITY["handle"])
        self.assertEqual(account["identity"]["sec_uid"], IDENTITY["sec_uid"])
        self.assertEqual(after["tasks"], before["tasks"])
        self.assertEqual(after["receipts"], before["receipts"])
        self.assertEqual(self.fixture.browsers.opened, opened)

    def test_refresh_is_limited_to_thirty_second_intervals(self):
        with patch.object(self.fixture.probe, "inspect", wraps=self.fixture.probe.inspect) as inspect:
            with patch("workbench.account_login.time.monotonic", return_value=100):
                self.fixture.manager.refresh_metadata()
            with patch("workbench.account_login.time.monotonic", return_value=129):
                self.fixture.manager.refresh_metadata()
            with patch("workbench.account_login.time.monotonic", return_value=130):
                self.fixture.manager.refresh_metadata()
        self.assertEqual(inspect.call_count, 2)

    def test_closed_browser_is_skipped_without_reopening(self):
        self.fixture.browsers.live.clear()
        opened = deepcopy(self.fixture.browsers.opened)
        with patch.object(self.fixture.probe, "inspect") as inspect:
            self.fixture.manager.refresh_metadata()
        inspect.assert_not_called()
        self.assertEqual(self.fixture.browsers.opened, opened)

    def test_changed_handle_uid_and_login_failure_cannot_update_metadata(self):
        for result in ({"status": "authenticated", "identity": {**IDENTITY, "handle": "another_handle"}},
                       {"status": "authenticated", "identity": {**IDENTITY, "sec_uid": "another_uid"}},
                       {"status": "waiting_login"}):
            with self.subTest(result=result), patch.object(self.fixture.store, "refresh_account_metadata") as refresh:
                self.fixture.probe.result = result
                self.fixture.manager._next_metadata_refresh = 0
                self.fixture.manager.refresh_metadata()
            refresh.assert_not_called()

    def test_stopped_manager_cannot_refresh_metadata(self):
        self.fixture.manager.stop()
        with patch.object(self.fixture.probe, "inspect") as inspect:
            self.fixture.manager.refresh_metadata()
        inspect.assert_not_called()


class AccountActivityTests(unittest.TestCase):
    def setUp(self):
        fixture = login_fixture.AccountLoginTests("runTest")
        fixture.setUp()
        self.addCleanup(fixture.tearDown)
        self.account_id = fixture.logged_in_account()
        self.fixture = fixture
        self.server = WorkbenchServer(("127.0.0.1", 0), fixture.directory,
                                      credentials=login_fixture.ForbiddenCredentials(), start_workers=False,
                                      login_probe_factory=lambda: fixture.probe)
        self.addCleanup(self.server.server_close)
        self.server.browsers = fixture.browsers
        self.server.account_logins.browsers = fixture.browsers

    def account(self):
        return self.server.state("accounts", self.account_id)["accounts"][0]

    def verify(self, result, observed_at):
        self.fixture.probe.result = result
        self.server.account_logins._next_metadata_refresh = 0
        with patch("workbench.account_login.now", return_value=observed_at):
            self.server.account_logins.refresh_metadata()

    def test_open_window_and_stored_binding_do_not_prove_current_login(self):
        before = self.account()
        self.assertTrue(before["browser_open"])
        self.assertEqual(before["login_status"], "unknown")
        self.assertEqual(before["last_verified_login_status"], "signed_in")
        self.assertTrue(before["login_verified_at"])
        self.verify({"status": "waiting_login"}, "2026-11-24T18:10:00+08:00")
        self.assertEqual(self.account(), before)

    def test_current_evidence_is_lightweight_and_distinct_from_account_edits(self):
        before = self.account()
        # Freeze after the onboarding timestamp regardless of test run date.
        first = "2100-01-01T08:10:00+08:00"
        second = "2100-01-01T08:10:31+08:00"
        cursor = self.server.state_cursor()
        result = {"status": "authenticated", "identity": IDENTITY}
        self.verify(result, first)
        self.assertEqual(self.account()["login_status"], "signed_in")
        self.verify(result, second)
        updates = self.server.updates(cursor)
        self.assertFalse(updates["changed"])
        self.assertEqual(updates["account_activity"][self.account_id],
                         {"login_status": "signed_in", "login_verified_at": second,
                          "last_verified_login_status": "signed_in"})
        self.assertEqual(self.account()["updated_at"], before["updated_at"])
        self.fixture.browsers.live.clear()
        self.assertEqual(self.account()["login_status"], "unknown")
        self.assertEqual(self.account()["login_verified_at"], second)
        self.server.account_logins.stop()
        self.assertEqual(self.server.store.state("accounts", self.account_id)["accounts"][0]["login_verified_at"], second)

    def test_logout_and_mismatched_identity_are_distinct_from_unknown(self):
        opened = self.fixture.browsers.opened[:]
        result = {"status": "waiting_login", "login_required": True}
        self.verify(result, "2100-01-01T08:10:00+08:00")
        self.assertEqual(self.account()["login_status"], "signed_out")
        other = {"status": "authenticated", "identity": {**IDENTITY, "handle": "another_handle"}}
        self.verify(other, "2100-01-01T08:10:31+08:00")
        self.assertEqual(self.account()["login_status"], "identity_mismatch")
        self.verify({"status": "verifying", "identity_ambiguous": True}, "2100-01-01T08:11:02+08:00")
        account = self.account()
        self.assertEqual(account["login_status"], "unknown")
        self.assertEqual(account["last_verified_login_status"], "identity_mismatch")
        self.assertEqual(account["login_verified_at"], "2100-01-01T08:10:31+08:00")
        self.assertEqual(account["identity"]["handle"], IDENTITY["handle"])
        self.assertEqual(self.fixture.browsers.opened, opened)

    def test_old_activity_cannot_verify_a_changed_account_binding(self):
        self.verify({"status": "authenticated", "identity": IDENTITY}, "2100-01-01T08:10:00+08:00")
        with self.server.store.write() as db:
            db.execute("UPDATE account_links SET content=? WHERE account_id=?",
                       (json.dumps({**IDENTITY, "handle": "new_public_handle"}), self.account_id))
        account = self.account()
        self.assertEqual(account["login_status"], "unknown")
        self.assertIsNone(account["last_verified_login_status"])
        self.assertIsNone(account["login_verified_at"])

    def test_unreadable_profile_does_not_hide_other_accounts_or_claim_a_window_is_closed(self):
        other = self.server.store.add_account({"name": "另一测试账号"})
        self.verify({"status": "authenticated", "identity": IDENTITY}, "2100-01-01T08:10:00+08:00")
        cursor = self.server.state_cursor()

        def inspect_window(account_id):
            if account_id == self.account_id:
                raise ValueError("登录数据位置异常")
            return False

        with patch.object(self.fixture.browsers, "is_running", side_effect=inspect_window):
            accounts = {account["id"]: account for account in self.server.state("accounts")["accounts"]}
            affected = accounts[self.account_id]
            self.assertEqual(affected["login_status"], "unknown")
            self.assertEqual(affected["last_verified_login_status"], "signed_in")
            self.assertTrue(affected["browser_status_error"])
            self.assertNotIn("trash", affected["allowed_actions"])
            self.assertIsNone(accounts[other]["browser_status_error"])
            self.assertIn("trash", accounts[other]["allowed_actions"])
            updates = self.server.updates(cursor)
            self.assertFalse(updates["changed"])
            self.assertEqual(updates["account_activity"][self.account_id]["login_status"], "unknown")


if __name__ == "__main__":
    unittest.main()
