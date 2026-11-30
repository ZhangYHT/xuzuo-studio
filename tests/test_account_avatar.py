"""Public avatar URL and bounded transport checks with synthetic image bytes."""

import base64
import unittest
from unittest.mock import Mock, patch

from workbench import account_avatar
from workbench.errors import DomainError


PNG = base64.b64decode("iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mNk+A8AAQUBAScY42YAAAAASUVORK5CYII=")
AVATAR = "https://p3.douyinpic.com/fixture-avatar.jpeg"


class AccountAvatarTests(unittest.TestCase):
    def setUp(self):
        account_avatar._CACHE.clear()
        self.store = Mock()
        self.store.connect.return_value.__enter__ = Mock()
        self.store.connect.return_value.__exit__ = Mock(return_value=False)
        self.store.integration.identity.return_value = {"avatar_url": AVATAR}

    def tearDown(self):
        account_avatar._CACHE.clear()

    def opener(self, body=PNG):
        opener = Mock()
        response = Mock()
        response.read.return_value = body
        opener.open.return_value.__enter__ = Mock(return_value=response)
        opener.open.return_value.__exit__ = Mock(return_value=False)
        return opener

    def test_only_observed_official_https_hosts_are_normalized_without_query(self):
        for host in account_avatar.AVATAR_HOSTS:
            address = f"https://{host}/fixture.jpeg?tracking=fixture&signature=fixture-only#fragment"
            self.assertEqual(account_avatar.normalize_avatar_url(address), f"https://{host}/fixture.jpeg")
        self.assertEqual(account_avatar.normalize_avatar_url("https://p3.douyinpic.com:443/fixture.jpeg"), AVATAR.replace("fixture-avatar", "fixture"))
        for address in ("http://p3.douyinpic.com/fixture.jpeg", "https://p3.douyinpic.com.evil.invalid/a",
                        "https://evil-p3.douyinpic.com/a", "https://p99.douyinpic.com/a", "https://127.0.0.1/a",
                        "https://user:password@p3.douyinpic.com/a", "https://p3.douyinpic.com:8443/a",
                        "https://p3.douyinpic.com:bad/a", "https://p3.douyinpic.com/a\\b",
                        "https://p3.douyinpic.com/a\nb", None):
            with self.subTest(address=address):
                self.assertEqual(account_avatar.normalize_avatar_url(address), "")

    def test_transport_uses_saved_public_url_and_caches_image(self):
        self.store.integration.identity.return_value = {"avatar_url": AVATAR + "?signature=fixture-only"}
        opener = self.opener()
        with patch("workbench.account_avatar.urllib.request.build_opener", return_value=opener):
            self.assertEqual(account_avatar.avatar_bytes(self.store, "account-fixture"), (PNG, "image/png"))
            self.assertEqual(account_avatar.avatar_bytes(self.store, "account-fixture"), (PNG, "image/png"))
        opener.open.assert_called_once()
        request = opener.open.call_args.args[0]
        self.assertEqual(request.full_url, AVATAR)
        self.assertFalse(request.has_header("Authorization"))
        self.assertFalse(request.has_header("Cookie"))
        self.assertEqual(opener.open.call_args.kwargs["timeout"], 5)

    def test_missing_unapproved_and_recycled_accounts_cannot_trigger_network(self):
        with patch("workbench.account_avatar.urllib.request.build_opener") as build:
            for address in ("", "https://other.invalid/avatar.png"):
                self.store.integration.identity.return_value = {"avatar_url": address}
                with self.assertRaises(DomainError) as caught:
                    account_avatar.avatar_bytes(self.store, "account-fixture")
                self.assertEqual(caught.exception.code, "avatar_unavailable")
            self.store._row.side_effect = DomainError("记录不存在", "not_found", 404)
            with self.assertRaises(DomainError):
                account_avatar.avatar_bytes(self.store, "removed-fixture")
        build.assert_not_called()

    def test_invalid_oversized_or_unavailable_response_falls_back(self):
        for body in (b"<html>not an image</html>", PNG + b"x" * account_avatar.MAX_AVATAR_BYTES):
            with self.subTest(size=len(body)), patch("workbench.account_avatar.urllib.request.build_opener", return_value=self.opener(body)):
                with self.assertRaises(DomainError) as caught:
                    account_avatar.avatar_bytes(self.store, "account-fixture")
                self.assertEqual(caught.exception.code, "avatar_unavailable")
        with patch("workbench.account_avatar.urllib.request.build_opener", side_effect=OSError("fixture offline")):
            with self.assertRaises(DomainError) as caught:
                account_avatar.avatar_bytes(self.store, "account-fixture")
        self.assertEqual(caught.exception.status, 404)

    def test_redirect_is_refused_and_response_is_closed(self):
        response = Mock()
        with self.assertRaises(DomainError):
            account_avatar._NoRedirect().redirect_request(Mock(), response, 302, "redirect", {}, "https://other.invalid/a")
        response.close.assert_called_once()

    def test_expired_cache_fetches_again(self):
        opener = self.opener()
        with patch("workbench.account_avatar.urllib.request.build_opener", return_value=opener):
            with patch("workbench.account_avatar.time.monotonic", return_value=0):
                account_avatar.avatar_bytes(self.store, "account-fixture")
            with patch("workbench.account_avatar.time.monotonic", return_value=301):
                account_avatar.avatar_bytes(self.store, "account-fixture")
        self.assertEqual(opener.open.call_count, 2)


if __name__ == "__main__":
    unittest.main()
