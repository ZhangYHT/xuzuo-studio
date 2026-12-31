"""Current-user API identity regressions without starting a browser."""

from copy import deepcopy
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
from pathlib import Path
import shutil
import subprocess
import threading
import unittest
from unittest.mock import Mock, patch

from workbench.account_login import OwnedBrowserIdentityProbe
from workbench.douyin import DouyinPublisher
from workbench.douyin_identity import CURRENT_USER_SCRIPT, read_current_account_identity
from workbench.publisher_types import PublicationPaused
from tests import driver_fixture


USER = {"sec_uid": "fixture_public_uid", "nickname": "接口虚构账号",
        "unique_id": "Fixture_Handle", "short_id": "5829"}


def creator_page(users=None, *, ok=True, blocker=False, url="https://creator.douyin.com/creator-micro/home"):
    page = Mock()
    page.url = url
    page.evaluate.return_value = {"ok": ok, "users": deepcopy([USER] if users is None else users)}
    text = Mock()
    text.filter.return_value = text
    text.count.return_value = int(blocker)
    page.get_by_text.return_value = text
    page.get_by_role.return_value = text
    return page


class CurrentUserIdentityTests(unittest.TestCase):
    def test_current_user_api_authenticates_without_dom_navigation(self):
        page = creator_page()
        result = OwnedBrowserIdentityProbe().read_page(page)
        self.assertEqual(result["status"], "authenticated")
        self.assertEqual(result["identity"], {"handle": USER["unique_id"], "sec_uid": USER["sec_uid"], "nickname": USER["nickname"]})
        page.get_by_test_id.assert_not_called()
        page.locator.assert_not_called()

    def test_public_avatar_url_is_optional_and_does_not_change_identity(self):
        page = creator_page([{**USER, "avatar_url": "https://p11.douyinpic.com/fixture.jpeg?tracking=fixture"}])
        identity = OwnedBrowserIdentityProbe().read_page(page)["identity"]
        self.assertEqual(identity["avatar_url"], "https://p11.douyinpic.com/fixture.jpeg")
        self.assertEqual(identity["handle"], USER["unique_id"])
        page = creator_page([{**USER, "avatar_url": "https://other.invalid/fixture.jpeg"}])
        self.assertNotIn("avatar_url", OwnedBrowserIdentityProbe().read_page(page)["identity"])

    def test_new_account_waits_for_public_handle_even_when_sec_uid_is_known(self):
        result = OwnedBrowserIdentityProbe().read_page(creator_page([{**USER, "unique_id": "", "short_id": "0"}]))
        self.assertEqual(result["status"], "verifying")

    def test_short_id_is_used_only_when_unique_id_is_empty(self):
        for short_id in ("5829", 5829):
            with self.subTest(short_id=short_id):
                page = creator_page([{**USER, "unique_id": "", "short_id": short_id}])
                self.assertEqual(read_current_account_identity(page)["handle"], {"5829"})
        self.assertEqual(read_current_account_identity(creator_page())["handle"], {"Fixture_Handle"})

    def test_uid_cannot_supply_sec_uid_or_public_handle(self):
        page = creator_page([{"uid": "numeric_fixture_uid", "nickname": "虚构昵称"}])
        found = read_current_account_identity(page)
        self.assertEqual(found["sec_uid"], set())
        self.assertEqual(found["handle"], set())
        self.assertEqual(OwnedBrowserIdentityProbe().read_page(page)["status"], "verifying")

    def test_malformed_empty_and_oversized_fields_are_rejected(self):
        for changes in ({"sec_uid": 123}, {"unique_id": True}, {"nickname": []}, {"short_id": -1},
                        {"short_id": 2**53}, {"sec_uid": "bad/value"}, {"unique_id": "bad handle"},
                        {"sec_uid": "x" * 257}, {"unique_id": "x" * 65}):
            with self.subTest(changes=changes):
                self.assertFalse(read_current_account_identity(creator_page([{**USER, **changes}]))["handle"])
        for users in ([], [{}], [None], "invalid"):
            with self.subTest(users=users):
                self.assertFalse(read_current_account_identity(creator_page(users))["sec_uid"])

    def test_alias_conflicts_are_marked_ambiguous(self):
        for field in USER:
            with self.subTest(field=field):
                page = creator_page([USER, {**USER, field: "conflicting_fixture"}])
                result = OwnedBrowserIdentityProbe().read_page(page)
                self.assertEqual(result["status"], "verifying")
                self.assertTrue(result["identity_ambiguous"])

    def test_equal_aliases_share_one_identity(self):
        self.assertEqual(OwnedBrowserIdentityProbe().read_page(creator_page([USER, USER]))["status"], "authenticated")

    def test_aliases_need_shared_stable_identity_before_merging(self):
        for users in ([{"unique_id": "handle_a"}, {"sec_uid": "uid_b"}],
                      [{"unique_id": "handle_a"}, {"short_id": "5829"}],
                      [{"unique_id": "handle_a", "short_id": "0"}, {"sec_uid": "uid_b", "short_id": 0}]):
            with self.subTest(users=users):
                self.assertTrue(read_current_account_identity(creator_page(users))["ambiguous"])

    def test_shared_uid_allows_complementary_alias_fields(self):
        users = [{"sec_uid": "shared_fixture_uid", "unique_id": "shared_fixture_handle"},
                 {"sec_uid": "shared_fixture_uid", "short_id": "5829"}]
        found = read_current_account_identity(creator_page(users))
        self.assertFalse(found["ambiguous"])
        self.assertEqual(found["handle"], {"shared_fixture_handle"})

    def test_casefolded_shared_handle_allows_alias_merge(self):
        found = read_current_account_identity(creator_page([USER, {**USER, "unique_id": "fixture_HANDLE"}]))
        self.assertFalse(found["ambiguous"])
        self.assertEqual(len(found["handle"]), 1)

    def test_zero_short_id_is_missing_and_cannot_authenticate(self):
        for short_id in (0, "0"):
            with self.subTest(short_id=short_id):
                found = read_current_account_identity(creator_page([{"short_id": short_id}]))
                self.assertEqual(found["handle"], set())
                self.assertEqual(found["sec_uid"], set())

    def test_visible_login_words_do_not_override_authenticated_api(self):
        page = creator_page(blocker=True)
        self.assertEqual(OwnedBrowserIdentityProbe().read_page(page)["status"], "authenticated")
        page.evaluate.assert_called_once()
        page.get_by_text.assert_not_called()

    def test_api_failure_cannot_fall_back_to_dom_identity(self):
        page = creator_page(ok=False)
        self.assertEqual(OwnedBrowserIdentityProbe().read_page(page)["status"], "verifying")
        page.locator.assert_not_called()
        page.get_by_test_id.assert_not_called()

    def test_wrong_origin_is_rejected_before_page_evaluation(self):
        for url in ("https://www.douyin.com/creator-micro/home", "http://creator.douyin.com/creator-micro/home",
                    "https://creator.douyin.com.evil.invalid/creator-micro/home"):
            with self.subTest(url=url):
                page = creator_page(url=url)
                self.assertFalse(read_current_account_identity(page)["sec_uid"])
                page.evaluate.assert_not_called()

    def test_only_configured_local_fixture_origin_is_permitted(self):
        page = creator_page(url="http://127.0.0.1:4182/creator-micro/home")
        found = read_current_account_identity(page, base_url="http://127.0.0.1:4182/scenario")
        self.assertEqual(found["sec_uid"], {USER["sec_uid"]})
        self.assertEqual(page.evaluate.call_args.args[1], {"origin": "http://127.0.0.1:4182"})
        with self.assertRaises(ValueError):
            read_current_account_identity(page, base_url="https://other.invalid")

    def test_ambiguous_tab_cannot_be_hidden_by_an_authenticated_tab(self):
        pages = [creator_page(), creator_page([USER, {**USER, "sec_uid": "other_fixture_uid"}])]
        with patch(f"{driver_fixture.SYNC_API}.sync_playwright") as playwright:
            browser = playwright.return_value.__enter__.return_value.chromium.connect_over_cdp.return_value
            browser.contexts = [Mock(pages=pages)]
            result = OwnedBrowserIdentityProbe().inspect("http://127.0.0.1:9222")
        self.assertEqual(result["status"], "waiting_login")
        self.assertTrue(result["identity_ambiguous"])

    def test_matching_tabs_remain_compatible(self):
        with patch(f"{driver_fixture.SYNC_API}.sync_playwright") as playwright:
            browser = playwright.return_value.__enter__.return_value.chromium.connect_over_cdp.return_value
            browser.contexts = [Mock(pages=[creator_page(), creator_page()])]
            result = OwnedBrowserIdentityProbe().inspect("http://127.0.0.1:9222")
        self.assertEqual(result["status"], "authenticated")

    def publisher(self):
        return DouyinPublisher(Path(__file__).resolve().parents[1] / "output" / "unused-profiles", timeout_ms=1)

    def test_existing_handle_only_account_matches_casefolded_current_handle(self):
        self.publisher()._check_identity(creator_page(), {"handle": " fixture_HANDLE "})

    def test_handle_only_account_needs_a_matching_api_handle(self):
        with self.assertRaises(PublicationPaused) as caught:
            self.publisher()._check_identity(creator_page(), {"handle": "different_fixture"})
        self.assertEqual(caught.exception.code, "identity_mismatch")

    def test_publisher_rejects_ambiguous_sec_uid_even_when_handle_matches(self):
        page = creator_page([USER, {**USER, "sec_uid": "other_fixture_uid"}])
        with patch("workbench.douyin.time.monotonic", side_effect=[0, 1]):
            with self.assertRaises(PublicationPaused) as caught:
                self.publisher()._check_identity(page, {"handle": USER["unique_id"]})
        self.assertEqual(caught.exception.code, "identity_unverifiable")


@unittest.skipUnless(shutil.which("node"), "Node is unavailable for browserless JavaScript schema checks")
class CurrentUserScriptTests(unittest.TestCase):
    def evaluate_script(self, payload, **changes):
        scenario = {"payload": payload, "ok": True, "redirected": False,
                    "origin": "https://creator.douyin.com", "responseOrigin": "https://creator.douyin.com", **changes}
        program = """const read = (0, eval)(%s);
const scenario = %s;
globalThis.location = {origin: scenario.origin};
let request = null;
globalThis.fetch = async (url, options) => {
    request = {url, method: options.method, credentials: options.credentials,
               redirect: options.redirect, cache: options.cache};
    if (scenario.fetchError) throw new Error('fixture failure');
    return {ok: scenario.ok, redirected: scenario.redirected, url: scenario.responseOrigin + '/web/api/media/user/info/?aid=1128',
            json: async () => {if (scenario.jsonError) throw new Error('fixture invalid JSON');
                if (scenario.navigateDuringJson) location.origin = 'https://other.invalid'; return scenario.payload;}};
};
const result = await read({origin: 'https://creator.douyin.com'});
process.stdout.write(JSON.stringify({result, request}));
""" % (json.dumps("(" + CURRENT_USER_SCRIPT + ")"), json.dumps(scenario))
        completed = subprocess.run("node --input-type=module", input=program, capture_output=True,
                                   text=True, encoding="utf-8", shell=True, timeout=10, check=True)
        return json.loads(completed.stdout)

    def test_real_response_shape_and_public_field_whitelist(self):
        response = self.evaluate_script({"status_code": 0, "user_info": None,
                                         "user": {**USER, "uid": "ignored_numeric_uid", "private_field": "fixture_ignored"}})
        self.assertEqual(response["result"], {"ok": True, "users": [USER]})
        self.assertEqual(response["request"], {"url": "https://creator.douyin.com/web/api/media/user/info/?aid=1128",
                                               "method": "GET", "credentials": "same-origin", "redirect": "error", "cache": "no-store"})

    def test_avatar_thumb_is_preferred_and_query_never_leaves_the_page(self):
        response = self.evaluate_script({"status_code": 0, "user": {**USER,
            "avatar_thumb": {"uri": "ignored", "url_list": ["https://p11.douyinpic.com/thumb.jpeg?signature=fixture-only#fragment"]},
            "avatar_medium": {"url_list": ["https://p26.douyinpic.com/medium.jpeg"]}}})
        self.assertEqual(response["result"]["users"][0]["avatar_url"], "https://p11.douyinpic.com/thumb.jpeg")
        self.assertNotIn("fixture-only", json.dumps(response))
        self.assertNotIn("avatar_thumb", response["result"]["users"][0])

    def test_unusable_thumb_falls_back_to_official_medium(self):
        response = self.evaluate_script({"status_code": 0, "user": {**USER,
            "avatar_thumb": {"url_list": ["http://p3.douyinpic.com/a", "https://other.invalid/a"]},
            "avatar_medium": {"url_list": ["https://p26.douyinpic.com/medium.jpeg?tracking=fixture"]}}})
        self.assertEqual(response["result"]["users"][0]["avatar_url"], "https://p26.douyinpic.com/medium.jpeg")

    def test_nonzero_missing_or_malformed_status_is_rejected(self):
        for status in (1, "0", False, None):
            with self.subTest(status=status):
                payload = {"user": USER}
                if status is not None:
                    payload["status_code"] = status
                self.assertEqual(self.evaluate_script(payload)["result"], {"ok": False})

    def test_malformed_user_or_public_fields_are_rejected(self):
        for user in (None, {}, [], "invalid", {**USER, "nickname": []}, {**USER, "sec_uid": 42}):
            with self.subTest(user=user):
                self.assertEqual(self.evaluate_script({"status_code": 0, "user": user})["result"], {"ok": False})

    def test_http_redirect_navigation_json_and_fetch_failures_are_rejected(self):
        for changes in ({"ok": False}, {"redirected": True}, {"responseOrigin": "https://other.invalid"},
                        {"jsonError": True}, {"fetchError": True}, {"navigateDuringJson": True}):
            with self.subTest(changes=changes):
                self.assertEqual(self.evaluate_script({"status_code": 0, "user": USER}, **changes)["result"], {"ok": False})

    def test_wrong_execution_origin_cannot_make_a_request(self):
        response = self.evaluate_script({"status_code": 0, "user": USER}, origin="https://other.invalid")
        self.assertEqual(response, {"result": {"ok": False}, "request": None})

    def test_shared_reader_runs_actual_script_against_local_http_endpoint(self):
        requests = []

        class Handler(BaseHTTPRequestHandler):
            def do_GET(self):
                requests.append((self.command, self.path))
                body = json.dumps({"status_code": 0, "user_info": None,
                                   "user": {**USER, "uid": "ignored_uid", "private_field": "ignored_fixture"}}).encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def log_message(self, *_):
                pass

        with ThreadingHTTPServer(("127.0.0.1", 0), Handler) as server:
            thread = threading.Thread(target=server.serve_forever, daemon=True)
            thread.start()
            origin = f"http://127.0.0.1:{server.server_port}"
            page = creator_page(url=origin + "/creator-micro/home")

            def evaluate(script, arguments):
                program = "const read = (0, eval)(%s); globalThis.location = {origin: %s}; process.stdout.write(JSON.stringify(await read(%s)));" % (
                    json.dumps("(" + script + ")"), json.dumps(origin), json.dumps(arguments))
                completed = subprocess.run("node --input-type=module", input=program, capture_output=True,
                                           text=True, encoding="utf-8", shell=True, timeout=10, check=True)
                return json.loads(completed.stdout)

            page.evaluate.side_effect = evaluate
            try:
                found = read_current_account_identity(page, base_url=origin)
            finally:
                server.shutdown()
                thread.join(3)
        self.assertEqual(found["sec_uid"], {USER["sec_uid"]})
        self.assertEqual(found["handle"], {USER["unique_id"]})
        self.assertEqual(requests, [("GET", "/web/api/media/user/info/?aid=1128")])


if __name__ == "__main__":
    unittest.main()
