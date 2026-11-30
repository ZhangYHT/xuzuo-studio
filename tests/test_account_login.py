"""Login owns a pending profile until two matching public identities save it."""

from copy import deepcopy
import base64
from datetime import datetime
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import os
from pathlib import Path
import subprocess
import tempfile
import threading
import time
import unittest
from unittest.mock import Mock, patch
from urllib.parse import parse_qs, urlsplit

from workbench.account_login import AccountLoginManager, OwnedBrowserIdentityProbe
from workbench.browser import BrowserManager
from workbench.errors import DomainError
from workbench.media import Media
from workbench.publication import LOCAL_TIMEZONE
from workbench.store import Store


IDENTITY = {"handle": "login_fixture_4829", "sec_uid": "fixture_public_uid", "nickname": "虚构登录账号"}


def fixture_current_user(referer):
    """Serve fake current-user data independently of page author DOM."""
    parsed = urlsplit(referer)
    page = parsed.path.rsplit("/", 1)[-1]
    variant = parse_qs(parsed.query).get("variant", [""])[0]
    user = {"sec_uid": "fixture_cdp_uid", "unique_id": "cdp_fixture_4829", "short_id": "4829", "nickname": "本机虚构账号"}
    if page == "home":
        user = {"sec_uid": "home_fixture_public_uid", "unique_id": "home_fixture_5829", "short_id": "5829", "nickname": "主页虚构账号"}
        if variant == "query-uid":
            user["sec_uid"] = "query_fixture_public_uid"
    if page == "other":
        user.update(sec_uid="other_fixture_uid", unique_id="other_fixture_5829")
    if page == "login":
        return {"status_code": 8, "status_msg": "用户未登录", "user": None}
    if page == "unrelated" or variant == "api-unavailable":
        return {"status_code": 8, "user": None}
    if page == "conflicting" or variant == "api-conflicting":
        return {"status_code": 0, "user": user, "user_info": {**user, "sec_uid": "conflicting_fixture_uid"}}
    return {"status_code": 0, "user_info": None, "user": user}


class ForbiddenCredentials:
    def get(self, target):
        raise AssertionError("login tests cannot read credentials")

    def put(self, target, value):
        raise AssertionError("login tests cannot write credentials")


class FakeBrowsers:
    def __init__(self):
        self.live, self.opened, self.closed, self.discarded = set(), [], [], []
        self.fail_open = self.fail_close = False

    def open(self, identifier, channel):
        if self.fail_open:
            raise OSError("fixture browser unavailable")
        self.opened.append((identifier, channel))
        self.live.add(identifier)

    def endpoint(self, identifier):
        return "http://127.0.0.1:9222" if identifier in self.live else None

    def is_running(self, identifier):
        return identifier in self.live

    def has_exited(self, identifier):
        return any(known == identifier for known, _ in self.opened) and identifier not in self.live

    def close(self, identifier):
        if self.fail_close:
            raise OSError("fixture profile busy")
        self.closed.append(identifier)
        self.live.discard(identifier)
        return True

    def discard_profile(self, identifier):
        if self.is_running(identifier):
            raise OSError("fixture profile still open")
        self.discarded.append(identifier)


class PublicProbe:
    def __init__(self):
        self.result = {"status": "waiting_login", "message": "请扫码"}

    def inspect(self, endpoint):
        return deepcopy(self.result)


class AccountLoginTests(unittest.TestCase):
    def setUp(self):
        root = Path(__file__).resolve().parents[1]/"output/tests"
        root.mkdir(parents=True, exist_ok=True)
        self.temporary = tempfile.TemporaryDirectory(prefix="account-login-", dir=root)
        self.directory = Path(self.temporary.name)
        self.store = Store(self.directory, credentials=ForbiddenCredentials())
        self.browsers, self.probe = FakeBrowsers(), PublicProbe()
        self.manager = AccountLoginManager(self.store, self.browsers, probe_factory=lambda: self.probe)

    def tearDown(self):
        self.manager.stop()
        self.temporary.cleanup()

    def create(self):
        return self.manager.create({"idempotency_key": "fixture-login-create"})

    def authenticate(self, identity=IDENTITY):
        self.probe.result = {"status": "authenticated", "identity": deepcopy(identity)}

    def test_creation_opens_pending_profile_without_account_and_replays_one_session(self):
        session = self.create()
        self.assertEqual(session["status"], "waiting_login")
        self.assertEqual(self.store.state()["accounts"], [])
        self.assertEqual(self.browsers.opened, [(session["id"], "chrome")])
        self.assertEqual(self.create()["id"], session["id"])
        self.assertEqual(len(self.browsers.opened), 1)

    def test_missing_chrome_is_retryable_on_the_same_unsaved_login(self):
        browser = BrowserManager(self.directory)
        self.manager.browsers = browser
        fixture_executable = str(self.directory / "fixture-chrome.exe")
        with patch.object(browser, "_installed_executable", side_effect=[None, fixture_executable]), \
                patch.object(browser, "execution_endpoint", return_value=None), \
                patch.object(browser, "_profile_has_owner", return_value=False), \
                patch.object(browser, "_launch") as launch:
            session = self.create()
            self.assertEqual((session["status"], session["code"]), ("error", "chrome_missing"))
            self.assertTrue(session["can_retry"])
            self.assertIn("Google Chrome", session["message"])
            self.assertNotIn("Edge", session["message"])
            self.assertNotIn(fixture_executable, json.dumps(session, ensure_ascii=False))
            self.assertFalse((self.directory / "profiles" / session["id"]).exists())
            launch.assert_not_called()
            recovered = self.manager.retry(session["id"])
            self.assertEqual((recovered["id"], recovered["status"], recovered["code"]),
                             (session["id"], "waiting_login", None))
            launch.assert_called_once()
            self.assertEqual(launch.call_args.args[::2][:2], (session["id"], fixture_executable))
            self.assertEqual(self.store.state()["accounts"], [])

    def test_two_matching_observations_save_public_identity_under_original_profile_id(self):
        session = self.create()
        self.authenticate()
        self.manager.tick()
        self.assertEqual(self.manager.get(session["id"])["status"], "verifying")
        self.assertEqual(self.store.state()["accounts"], [])
        self.manager.tick()
        saved = self.manager.get(session["id"])
        self.assertEqual(saved["status"], "saved")
        account = self.store.state()["accounts"][0]
        self.assertEqual(account["id"], session["id"])
        self.assertEqual(account["name"], IDENTITY["nickname"])
        self.assertEqual(account["identity"]["sec_uid"], IDENTITY["sec_uid"])
        self.assertIsNone(account["identity"]["central_account_id"])
        self.manager.tick()
        self.assertEqual(len(self.store.state()["accounts"]), 1)

    def test_changed_identity_or_login_challenge_requires_two_new_observations(self):
        session = self.create()
        self.authenticate()
        self.manager.tick()
        self.probe.result = {"status": "waiting_login", "message": "请完成验证"}
        self.manager.tick()
        self.authenticate({**IDENTITY, "handle": "other_fixture", "sec_uid": "other_public_uid"})
        self.manager.tick()
        self.assertEqual(self.store.state()["accounts"], [])
        self.manager.tick()
        self.assertEqual(self.manager.get(session["id"])["identity"]["handle"], "other_fixture")

    def test_duplicate_login_points_to_existing_account_and_retry_uses_clean_pending_profile(self):
        existing = self.store.add_account({"name": "已有虚构账号", "handle": IDENTITY["handle"]})
        session = self.create()
        self.authenticate()
        self.manager.tick()
        self.manager.tick()
        duplicate = self.manager.get(session["id"])
        self.assertEqual(duplicate["status"], "duplicate")
        self.assertEqual(duplicate["details"]["existing_account_id"], existing)
        self.assertEqual(len(self.store.state()["accounts"]), 1)
        retried = self.manager.retry(session["id"])
        self.assertEqual(retried["id"], session["id"])
        self.assertEqual(self.browsers.discarded, [session["id"]])
        self.assertEqual(retried["status"], "waiting_login")

    def test_browser_closed_and_restart_can_resume_same_pending_profile(self):
        session = self.create()
        self.browsers.live.clear()
        self.manager.tick()
        self.assertEqual(self.manager.get(session["id"])["status"], "browser_closed")
        self.manager.retry(session["id"])
        self.manager.stop()
        self.manager = AccountLoginManager(self.store, self.browsers, probe_factory=lambda: self.probe)
        self.assertEqual(self.manager.get(session["id"])["status"], "interrupted")
        self.assertEqual(self.manager.retry(session["id"])["id"], session["id"])
        self.assertEqual(self.store.state()["accounts"], [])

    def test_two_endpoint_failures_clear_prior_identity_and_recover_without_reopening(self):
        session = self.create()
        self.authenticate()
        self.manager.tick()
        self.assertEqual(self.manager.get(session["id"])["status"], "verifying")
        with patch.object(self.browsers, "endpoint", side_effect=[None, None, "http://127.0.0.1:9222", "http://127.0.0.1:9222"]):
            for _ in range(2):
                self.manager.tick()
                pending = self.manager.get(session["id"])
                self.assertEqual(pending["status"], "waiting_login")
                self.assertEqual(pending["message"], "暂时无法连接登录窗口，正在重试")
                self.assertIsNone(pending["identity"])
                self.assertEqual(self.store.state()["accounts"], [])
            self.manager.tick()
            self.assertEqual(self.manager.get(session["id"])["status"], "verifying")
            self.assertEqual(self.store.state()["accounts"], [])
            self.manager.tick()
        self.assertEqual(self.manager.get(session["id"])["status"], "saved")
        self.assertEqual(len(self.browsers.opened), 1)

    def test_adopted_browser_without_process_handle_retries_and_saves(self):
        session = self.create()
        self.authenticate()
        adopted = BrowserManager(self.directory)
        self.manager.browsers = adopted
        with patch.object(adopted, "endpoint", side_effect=[None, "http://127.0.0.1:9222", "http://127.0.0.1:9222"]):
            self.manager.tick()
            self.assertEqual(self.manager.get(session["id"])["status"], "waiting_login")
            self.manager.tick()
            self.assertEqual(self.manager.get(session["id"])["status"], "verifying")
            self.assertEqual(self.store.state()["accounts"], [])
            self.manager.tick()
        self.assertEqual(self.manager.get(session["id"])["status"], "saved")
        self.assertEqual(adopted.processes, {})

    def test_cancel_discards_only_pending_profile_and_cannot_resurrect_from_late_probe(self):
        session = self.create()
        self.authenticate()
        self.manager.tick()
        entered, release = threading.Event(), threading.Event()

        def blocked(endpoint):
            entered.set()
            self.assertTrue(release.wait(3))
            return {"status": "authenticated", "identity": IDENTITY}

        self.probe.inspect = blocked
        worker = threading.Thread(target=self.manager.tick)
        worker.start()
        self.assertTrue(entered.wait(2))
        cancelled = self.manager.cancel(session["id"])
        release.set()
        worker.join(4)
        self.assertFalse(worker.is_alive())
        self.assertEqual(cancelled["status"], "cancelled")
        self.assertEqual(self.store.state()["accounts"], [])
        self.assertEqual(self.browsers.discarded, [session["id"]])
        self.assertEqual(self.manager.get(session["id"])["status"], "cancelled")

    def test_cancel_cleanup_failure_remains_explicitly_retryable(self):
        session = self.create()
        self.browsers.fail_close = True
        cancelled = self.manager.cancel(session["id"])
        self.assertTrue(cancelled["cleanup_pending"])
        self.assertTrue(cancelled["can_cancel"])
        self.browsers.fail_close = False
        cancelled = self.manager.cancel(session["id"])
        self.assertFalse(cancelled["cleanup_pending"])
        self.assertFalse(cancelled["can_cancel"])

    def test_cancel_after_verified_save_returns_saved_identity_without_deleting_profile(self):
        session = self.create()
        self.authenticate()
        self.manager.tick()
        self.manager.tick()
        with self.assertRaises(DomainError) as caught:
            self.manager.cancel(session["id"])
        self.assertEqual(caught.exception.code, "account_login_closed")
        self.assertEqual(caught.exception.details["account_id"], session["id"])
        self.assertEqual(self.browsers.discarded, [])
        self.assertEqual(len(self.store.state()["accounts"]), 1)

    def test_stopping_during_probe_prevents_late_save(self):
        session = self.create()
        self.authenticate()
        self.manager.tick()
        entered, release = threading.Event(), threading.Event()

        def blocked(endpoint):
            entered.set()
            self.assertTrue(release.wait(3))
            return {"status": "authenticated", "identity": IDENTITY}

        self.probe.inspect = blocked
        worker = threading.Thread(target=self.manager.tick)
        worker.start()
        self.assertTrue(entered.wait(2))
        self.manager.stop()
        release.set()
        worker.join(4)
        self.assertEqual(self.store.state()["accounts"], [])
        self.assertEqual(self.manager.get(session["id"])["status"], "verifying")

    def test_stopped_service_refuses_creating_or_reopening_browser_logins(self):
        session = self.create()
        self.manager.stop()
        for operation in (lambda: self.manager.create({"idempotency_key": "another-fixture-create"}),
                          lambda: self.manager.retry(session["id"])):
            with self.assertRaises(DomainError) as caught:
                operation()
            self.assertEqual(caught.exception.code, "service_stopping")
        self.assertEqual(len(self.manager.state()), 1)
        self.assertEqual(len(self.browsers.opened), 1)

    def test_observed_uid_only_matches_collecting_account_when_already_authorized(self):
        with self.store.write() as db:
            config = self.store.integration.config(db)
            config["accounts"] = [{"id": "authorized-fixture", "sec_uid": IDENTITY["sec_uid"], "handle": IDENTITY["handle"]}]
            db.execute("UPDATE collection_config SET content=? WHERE id=1", (json.dumps(config),))
        self.create()
        self.authenticate()
        self.manager.tick()
        self.manager.tick()
        self.assertEqual(self.store.state()["accounts"][0]["identity"]["central_account_id"], "authorized-fixture")

    def test_late_probe_from_before_retry_cannot_save_or_override_new_login(self):
        session = self.create()
        self.authenticate()
        self.manager.tick()
        entered, release = threading.Event(), threading.Event()

        def blocked(endpoint):
            entered.set()
            self.assertTrue(release.wait(3))
            return {"status": "authenticated", "identity": IDENTITY}

        self.probe.inspect = blocked
        worker = threading.Thread(target=self.manager.tick)
        worker.start()
        self.assertTrue(entered.wait(2))
        self.manager.retry(session["id"])
        release.set()
        worker.join(4)
        self.assertEqual(self.manager.get(session["id"])["status"], "waiting_login")
        self.assertEqual(self.store.state()["accounts"], [])
        self.probe.inspect = lambda endpoint: {"status": "authenticated", "identity": IDENTITY}
        self.manager.tick()
        self.assertEqual(self.store.state()["accounts"], [])
        self.manager.tick()
        self.assertEqual(self.manager.get(session["id"])["status"], "saved")

    def logged_in_account(self):
        session = self.create()
        self.authenticate()
        self.manager.tick()
        self.manager.tick()
        return session["id"]

    def authorize(self, uid=IDENTITY["sec_uid"], handle=IDENTITY["handle"]):
        with self.store.write() as db:
            config = self.store.integration.config(db)
            config["accounts"] = [{"id": "authorized-fixture", "sec_uid": uid, "handle": handle}]
            db.execute("UPDATE collection_config SET content=? WHERE id=1", (json.dumps(config),))

    def select_collection(self, account_id, uid):
        account = next(item for item in self.store.state()["accounts"] if item["id"] == account_id)
        return self.store.integration.bind_account(account_id, {
            "expected_revision": account["revision"], "collection_sec_uid": uid})

    def test_collection_selection_and_unbinding_keep_observed_uid_handle_and_source(self):
        identifier = self.logged_in_account()
        self.authorize(handle="possibly_renamed_fixture_handle")
        self.select_collection(identifier, IDENTITY["sec_uid"])
        bound = self.store.state()["accounts"][0]["identity"]
        self.assertEqual(bound["central_account_id"], "authorized-fixture")
        self.assertEqual(bound["handle"], IDENTITY["handle"])
        self.select_collection(identifier, "")
        unbound = self.store.state()["accounts"][0]["identity"]
        self.assertIsNone(unbound["central_account_id"])
        self.assertEqual(unbound["sec_uid"], IDENTITY["sec_uid"])
        self.assertEqual(unbound["source"], "browser_login")
        self.assertEqual(unbound["nickname"], IDENTITY["nickname"])

    def test_verified_login_refuses_another_authorized_uid_through_both_payloads(self):
        identifier = self.logged_in_account()
        self.authorize(uid="different_fixture_public_uid")
        for field in ("collection_sec_uid", "sec_uid"):
            with self.subTest(field=field), self.assertRaises(DomainError) as caught:
                self.store.integration.bind_account(identifier, {
                    "expected_revision": self.store.state()["accounts"][0]["revision"], field: "different_fixture_public_uid"})
            self.assertEqual(caught.exception.code, "identity_mismatch")
        self.assertEqual(self.store.state()["accounts"][0]["identity"]["sec_uid"], IDENTITY["sec_uid"])

    def submitted_fixture(self, identifier):
        png = base64.b64decode("iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mNk+A8AAQUBAScY42YAAAAASUVORK5CYII=")
        asset = Media(self.directory, Path(__file__).resolve().parents[1]/"web").save("fixture.png", png)
        self.store.register_assets([asset])
        work = self.store.create_work({"title": "虚构登录联动作业", "kind": "image", "account_id": identifier,
                                       "asset_ids": [asset["id"]]})
        plan = self.store.create_plan({"work_id": work["id"], "expected_revision": work["revision"],
                                       "idempotency_key": "fixture-collection-plan"})
        self.store.save_receipt({"task_id": plan["id"], "submitted_at": datetime.now(LOCAL_TIMEZONE).isoformat(timespec="seconds"),
                                 "status": "submitted"})
        return plan

    def configure_fake_delivery(self):
        with self.store.write() as db:
            config = self.store.integration.config(db)
            config.update(enabled=True, endpoint="https://sync.fixture.invalid", credential_saved=True)
            db.execute("UPDATE collection_config SET content=? WHERE id=1", (json.dumps(config),))
        self.store.integration.connection = lambda: (config, "fixture-memory-only")
        self.deliveries = []

        def transport(endpoint, token, path, payload):
            self.deliveries.append(deepcopy(payload))
            return {"event_id": payload["event_id"], "status": "accepted"}

        self.store.integration.transport = transport

    def test_public_uid_requires_collection_binding_and_later_matching_selection_can_send(self):
        identifier = self.logged_in_account()
        self.configure_fake_delivery()
        self.submitted_fixture(identifier)
        self.store.integration.tick()
        self.assertEqual(self.deliveries, [])
        event = self.store.state()["integration"]["events"][0]
        self.assertEqual(event["state"], "needs_attention")
        self.authorize()
        self.select_collection(identifier, IDENTITY["sec_uid"])
        self.store.integration.retry(event["id"])
        self.store.integration.tick()
        self.assertEqual(self.deliveries[0]["account_sec_uid"], IDENTITY["sec_uid"])

    def test_later_binding_cannot_redirect_frozen_publisher_uid(self):
        identifier = self.logged_in_account()
        self.configure_fake_delivery()
        self.submitted_fixture(identifier)
        with self.store.write() as db:
            changed = {"handle": IDENTITY["handle"], "sec_uid": "different_fixture_uid", "central_account_id": "another-fixture"}
            db.execute("UPDATE account_links SET content=? WHERE account_id=?", (json.dumps(changed), identifier))
        self.store.integration.tick()
        self.assertEqual(self.deliveries, [])
        event = self.store.state()["integration"]["events"][0]
        self.assertEqual(event["state"], "needs_attention")
        self.assertIn("不一致", event["error"])


class BrowserExitEvidenceTests(unittest.TestCase):
    def test_exit_requires_known_process_and_does_not_probe_endpoint(self):
        browsers = BrowserManager(Path(__file__).resolve().parents[1] / "output/tests")
        identifier = "a" * 32
        with patch.object(browsers, "endpoint", side_effect=AssertionError("exit evidence cannot depend on CDP reachability")):
            self.assertFalse(browsers.has_exited(identifier))
            process = Mock()
            browsers.processes[identifier] = process
            process.poll.return_value = None
            self.assertFalse(browsers.has_exited(identifier))
            process.poll.return_value = 0
            self.assertTrue(browsers.has_exited(identifier))


class BrowserIdentityFixtureTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        executable = BrowserManager(Path(__file__).resolve().parents[1]/"output/tests").executable()
        if not executable:
            raise unittest.SkipTest("本机没有用于隔离测试的Chrome或Edge")
        root = Path(__file__).resolve().parents[1]/"output/tests"
        root.mkdir(parents=True, exist_ok=True)
        cls.temporary = tempfile.TemporaryDirectory(prefix="login-cdp-", dir=root)
        cls.root = Path(cls.temporary.name)

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *_):
                pass

            def do_GET(self):
                if urlsplit(self.path).path == "/web/api/media/user/info/":
                    raw = json.dumps(fixture_current_user(self.headers.get("Referer", "")), ensure_ascii=False).encode("utf-8")
                    self.send_response(200)
                    self.send_header("Content-Type", "application/json;charset=utf-8")
                    self.send_header("Content-Length", str(len(raw)))
                    self.end_headers()
                    self.wfile.write(raw)
                    return
                variant = urlsplit(self.path).path.rsplit("/", 1)[-1]
                if variant == "home":
                    raw = (Path(__file__).with_name("fixtures") / "douyin_identity.html").read_bytes()
                    self.send_response(200)
                    self.send_header("Content-Type", "text/html;charset=utf-8")
                    self.send_header("Content-Length", str(len(raw)))
                    self.end_headers()
                    self.wfile.write(raw)
                    return
                account = "<div class='user-info'><span data-testid='account-nickname'>本机虚构账号</span><p>抖音号：cdp_fixture_4829</p><a href='https://www.douyin.com/user/fixture_cdp_uid'>个人主页</a></div>"
                body = "<nav>作品管理</nav><header>" + account + "</header>"
                if variant == "hover":
                    body = ("<nav>作品管理</nav><header><button class='avatar' onmouseenter=\"document.querySelector('.user-info').style.display='block';document.body.dataset.hovered='yes'\">本机头像</button>"
                            + account.replace("class='user-info'", "class='user-info' style='display:none'") + "</header>")
                elif variant == "challenge":
                    body += "<div>请完成安全验证</div>"
                elif variant == "login":
                    body += "<div>扫码登录</div>"
                elif variant == "unrelated":
                    body = "<nav>作品管理</nav><article><div class='user-info'>抖音号：unrelated_post_author</div></article>"
                elif variant == "conflicting":
                    body += "<header><p>抖音号：another_fixture_account</p></header>"
                elif variant == "other":
                    body = body.replace("cdp_fixture_4829", "other_fixture_5829").replace("fixture_cdp_uid", "other_fixture_uid")
                raw = ("<!doctype html><meta charset='utf-8'><title>Local login fixture</title><body>" + body + "</body>").encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "text/html;charset=utf-8")
                self.send_header("Content-Length", str(len(raw)))
                self.end_headers()
                self.wfile.write(raw)

        cls.http = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        cls.http_thread = threading.Thread(target=cls.http.serve_forever, daemon=True)
        cls.http_thread.start()
        cls.base_url = f"http://127.0.0.1:{cls.http.server_port}"
        cls.profile_id = "a" * 32
        cls.manager = BrowserManager(cls.root)
        cls.profile = cls.root/"profiles"/cls.profile_id
        cls.profile.mkdir(parents=True)
        # WINDOWS ACCOUNT-LOCKOUT GUARD (Chromium 541310282): fresh Chrome/Edge profiles may lock the local Windows account. KEEP the disable-features flag.
        cls.process = subprocess.Popen([
            executable, "--disable-features=AutofillAiWalletPrivatePasses", "--headless=new", "--remote-debugging-address=127.0.0.1", "--remote-debugging-port=0",
            f"--user-data-dir={cls.profile}", "--no-first-run", "--no-default-browser-check", "about:blank"],
            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
            creationflags=subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0)
        cls.manager.processes[cls.profile_id] = cls.process
        deadline = time.monotonic() + 12
        cls.endpoint = None
        while time.monotonic() < deadline:
            cls.endpoint = cls.manager.endpoint(cls.profile_id)
            if cls.endpoint:
                break
            time.sleep(0.05)
        if not cls.endpoint:
            cls.tearDownClass()
            raise AssertionError("隔离浏览器没有建立本机CDP连接")

    @classmethod
    def tearDownClass(cls):
        try:
            cls.manager.close(cls.profile_id)
            cls.manager.discard_profile(cls.profile_id)
        finally:
            cls.http.shutdown()
            cls.http.server_close()
            cls.http_thread.join(3)
            cls.temporary.cleanup()

    def navigate(self, variant="direct", extra=""):
        from playwright.sync_api import sync_playwright
        with sync_playwright() as playwright:
            browser = playwright.chromium.connect_over_cdp(self.endpoint)
            context = browser.contexts[0]
            page = context.pages[0]
            for other in context.pages[1:]:
                other.close()
            page.goto(self.base_url + "/creator-micro/" + variant)
            if extra:
                context.new_page().goto(self.base_url + "/creator-micro/" + extra)

    def probe(self):
        return OwnedBrowserIdentityProbe(self.base_url).inspect(self.endpoint)

    def test_observes_public_identity_and_keeps_owned_browser_open(self):
        self.navigate()
        result = self.probe()
        self.assertEqual(result["status"], "authenticated")
        self.assertEqual(result["identity"], {"handle": "cdp_fixture_4829", "sec_uid": "fixture_cdp_uid", "nickname": "本机虚构账号"})
        self.assertEqual(self.manager.endpoint(self.profile_id), self.endpoint)

    def test_current_user_api_authenticates_without_hovering_avatar(self):
        self.navigate("hover")
        self.assertEqual(self.probe()["status"], "authenticated")
        from playwright.sync_api import sync_playwright
        with sync_playwright() as playwright:
            browser = playwright.chromium.connect_over_cdp(self.endpoint)
            self.assertIsNone(browser.contexts[0].pages[0].locator("body").get_attribute("data-hovered"))

    def test_explicit_logout_unrelated_content_and_conflicting_scope_never_authenticate(self):
        for variant in ("login", "unrelated", "conflicting"):
            with self.subTest(variant=variant):
                self.navigate(variant)
                self.assertNotEqual(self.probe()["status"], "authenticated")

    def test_current_user_api_identifies_home_account_with_recommended_authors_present(self):
        self.navigate("home")
        result = self.probe()
        self.assertEqual(result["status"], "authenticated")
        self.assertEqual(result["identity"], {"handle": "home_fixture_5829", "sec_uid": "home_fixture_public_uid", "nickname": "主页虚构账号"})

    def test_dom_authors_labels_portals_and_nicknames_cannot_override_current_user_api(self):
        for variant in ("conflicting", "missing-card-label", "split-text", "combined-text", "portal-menu", "portal-tooltip",
                        "article-header-only", "wrapped-missing-card-label", "unrelated-visible-portal", "nickname-handle-label-only"):
            with self.subTest(variant=variant):
                self.navigate("home?variant=" + variant)
                self.assertEqual(self.probe()["identity"], {"handle": "home_fixture_5829", "sec_uid": "home_fixture_public_uid",
                                                          "nickname": "主页虚构账号"})

    def test_current_user_api_uses_its_own_public_uid(self):
        self.navigate("home?variant=query-uid")
        self.assertEqual(self.probe()["identity"]["sec_uid"], "query_fixture_public_uid")

    def test_visible_home_identity_cannot_replace_failed_current_user_api(self):
        self.navigate("home?variant=api-unavailable")
        self.assertNotEqual(self.probe()["status"], "authenticated")

    def test_multiple_different_creator_tabs_require_identity_resolution(self):
        self.navigate(extra="other")
        self.assertEqual(self.probe()["status"], "waiting_login")

    def test_ambiguous_creator_tab_cannot_be_hidden_by_an_authenticated_tab(self):
        self.navigate("home", extra="home?variant=api-conflicting")
        result = self.probe()
        self.assertEqual(result["status"], "waiting_login")
        self.assertTrue(result["identity_ambiguous"])

    def test_probe_refuses_remote_or_credentialed_debugger_addresses(self):
        for endpoint in ("http://remote.fixture.invalid:9222", "http://user:pass@127.0.0.1:9222", "http://127.0.0.1:9222?key=fixture"):
            with self.subTest(endpoint=endpoint), self.assertRaises(ValueError):
                OwnedBrowserIdentityProbe(self.base_url).inspect(endpoint)

    def test_owned_profile_lookup_rejects_paths_outside_uuid_namespace(self):
        for identifier in ("../outside", "", "a" * 31, "A" * 32, "a" * 32 + "/child"):
            with self.subTest(identifier=identifier), self.assertRaises(ValueError):
                self.manager.discard_profile(identifier)
