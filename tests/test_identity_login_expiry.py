"""Recognize explicit creator authentication expiry without launching browsers."""

import shutil
import unittest
from unittest.mock import Mock, patch

import test_douyin_identity as identity_fixture
from workbench.account_login import OwnedBrowserIdentityProbe
from workbench.douyin_identity import read_current_account_identity
from workbench.publisher_types import PublicationPaused


class IdentityLoginExpiryTests(unittest.TestCase):
    def expired_page(self, *, non_button_login=False):
        page = identity_fixture.creator_page()
        page.evaluate.return_value = {"ok": False, "login_required": True}
        if non_button_login:
            labels = ("扫码登录", "验证码登录", "密码登录", "获取验证码", "登录")
            def visible_text(pattern, **options):
                locator = Mock()
                locator.filter.return_value = locator
                locator.count.return_value = sum(bool(pattern.fullmatch(label)) for label in labels)
                return locator
            page.get_by_text.side_effect = visible_text
        return page

    def test_explicit_api_logout_survives_public_identity_whitelist(self):
        page = self.expired_page()
        found = read_current_account_identity(page)
        self.assertTrue(found.get("login_required"))
        self.assertFalse(found["handle"])
        self.assertFalse(found["sec_uid"])
        self.assertFalse(found["nickname"])

    def test_logout_without_a_role_button_stops_immediately_before_upload(self):
        page = self.expired_page(non_button_login=True)
        publisher = identity_fixture.CurrentUserIdentityTests("runTest").publisher()
        publisher._wait = Mock()
        with self.assertRaises(PublicationPaused) as caught:
            publisher._check_identity(page, {"handle": identity_fixture.USER["unique_id"]})
        self.assertEqual(caught.exception.code, "login_required")
        self.assertIn("重新登录", str(caught.exception))
        self.assertEqual(page.get_by_role.return_value.count(), 0)
        page.evaluate.assert_called_once()
        publisher._wait.assert_not_called()

    def test_account_login_probe_reports_waiting_for_login_from_the_same_api_signal(self):
        result = OwnedBrowserIdentityProbe().read_page(self.expired_page())
        self.assertEqual(result["status"], "waiting_login")
        self.assertIn("登录", result["message"])

    def test_unavailable_identity_keeps_its_distinct_diagnostic(self):
        page = identity_fixture.creator_page(ok=False)
        publisher = identity_fixture.CurrentUserIdentityTests("runTest").publisher()
        with patch("workbench.douyin.time.monotonic", side_effect=[0, 2]):
            with self.assertRaises(PublicationPaused) as caught:
                publisher._check_identity(page, {"handle": identity_fixture.USER["unique_id"]})
        self.assertEqual(caught.exception.code, "identity_unverifiable")

    def test_login_words_in_nickname_or_body_are_not_api_logout_evidence(self):
        page = identity_fixture.creator_page([{**identity_fixture.USER, "nickname": "用户未登录"}])
        page.inner_text.return_value = "扫码登录 验证码登录 密码登录 用户未登录 获取验证码"
        publisher = identity_fixture.CurrentUserIdentityTests("runTest").publisher()
        publisher._check_identity(page, {"handle": identity_fixture.USER["unique_id"]})
        page.inner_text.assert_not_called()
        self.assertEqual(OwnedBrowserIdentityProbe().read_page(page)["status"], "authenticated")

    def test_nickname_exactly_login_authenticates_from_the_current_user_api(self):
        page = identity_fixture.creator_page([{**identity_fixture.USER, "nickname": "登录"}])
        locator = Mock()
        locator.filter.return_value = locator
        locator.count.return_value = 1
        page.get_by_text.return_value = locator
        result = OwnedBrowserIdentityProbe().read_page(page)
        self.assertEqual(result["status"], "authenticated")
        self.assertEqual(result["identity"]["nickname"], "登录")
        page.evaluate.assert_called_once()
        page.get_by_text.assert_not_called()

    def test_unknown_api_with_visible_login_words_stays_verifying(self):
        page = identity_fixture.creator_page(ok=False, blocker=True)
        self.assertEqual(OwnedBrowserIdentityProbe().read_page(page)["status"], "verifying")
        page.evaluate.assert_called_once()
        page.get_by_text.assert_not_called()

    def test_named_login_control_can_stop_before_an_api_request(self):
        page = identity_fixture.creator_page()
        page.get_by_role.return_value.count.return_value = 1
        publisher = identity_fixture.CurrentUserIdentityTests("runTest").publisher()
        with self.assertRaises(PublicationPaused) as caught:
            publisher._visible_identity(page)
        self.assertEqual(caught.exception.code, "login_required")
        page.evaluate.assert_not_called()


@unittest.skipUnless(shutil.which("node"), "Node is required for browserless JavaScript schema checks")
class CreatorLoginApiScriptTests(unittest.TestCase):
    def evaluate(self, payload, **changes):
        return identity_fixture.CurrentUserScriptTests("runTest").evaluate_script(payload, **changes)["result"]

    def test_observed_status_eight_and_explicit_message_report_logout(self):
        result = self.evaluate({"status_code": 8, "status_msg": "用户未登录"})
        self.assertEqual(result, {"ok": False, "login_required": True})

    def test_other_status_messages_and_response_origins_do_not_report_logout(self):
        for payload in ({"status_code": 8}, {"status_code": 8, "status_msg": "未知错误"},
                        {"status_code": 9, "status_msg": "用户未登录"},
                        {"status_code": "8", "status_msg": "用户未登录"}):
            with self.subTest(payload=payload):
                self.assertEqual(self.evaluate(payload), {"ok": False})
        self.assertEqual(self.evaluate({"status_code": 8, "status_msg": "用户未登录"},
                                       responseOrigin="https://other.invalid"), {"ok": False})


if __name__ == "__main__":
    unittest.main()
