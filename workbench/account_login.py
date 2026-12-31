"""Own login preparation, observed browser identity and atomic account registration."""

import json
import sqlite3
import threading
import time
from urllib.parse import urlsplit
from uuid import uuid4

from workbench.browser import CHROME_MISSING_MESSAGE, ChromeMissing
from workbench.errors import DomainError
from workbench.douyin_identity import read_current_account_identity
from workbench.store import account_login_binding, encode, now, public_login_activity, saved_login_activity


CREATOR_ORIGIN = "https://creator.douyin.com"
PENDING_STATES = {"opening", "waiting_login", "verifying"}
RETRY_STATES = {"error", "interrupted", "browser_closed", "duplicate", "cancelled", "waiting_login", "verifying"}
ACTIVITY_REFRESH_SECONDS = 30
ACTIVITY_MAX_AGE_SECONDS = 45


def _login_status(known, result):
    if result.get("login_required") is True:
        return "signed_out"
    if result.get("status") != "authenticated" or result.get("identity_ambiguous"):
        return "unknown"
    observed = account_login_binding(result.get("identity") or {})
    comparable = [(expected, read) for expected, read in zip(account_login_binding(known), observed) if expected and read]
    if not comparable:
        return "unknown"
    return "signed_in" if all(expected == read for expected, read in comparable) else "identity_mismatch"


class OwnedBrowserIdentityProbe:
    def __init__(self, base_url=CREATOR_ORIGIN):
        parsed = urlsplit(base_url)
        if base_url != CREATOR_ORIGIN and not (
                parsed.scheme == "http" and parsed.hostname in {"127.0.0.1", "localhost"} and
                not parsed.username and not parsed.password):
            raise ValueError("登录检测只允许抖音创作者中心或本机测试页面")
        self.origin = (parsed.scheme, parsed.hostname, parsed.port)
        self.base_url = base_url

    def inspect(self, endpoint):
        parsed = urlsplit(endpoint)
        if (parsed.scheme != "http" or parsed.hostname not in {"127.0.0.1", "localhost", "::1"} or
                not parsed.port or parsed.username or parsed.password or parsed.path not in {"", "/"} or
                parsed.query or parsed.fragment):
            raise ValueError("登录检测只允许本机专用浏览器")
        from workbench.browser_driver import sync_playwright
        with sync_playwright() as playwright:
            browser = playwright.chromium.connect_over_cdp(endpoint, timeout=3000)
            if len(browser.contexts) != 1:
                return {"status": "waiting_login", "message": "无法唯一识别此次登录窗口，请关闭后重试"}
            pages = []
            for page in browser.contexts[0].pages:
                parsed = urlsplit(page.url)
                if (parsed.scheme, parsed.hostname, parsed.port) == self.origin:
                    pages.append(page)
            if not pages:
                return {"status": "waiting_login", "message": "请在此次浏览器中打开抖音创作者中心并登录"}
            results = [self.read_page(page) for page in pages]
            if any(value.get("identity_ambiguous") for value in results):
                return {"status": "waiting_login", "identity_ambiguous": True,
                        "message": "检测到多个账号身份，请只保留本次登录的创作者页面"}
            observed = [value for value in results if value.get("status") == "authenticated"]
            identities = {(item["identity"]["handle"].casefold(), item["identity"]["sec_uid"]) for item in observed}
            if len(identities) == 1:
                return observed[0]
            if not observed and len(results) == 1:
                return results[0]
            if not observed and all(value.get("login_required") for value in results):
                return results[0]
            return {"status": "waiting_login", "message": "请完成扫码登录，软件会自动识别并保存当前账号" if not observed else "检测到多个账号身份，请只保留本次登录的创作者页面"}

    def read_page(self, page):
        parsed = urlsplit(page.url)
        if (parsed.scheme, parsed.hostname, parsed.port) != self.origin or not parsed.path.startswith("/creator-micro/"):
            return {"status": "waiting_login", "message": "请在抖音创作者中心完成登录"}
        found = read_current_account_identity(page, base_url=self.base_url)
        if found.get("login_required"):
            return {"status": "waiting_login", "login_required": True, "message": "当前账号未登录，请在专用浏览器中完成登录"}
        handles, uids, nicknames = found["handle"], found["sec_uid"], found["nickname"]
        if found["ambiguous"]:
            return {"status": "verifying", "identity_ambiguous": True,
                    "message": "当前页面出现多个账号身份，请核对后继续识别"}
        if not handles:
            return {"status": "verifying", "message": "正在核对当前账号的抖音号，请保持创作者页面打开"}
        identity = {"handle": next(iter(handles)), "sec_uid": next(iter(uids), ""),
                    "nickname": next(iter(nicknames)) if len(nicknames) == 1 else ""}
        if len(found["avatar_url"]) == 1:
            identity["avatar_url"] = next(iter(found["avatar_url"]))
        return {"status": "authenticated", "message": "已识别登录账号，正在确认",
                "identity": identity}


class AccountLoginManager:
    def __init__(self, store, browsers, *, probe_factory=None):
        self.store, self.browsers = store, browsers
        self.probe_factory = probe_factory or OwnedBrowserIdentityProbe
        self.lock = threading.RLock()
        self.activity_lock = threading.Lock()
        self.observed_activity = {}
        self.stopped = threading.Event()
        self.thread = None
        self._next_metadata_refresh = 0
        with self.store.write() as db:
            db.execute("UPDATE account_login_sessions SET state='interrupted',identity=NULL,generation=generation+1,result=?,updated_at=? WHERE state IN ('opening','waiting_login','verifying')",
                       (encode({"message": "上次添加尚未完成，可继续登录"}), now()))

    def start(self):
        if self.thread is not None:
            return
        self.thread = threading.Thread(target=self._run, name="account-login", daemon=True)
        self.thread.start()

    def stop(self):
        self.stopped.set()
        with self.lock:
            pass
        if self.thread is not None:
            self.thread.join(timeout=5)
            if self.thread.is_alive():
                return
        with self.activity_lock:
            observed = tuple(self.observed_activity.items())
        for account_id, entry in observed:
            if entry["verified"]:
                try:
                    self.store.record_account_login_observation(account_id, entry["verified"])
                except sqlite3.Error:
                    # The last durable verification is still available on next start.
                    pass

    def activity_for(self, account_id, identity, baseline, browser_open):
        """Combine saved verification history with the latest passive observation."""
        if baseline["login_status"] == "not_applicable":
            return baseline
        with self.activity_lock:
            observed = self.observed_activity.get(account_id)
        if not observed or observed["binding"] != account_login_binding(identity):
            return baseline
        verified = observed["verified"]
        if not verified or (baseline.get("login_verified_at") or "") > verified["verified_at"]:
            return baseline
        recent = time.monotonic() - observed["checked"] <= ACTIVITY_MAX_AGE_SECONDS
        return public_login_activity(verified, observed["status"] if browser_open and recent else "unknown")

    def _set_activity(self, account_id, known, status, persisted, *, verified_at=None):
        binding = account_login_binding(known)
        with self.activity_lock:
            old = self.observed_activity.get(account_id)
            previous = old["verified"] if old and old["binding"] == binding else {}
            if status != "unknown":
                verified = {"binding": binding, "status": status, "verified_at": verified_at or now("milliseconds")}
            else:
                verified = previous or persisted
            self.observed_activity[account_id] = {"binding": binding, "status": status, "verified": verified,
                                                  "checked": time.monotonic()}
        if status != "unknown" and status != persisted.get("status"):
            self.store.record_account_login_observation(account_id, verified)

    def _run(self):
        while not self.stopped.is_set():
            try:
                self.tick()
            except Exception:
                # A probe is retried on its next cycle. Browser text and URLs
                # are deliberately absent from logs and persisted errors.
                pass
            self.stopped.wait(1)

    def _row(self, db, session_id):
        row = db.execute("SELECT * FROM account_login_sessions WHERE id=?", (session_id,)).fetchone()
        if row is None:
            raise DomainError("本次添加账号不存在，请重新开始", "not_found", 404)
        return row

    def _public(self, row):
        result = json.loads(row["result"])
        return {"id": row["id"], "status": row["state"], "identity": json.loads(row["identity"]) if row["identity"] else None,
                "message": result.get("message", ""), "account_id": row["id"] if row["state"] == "saved" else None,
                "code": result.get("code"), "details": result.get("details", {}),
                "cleanup_pending": bool(result.get("cleanup_pending")),
                "can_retry": row["state"] in RETRY_STATES,
                "can_cancel": row["state"] not in {"saved", "removed", "cancelled"} or bool(result.get("cleanup_pending"))}

    def get(self, session_id):
        with self.store.connect() as db:
            return self._public(self._row(db, session_id))

    def state(self):
        with self.store.connect() as db:
            return [self._public(row) for row in db.execute("SELECT * FROM account_login_sessions ORDER BY created_at DESC LIMIT 20")]

    def create(self, data):
        with self.lock:
            if self.stopped.is_set():
                raise DomainError("软件正在关闭，请重新启动后添加账号", "service_stopping", 503)
            with self.store.write() as db:
                def reserve():
                    session_id = uuid4().hex
                    config = json.loads(db.execute("SELECT content FROM execution_settings WHERE id=1").fetchone()[0])
                    db.execute("INSERT INTO account_login_sessions(id,state,channel,identity,result,created_at,updated_at) VALUES(?,?,?,?,?,?,?)",
                               (session_id, "opening", config["channel"], None,
                                encode({"message": "正在打开抖音登录窗口"}), now(), now()))
                    return {"id": session_id}
                result = self.store._request(db, data.get("idempotency_key"), {"operation": "create_account_login", "data": data}, reserve)
                row = self._row(db, result["id"])
                should_open = row["state"] == "opening"
            if should_open:
                self._open(result["id"])
            return self.get(result["id"])

    def _update(self, session_id, status, message, *, code=None, details=None, identity=None, generation=None):
        next_identity = encode(identity) if identity else None
        next_result = encode({"message": message, "code": code, "details": details or {}})
        with self.store.write() as db:
            row = self._row(db, session_id)
            if row["state"] not in PENDING_STATES:
                return
            if generation is not None and row["generation"] != generation:
                return
            if (status, next_identity, next_result) == (row["state"], row["identity"], row["result"]):
                return
            db.execute("UPDATE account_login_sessions SET state=?,identity=?,result=?,updated_at=? WHERE id=?",
                       (status, next_identity, next_result, now(), session_id))

    def _open(self, session_id):
        with self.store.connect() as db:
            row = self._row(db, session_id)
            channel = row["channel"]
        try:
            self.browsers.open(session_id, channel)
            self._update(session_id, "waiting_login", "请在打开的抖音窗口中扫码登录，完成后会自动保存")
        except ChromeMissing:
            self._update(session_id, "error", CHROME_MISSING_MESSAGE, code="chrome_missing")
        except Exception:
            self._update(session_id, "error", "无法打开 Google Chrome 登录窗口，请确认 Chrome 能正常启动后重试。", code="browser_unavailable")

    def retry(self, session_id):
        with self.lock:
            if self.stopped.is_set():
                raise DomainError("软件正在关闭，请重新启动后继续登录", "service_stopping", 503)
            with self.store.connect() as db:
                current = self._row(db, session_id)
                if current["state"] not in RETRY_STATES:
                    raise DomainError("当前添加状态不能重新登录，请先核对结果", "state_conflict", 409)
                replace_login = current["state"] in {"duplicate", "cancelled"}
            if replace_login:
                try:
                    self.browsers.close(session_id)
                    self.browsers.discard_profile(session_id)
                except Exception:
                    raise DomainError("原登录窗口尚未关闭，请先关闭后重试", "browser_busy", 409) from None
            with self.store.write() as db:
                row = self._row(db, session_id)
                if row["state"] not in RETRY_STATES:
                    raise DomainError("当前添加状态不能重新登录，请先核对结果", "state_conflict", 409)
                db.execute("UPDATE account_login_sessions SET state='opening',identity=NULL,generation=generation+1,result=?,updated_at=? WHERE id=?",
                           (encode({"message": "正在重新打开登录窗口"}), now(), session_id))
            self._open(session_id)
            return self.get(session_id)

    def cancel(self, session_id):
        with self.lock:
            with self.store.write() as db:
                row = self._row(db, session_id)
                if row["state"] in {"saved", "removed"}:
                    raise DomainError("账号已经保存，请从账号管理中处理" if row["state"] == "saved" else "账号已彻底删除", "account_login_closed", 409,
                                      details={"account_id": session_id} if row["state"] == "saved" else None)
                db.execute("UPDATE account_login_sessions SET state='cancelled',identity=NULL,result=?,updated_at=? WHERE id=?",
                           (encode({"message": "已取消添加账号", "cleanup_pending": False}), now(), session_id))
            try:
                self.browsers.close(session_id)
                self.browsers.discard_profile(session_id)
            except Exception:
                with self.store.write() as db:
                    db.execute("UPDATE account_login_sessions SET result=? WHERE id=? AND state='cancelled'",
                               (encode({"message": "已取消添加，请关闭此次登录浏览器后再次清理", "cleanup_pending": True}), session_id))
            return self.get(session_id)

    def tick(self):
        with self.store.connect() as db:
            rows = [dict(row) for row in db.execute("SELECT * FROM account_login_sessions WHERE state IN ('waiting_login','verifying') ORDER BY created_at")]
        for row in rows:
            if self.stopped.is_set():
                return
            session_id = row["id"]
            endpoint = self.browsers.endpoint(session_id)
            if not endpoint:
                if self.browsers.has_exited(session_id):
                    self._update(session_id, "browser_closed", "登录窗口已关闭，账号尚未保存，可重新打开", generation=row["generation"])
                else:
                    self._update(session_id, "waiting_login", "暂时无法连接登录窗口，正在重试", generation=row["generation"])
                continue
            try:
                observed = self.probe_factory().inspect(endpoint)
                if self.stopped.is_set():
                    return
                identity = observed.get("identity") if observed.get("status") == "authenticated" else None
                if not identity:
                    self._update(session_id, "verifying" if observed.get("status") == "verifying" else "waiting_login",
                                 observed.get("message") or "请完成扫码登录", generation=row["generation"])
                    continue
                prior = json.loads(row["identity"]) if row["identity"] else None
                stable = prior and (prior.get("handle", "").casefold(), prior.get("sec_uid", "")) == (identity.get("handle", "").casefold(), identity.get("sec_uid", ""))
                if not stable:
                    self._update(session_id, "verifying", "已识别账号，正在再次核对", identity=identity, generation=row["generation"])
                    continue
                with self.lock:
                    if self.stopped.is_set():
                        return
                    observed_at = now("milliseconds")
                    self.store.complete_account_login(session_id, identity, generation=row["generation"], observed_at=observed_at)
                    self._set_activity(session_id, identity, "signed_in", {"status": "signed_in"}, verified_at=observed_at)
            except DomainError as error:
                self._update(session_id, "duplicate" if error.code == "duplicate_account" else "error", str(error), code=error.code,
                             details=error.details, generation=row["generation"])
            except Exception:
                self._update(session_id, "verifying", "暂时无法读取登录状态，请保持创作者页面打开后重试检测", generation=row["generation"])
        self.refresh_metadata()

    def refresh_metadata(self):
        """Verify activity and refresh display fields in already-open owned browsers."""
        current = time.monotonic()
        if self.stopped.is_set() or current < self._next_metadata_refresh:
            return
        self._next_metadata_refresh = current + ACTIVITY_REFRESH_SECONDS
        with self.store.connect() as db:
            accounts = [(row["id"], json.loads(row["identity"]) if row["identity"] else {}, row["login_observation"])
                        for row in db.execute("""SELECT a.id,a.login_observation,l.content AS identity
                            FROM accounts a LEFT JOIN account_links l ON l.account_id=a.id
                            WHERE a.trashed_at IS NULL AND a.platform_id='douyin'""")]
        with self.activity_lock:
            account_ids = {account_id for account_id, _, _ in accounts}
            self.observed_activity = {key: value for key, value in self.observed_activity.items() if key in account_ids}
        for account_id, known, observation in accounts:
            if self.stopped.is_set():
                return
            try:
                endpoint = self.browsers.endpoint(account_id)
                result = self.probe_factory().inspect(endpoint) if endpoint else {}
            except Exception:
                result = {}
            try:
                status = _login_status(known, result)
                self._set_activity(account_id, known, status, saved_login_activity(observation, known))
                if status != "signed_in":
                    continue
                observed = result.get("identity") or {}
                if not known.get("handle") or account_login_binding(known)[0] != account_login_binding(observed)[0]:
                    continue
                if known.get("sec_uid") and observed.get("sec_uid") != known["sec_uid"]:
                    continue
                if ((observed.get("nickname") or known.get("nickname")) == known.get("nickname")
                        and (not observed.get("avatar_url") or observed["avatar_url"] == known.get("avatar_url"))):
                    continue
                with self.lock:
                    if self.stopped.is_set():
                        return
                    self.store.refresh_account_metadata(account_id, observed)
            except Exception:
                # Display metadata is optional. Publication still performs its
                # independent identity checks before using the browser.
                continue
