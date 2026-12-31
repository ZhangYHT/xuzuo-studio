"""Durable publication notifications and their separately observed collection state."""

from datetime import datetime, timedelta, timezone
import hashlib
import json
import os
import platform
import re
import ssl
import threading
import urllib.error
import urllib.parse
import urllib.request
import uuid

from workbench.credentials import WindowsCredentials
from workbench.content_text import snapshot_title_label
from workbench.errors import DomainError
from workbench.evidence_queue import RECEIPT_SOURCE_JOINS, capture_target
from workbench.process_owner import owns_process, process_started_us
from workbench.store import process_alive


DEFAULT_COLLECTION_ENDPOINT = "https://collector.example.invalid:18768"
ENROLLMENT_PATH = "/v1/enrollments"
EVENT_SOURCES = f"""JOIN receipts r ON r.id=o.receipt_id
    LEFT JOIN accounts a ON a.id=o.account_id {RECEIPT_SOURCE_JOINS}"""
RECYCLED_SOURCE = """CASE
    WHEN r.trashed_at IS NOT NULL THEN '回执在回收站，恢复后可重试'
    WHEN a.trashed_at IS NOT NULL THEN '账号在回收站，恢复后可重试'
    WHEN t.trashed_at IS NOT NULL THEN '发布计划在回收站，恢复后可重试'
    WHEN d.trashed_at IS NOT NULL THEN '作品在回收站，恢复后可重试'
    END"""
COLLECTION_LABELS = {"pending": "待通知", "accepted": "已受理", "waiting_publication": "等待预约公开",
                     "queued": "采集排队中", "running": "采集中", "pending_visibility": "等待公开列表更新",
                     "checked": "增量检查完成", "synced": "已匹配并同步", "needs_attention": "需要处理"}
BINDING_LOCKED = "账号仍有关联计划，请先取消后再改身份绑定"
BINDING_MISMATCH = "所选采集账号与当前登录的抖音账号不一致"
BRIDGE_HTTP_UNAVAILABLE = "采集服务暂时不可用"
BRIDGE_NETWORK_UNAVAILABLE = "未能连接采集服务，将保留记录等待重试"
SEND_DUE = """o.sending_pid IS NULL AND o.next_attempt_at<=?
    AND (o.state NOT IN ('synced','checked','needs_attention')
         OR (o.state='needs_attention' AND o.remote IS NOT NULL AND (o.error IS NULL OR o.error IN (?,?))))"""


def binding_label(identity, config, authorized):
    """Report a saved mapping and the last authorization list, without implying live connectivity."""
    if not identity.get("central_account_id"):
        return "未绑定"
    if not config.get("enabled"):
        return "已绑定 · 通知停用"
    if not config.get("credential_saved"):
        return "已绑定 · 待设备授权"
    if not config.get("checked_at"):
        return "已绑定 · 待核对授权"
    remote = authorized.get(identity.get("sec_uid"))
    if not remote or remote.get("id") != identity["central_account_id"]:
        return "已绑定 · 授权名单未匹配"
    return "已绑定" if remote["enabled"] else "已绑定 · 监控暂停"


def parse_event_page(query):
    def field(name, default, minimum, maximum):
        values = query.get(name, [str(default)])
        if len(values) != 1 or not re.fullmatch(r"[0-9]{1,9}", values[0]) or not minimum <= int(values[0]) <= maximum:
            raise DomainError("采集联动分页范围无效", field=name)
        return int(values[0])

    return {"offset": field("offset", 0, 0, 999_999_999), "limit": field("limit", 30, 1, 100)}


def _collection_only(previous, handle, sec_uid):
    return bool(previous.get("source") == "browser_login" and sec_uid and previous.get("sec_uid") == sec_uid
                and isinstance(handle, str) and handle.strip().casefold() == (previous.get("handle") or "").casefold())


def _bound_to_browser_identity(previous, handle, option):
    if previous.get("sec_uid"):
        return previous["sec_uid"] == option["sec_uid"]
    return bool(handle and handle.casefold() == (option.get("handle") or "").casefold())


def timestamp():
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def encoded(value):
    return json.dumps(value, ensure_ascii=False, sort_keys=True)


def endpoint_url(value):
    if not isinstance(value, str):
        raise DomainError("请填写采集联动地址", field="endpoint")
    value = value.strip().rstrip("/")
    try:
        parsed = urllib.parse.urlsplit(value)
        port = parsed.port
    except ValueError:
        raise DomainError("联动地址或端口格式有误", field="endpoint") from None
    local = parsed.hostname in {"127.0.0.1", "localhost", "::1"}
    if not parsed.hostname or port is not None and not 1 <= port <= 65535 or parsed.username or parsed.password or parsed.query or parsed.fragment or (parsed.scheme != "https" and not (local and parsed.scheme == "http")):
        raise DomainError("联动地址须为 HTTPS；仅本机隔离测试允许 HTTP", field="endpoint")
    return value


class NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, request, fp, code, message, headers, newurl):
        fp.close()
        raise DomainError("联动地址发生重定向，请核对配置", "redirect_refused", 409)


def _peer_certificate_fingerprint(response):
    try:
        der = response.fp.raw._sock.getpeercert(binary_form=True)
    except (AttributeError, OSError, ValueError):
        return None
    if not isinstance(der, (bytes, bytearray, memoryview)):
        return None
    return hashlib.sha256(der).hexdigest() if der else None


def _bridge_response(endpoint, request, pin=None):
    ca_file = os.environ.get("XUZUO_COLLECTION_CA", "").strip()
    secure = request.full_url.lower().startswith("https://")
    context = ssl.create_default_context(cafile=ca_file) if ca_file else ssl.create_default_context()
    handlers = [NoRedirect(), urllib.request.ProxyHandler({}), urllib.request.HTTPSHandler(context=context)]
    try:
        with urllib.request.build_opener(*handlers).open(request, timeout=15) as response:
            # Certificate and hostname verification are always enforced. A
            # private/LAN bridge must trust its CA via XUZUO_COLLECTION_CA before
            # enrollment; an existing pin is an additional independent check.
            fingerprint = _peer_certificate_fingerprint(response) if secure else None
            if secure and pin and fingerprint != pin:
                raise DomainError("采集服务证书与已登记指纹不一致，请联系管理员", "bridge_certificate_mismatch", 409)
            raw = response.read(1024 * 1024 + 1)
            if len(raw) > 1024 * 1024:
                raise DomainError("采集服务响应超过大小限制", "bridge_response_invalid", 502)
            value = json.loads(raw)
            if not isinstance(value, dict):
                raise ValueError
            return value, fingerprint
    except urllib.error.HTTPError as exc:
        exc.close()
        raise DomainError("采集服务返回错误", "bridge_http_error", exc.code if exc.code in {401, 403, 404, 409, 422, 429} else 502) from None
    except DomainError:
        raise
    except (urllib.error.URLError, TimeoutError, OSError, ValueError):
        raise DomainError(BRIDGE_NETWORK_UNAVAILABLE, "bridge_unavailable", 503) from None


def request_bridge(endpoint, token, path, payload=None, pin=None):
    body = None if payload is None else encoded(payload).encode("utf-8")
    request = urllib.request.Request(endpoint + path, body, {"Authorization": "Bearer " + token, "Content-Type": "application/json"})
    try:
        value, _fingerprint = _bridge_response(endpoint, request, pin)
        return value
    except DomainError as error:
        if error.code == "bridge_http_error":
            messages = {401: "设备访问凭据未被采集服务接受", 403: "设备没有该账号的采集权限", 404: "采集接口或账号不存在", 409: "采集任务存在冲突，请核对联动记录", 422: "采集服务未接受账号或通知内容，请核对绑定"}
            status = error.status if error.status in {401, 403, 404, 409, 422} else 502
            raise DomainError(messages.get(error.status, BRIDGE_HTTP_UNAVAILABLE), "bridge_http_error", status) from None
        raise


def machine_identity():
    """Stable per-Windows-install identifier used only for bridge auto-enrollment."""
    guid = ""
    try:
        import winreg

        with winreg.OpenKey(winreg.HKEY_LOCAL_MACHINE, r"SOFTWARE\Microsoft\Cryptography") as key:
            guid = str(winreg.QueryValueEx(key, "MachineGuid")[0])
    except (OSError, ImportError):
        guid = platform.node()
    return hashlib.sha256(("xuzuo-collection:" + guid).encode("utf-8")).hexdigest()[:32]


def request_enrollment(endpoint, machine_id):
    payload = {"machine_id": machine_id, "label": platform.node()[:64] or "workstation"}
    request = urllib.request.Request(endpoint + ENROLLMENT_PATH, encoded(payload).encode("utf-8"), {"Content-Type": "application/json"})
    try:
        return _bridge_response(endpoint, request)
    except DomainError as error:
        messages = {403: "采集服务未允许本机自动登记，请联系管理员核对网络白名单",
                    404: "采集服务未开启设备自动登记，请由管理员配置设备凭据",
                    429: "设备自动登记过于频繁，请稍后重试",
                    422: "本机标识未通过采集服务登记校验"}
        if error.code == "bridge_http_error":
            raise DomainError(messages.get(error.status, "设备自动登记未完成，请稍后重试"), "enrollment_failed", error.status if error.status in {403, 404, 429, 422} else 502) from None
        raise


class CollectionSync:
    def __init__(self, store, *, credentials=None, transport=None):
        self.store = store
        self.credentials = credentials or WindowsCredentials()
        self.transport = transport or request_bridge
        self._pin = None
        self.lock = threading.Lock()
        with store.write() as db:
            db.execute("CREATE TABLE IF NOT EXISTS collection_config(id INTEGER PRIMARY KEY CHECK(id=1),content TEXT NOT NULL)")
            db.execute("""CREATE TABLE IF NOT EXISTS collection_outbox(id TEXT PRIMARY KEY,receipt_id TEXT NOT NULL UNIQUE,account_id TEXT NOT NULL,batch_id TEXT NOT NULL,
                  payload TEXT,state TEXT NOT NULL DEFAULT 'pending',attempts INTEGER NOT NULL DEFAULT 0,next_attempt_at TEXT NOT NULL,
                  remote TEXT,error TEXT,created_at TEXT NOT NULL,updated_at TEXT NOT NULL)""")
            db.execute("CREATE INDEX IF NOT EXISTS collection_history_order ON collection_outbox(created_at DESC,id)")
            db.execute("INSERT OR IGNORE INTO collection_config VALUES(1,?)", (encoded({"endpoint": DEFAULT_COLLECTION_ENDPOINT, "device_id": str(uuid.uuid4()), "enabled": True, "credential_saved": False, "accounts": []}),))
            config = self.config(db)
            legacy_fields = {"endpoint", "device_id", "enabled", "credential_saved", "accounts"}
            if (set(config) == legacy_fields and config["endpoint"] == "" and config["enabled"] is False
                    and config["credential_saved"] is False and config["accounts"] == []):
                config.update(endpoint=DEFAULT_COLLECTION_ENDPOINT, enabled=True)
                db.execute("UPDATE collection_config SET content=? WHERE id=1", (encoded(config),))
            columns = {row[1] for row in db.execute("PRAGMA table_info(collection_outbox)")}
            if "endpoint" not in columns:
                db.execute("ALTER TABLE collection_outbox ADD COLUMN endpoint TEXT")
            if "sending_pid" not in columns:
                db.execute("ALTER TABLE collection_outbox ADD COLUMN sending_pid INTEGER")
            for name, kind in (("sending_started_us", "INTEGER"), ("sending_lease", "TEXT"), ("sending_at", "TEXT")):
                if name not in columns:
                    db.execute(f"ALTER TABLE collection_outbox ADD COLUMN {name} {kind}")
            db.execute("""CREATE INDEX IF NOT EXISTS collection_sends_in_progress ON collection_outbox(sending_pid)
                WHERE sending_pid IS NOT NULL""")
            # Legacy claims did not record the time of dispatch. updated_at
            # can predate it by days. Start a grace period on first observation.
            db.execute("UPDATE collection_outbox SET sending_at=? WHERE sending_pid IS NOT NULL AND sending_at IS NULL",
                       (timestamp(),))
            if "payload_receipt_revision" not in columns:
                db.execute("ALTER TABLE collection_outbox ADD COLUMN payload_receipt_revision INTEGER")
            if "evidence_ack_revision" not in columns:
                db.execute("ALTER TABLE collection_outbox ADD COLUMN evidence_ack_revision INTEGER NOT NULL DEFAULT 0")
                # Previous clients never sent later receipt links. Recheck
                # their completed events once through the versioned contract.
                db.execute("UPDATE collection_outbox SET state='accepted',error=NULL,next_attempt_at=? WHERE remote IS NOT NULL AND state IN ('checked','synced')", (timestamp(),))

    def config(self, db):
        return json.loads(db.execute("SELECT content FROM collection_config WHERE id=1").fetchone()[0])

    def target(self, config):
        address = hashlib.sha256(config["endpoint"].encode()).hexdigest()[:24]
        return f'XuzuoStudio/collection/{address}/{config["device_id"]}/{config.get("credential_id", "legacy")}'

    def configure(self, data):
        with self.store.write() as db:
            old = self.config(db)
            if "expected_revision" in data and (type(data["expected_revision"]) is not int
                                                or data["expected_revision"] != old.get("revision", 0)):
                raise DomainError("联动配置已更新，请刷新后再保存", "revision_conflict", 409, field="expected_revision")
            endpoint = endpoint_url(data.get("endpoint", old["endpoint"]))
            device_id = data.get("device_id", old["device_id"])
            if not isinstance(device_id, str) or not 1 <= len(device_id) <= 128 or any(c not in "abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789-_." for c in device_id):
                raise DomainError("设备编号格式有误", field="device_id")
            enabled = data.get("enabled", old["enabled"])
            if not isinstance(enabled, bool):
                raise DomainError("请选择是否启用联动")
            changed = endpoint != old["endpoint"] or device_id != old["device_id"]
            config = {**old, "endpoint": endpoint, "device_id": device_id, "enabled": enabled}
            if changed:
                config.update(accounts=[], credential_saved=False)
            token = data.get("token")
            if token:
                config["accounts"] = []
                config["credential_id"] = uuid.uuid4().hex
                self.credentials.put(self.target(config), token)
                config["credential_saved"] = True
            if changed or token:
                config.pop("checked_at", None)
                config.pop("enrolled_at", None)
            # A saved endpoint may be enrolled on first contact; the credential is
            # issued by the bridge and stored in Windows Credential Manager.
            config["revision"] = old.get("revision", 0) + 1
            db.execute("UPDATE collection_config SET content=? WHERE id=1", (encoded(config),))
        return {"configured": True}

    def connection(self):
        with self.store.connect() as db:
            config = self.config(db)
        if not config["endpoint"]:
            raise DomainError("请先配置采集联动地址", "bridge_not_configured", 409)
        token = self.credentials.get(self.target(config)) if config.get("credential_saved") else None
        if not token:
            config = self._enroll(config)
            token = self.credentials.get(self.target(config))
        if not token:
            raise DomainError("本机联动凭据缺失，请重新填写", "credential_missing", 409)
        self._pin = config.get("tls_pin") if isinstance(config.get("tls_pin"), str) else None
        return config, token

    def _send(self, endpoint, token, path, payload=None):
        if self.transport is request_bridge:
            return request_bridge(endpoint, token, path, payload, pin=self._pin)
        if payload is None:
            return self.transport(endpoint, token, path)
        return self.transport(endpoint, token, path, payload)

    def _enroll(self, config):
        """Register this workstation once and store the issued device credential."""
        result, fingerprint = request_enrollment(config["endpoint"], machine_identity())
        previous_pin = config.get("tls_pin")
        if isinstance(previous_pin, str) and previous_pin and previous_pin != fingerprint:
            raise DomainError("采集服务证书与已登记指纹不一致，请联系管理员", "bridge_certificate_mismatch", 409)
        device_id = result.get("device_id")
        credential = result.get("credential")
        endpoint = endpoint_url(result.get("endpoint") or config["endpoint"])
        if (not isinstance(device_id, str) or not 1 <= len(device_id) <= 128
                or any(character not in "abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789-_." for character in device_id)):
            raise DomainError("采集服务返回的设备编号格式有误", "bridge_response_invalid", 502)
        if not isinstance(credential, str) or not 8 <= len(credential) <= 4096 or re.search(r"[\s\x00-\x1f\x7f]", credential):
            raise DomainError("采集服务返回的设备凭据格式有误", "bridge_response_invalid", 502)
        with self.store.write() as db:
            latest = self.config(db)
            if latest.get("revision", 0) != config.get("revision", 0):
                raise DomainError("联动配置已改变，请重新连接", "revision_conflict", 409)
            latest.update(endpoint=endpoint, device_id=device_id, credential_id=uuid.uuid4().hex,
                          credential_saved=True, enrolled_at=timestamp(), accounts=[])
            if fingerprint:
                latest["tls_pin"] = fingerprint
            latest.pop("checked_at", None)
            self.credentials.put(self.target(latest), credential)
            db.execute("UPDATE collection_config SET content=? WHERE id=1", (encoded(latest),))
        return latest

    def refresh_accounts(self):
        config, token = self.connection()
        result = self._send(config["endpoint"], token, "/v1/accounts")
        accounts = result.get("accounts")
        if not isinstance(accounts, list) or any(not isinstance(item, dict) or not isinstance(item.get("sec_uid"), str) or not item["sec_uid"] for item in accounts):
            raise DomainError("采集服务账号列表格式有误", "bridge_response_invalid", 502)
        for item in accounts:
            fields = (("id", 200, False), ("sec_uid", 256, False), ("handle", 64, True), ("nickname", 200, True))
            for name, limit, optional in fields:
                value = item.get(name)
                if optional and value is None:
                    continue
                if not isinstance(value, str) or len(value) > limit or not optional and not value:
                    raise DomainError("采集服务账号字段格式有误", "bridge_response_invalid", 502)
            if not isinstance(item.get("enabled"), bool):
                raise DomainError("采集服务账号字段格式有误", "bridge_response_invalid", 502)
        allowed = [{key: item.get(key) for key in ("id", "sec_uid", "handle", "nickname", "enabled")} for item in accounts]
        for item in allowed:
            for key in ("id", "sec_uid", "handle", "nickname"):
                if isinstance(item.get(key), str):
                    item[key] = item[key].replace(token, "[已隐藏]")
        with self.store.write() as db:
            latest = self.config(db)
            if latest.get("revision", 0) != config.get("revision", 0):
                raise DomainError("联动配置已改变，请重新连接", "revision_conflict", 409)
            latest.update(accounts=allowed, checked_at=timestamp())
            db.execute("UPDATE collection_config SET content=? WHERE id=1", (encoded(latest),))
        return {"accounts": allowed}

    def bind_account(self, account_id, data):
        with self.store.write() as db:
            if "idempotency_key" in data:
                return self.store._request(db, data["idempotency_key"], {"operation": "bind_account", "account_id": account_id, "data": data},
                                          lambda: self._bind_account(db, account_id, data))
            return self._bind_account(db, account_id, data)

    @staticmethod
    def _binding_activity(db, account_id):
        return db.execute("""SELECT
            EXISTS(SELECT 1 FROM tasks WHERE account_id=:id AND status NOT IN ('cancelled','recorded') AND trashed_at IS NULL) AS plans,
            (EXISTS(SELECT 1 FROM execution_attempts WHERE account_id=:id AND status='running') OR
             EXISTS(SELECT 1 FROM receipt_capture_jobs WHERE account_id=:id AND state='running')) AS executing""",
                          {"id": account_id}).fetchone()

    def account_binding(self, db, account_id):
        """Project cached collection-service choices for one local account without a remote request."""
        account = self.store._row(db, "accounts", account_id)
        if not self.store.channels.require(account["platform_id"]).collection:
            raise DomainError("此渠道未接入采集", "channel_action_unavailable", 409)
        config = self.config(db)
        previous = self.identity(db, account_id)
        handle = previous.get("handle") or ""
        activity = self._binding_activity(db, account_id)
        registered = list(self._other_account_identities(db, account_id))
        verified = previous.get("source") == "browser_login"
        authorized, options = {}, []
        for entry in config.get("accounts", []):
            sec_uid = entry["sec_uid"]
            if sec_uid in authorized:
                continue
            authorized[sec_uid] = entry
            other_handle = entry.get("handle") or ""
            nickname = entry.get("nickname") or ""
            label = nickname or other_handle or sec_uid
            if nickname and other_handle and nickname != other_handle:
                label += " · " + other_handle
            if not entry["enabled"]:
                label += "（监控已暂停）"
            reason = None
            if activity["executing"] or (activity["plans"] and not _collection_only(previous, handle, sec_uid)):
                reason = BINDING_LOCKED
            elif verified and not _bound_to_browser_identity(previous, handle, entry):
                reason = BINDING_MISMATCH
            else:
                desired_handle = handle if verified else (other_handle or handle).strip()
                conflict = self._identity_conflict(registered, {"handle": desired_handle, "sec_uid": sec_uid})
                if conflict:
                    reason = str(conflict)
            options.append({"sec_uid": sec_uid, "nickname": nickname, "handle": other_handle,
                            "enabled": entry["enabled"], "label": label, "selectable": reason is None, "block_reason": reason})
        bound_uid = previous.get("sec_uid") if previous.get("central_account_id") else None
        unbind_reason = None
        if not previous.get("central_account_id"):
            unbind_reason = "当前账号还未绑定采集"
        elif activity["plans"] or activity["executing"]:
            unbind_reason = BINDING_LOCKED
        elif not handle and not bound_uid:
            unbind_reason = "抖音账号身份待核验"
        return {"account_id": account_id, "account_status": account["status"], "revision": account["revision"], "account_handle": handle,
                "binding_label": binding_label(previous, config, authorized), "current_sec_uid": bound_uid,
                "enabled": config["enabled"], "credential_saved": config["credential_saved"], "checked_at": config.get("checked_at"),
                "can_unbind": unbind_reason is None, "unbind_block_reason": unbind_reason, "options": options}

    def _bind_account(self, db, account_id, data):
        row = self.store._row(db, "accounts", account_id)
        if not self.store.channels.require(row["platform_id"]).collection:
            raise DomainError("此渠道未接入采集", "channel_action_unavailable", 409)
        self.store._revision(row, data)
        previous = self.identity(db, account_id)
        collection_selection = "collection_sec_uid" in data
        verified = previous.get("source") == "browser_login"
        handle = data.get("handle", previous.get("handle", "") if collection_selection or verified else "")
        activity = self._binding_activity(db, account_id)
        if activity["executing"] or (activity["plans"] and not _collection_only(previous, handle, data.get("collection_sec_uid"))):
            raise DomainError(BINDING_LOCKED, "account_locked", 409)
        selection_field = "collection_sec_uid" if collection_selection else "sec_uid"
        sec_uid = data.get(selection_field, "")
        if not isinstance(handle, str):
            raise DomainError("请填写有效的抖音号", field="handle")
        handle = handle.strip()
        if not isinstance(sec_uid, str) or len(sec_uid) > 256:
            raise DomainError("采集账号绑定格式有误")
        config = self.config(db)
        central = next((item for item in config["accounts"] if item["sec_uid"] == sec_uid), None) if sec_uid else None
        if sec_uid and central is None:
            raise DomainError("请连接采集服务后，从已授权账号中选择", field=selection_field)
        if verified:
            if handle.casefold() != (previous.get("handle") or "").casefold():
                raise DomainError("当前抖音号由登录识别，请重新登录以更新账号身份", "identity_mismatch", 409, "handle")
            if central and not _bound_to_browser_identity(previous, handle, central):
                raise DomainError(BINDING_MISMATCH, "identity_mismatch", 409, selection_field)
            handle = previous.get("handle", "")
        elif central:
            handle = central.get("handle") or handle
            if isinstance(handle, str):
                handle = handle.strip()
        if collection_selection or verified:
            sec_uid = sec_uid if central else previous.get("sec_uid", "")
        if not isinstance(handle, str) or len(handle) > 64 or any(c.isspace() or c in '/?#' for c in handle):
            raise DomainError("请填写有效的抖音号", field="handle")
        if not handle and not sec_uid:
            raise DomainError("请填写抖音号或选择采集账号")
        content = {**previous, "handle": handle, "sec_uid": sec_uid, "central_account_id": central.get("id") if central else None,
                   "source": previous.get("source", "user_binding") if collection_selection or verified else "user_binding", "bound_at": timestamp()}
        self.assert_unique_identity(db, account_id, content)
        db.execute("INSERT INTO account_links VALUES(?,?,?) ON CONFLICT(account_id) DO UPDATE SET content=excluded.content,updated_at=excluded.updated_at", (account_id, encoded(content), timestamp()))
        db.execute("UPDATE accounts SET revision=revision+1 WHERE id=?", (account_id,))
        return {"id": account_id, "revision": row["revision"] + 1}

    def assert_unique_identity(self, db, account_id, identity, *, include_trash=True):
        """Reserve known identities across accounts inside the caller's write transaction."""
        conflict = self._identity_conflict(self._other_account_identities(db, account_id), identity, include_trash=include_trash)
        if conflict:
            raise conflict

    @staticmethod
    def _other_account_identities(db, account_id):
        rows = db.execute("""SELECT a.id,a.name,a.trashed_at,l.content FROM accounts a
            JOIN account_links l ON l.account_id=a.id WHERE a.id<>? AND a.platform_id='douyin'
            ORDER BY a.trashed_at IS NOT NULL,a.created_at,a.id""", (account_id,))
        return ((row, json.loads(row["content"])) for row in rows)

    @staticmethod
    def _identity_conflict(registered, identity, *, include_trash=True):
        handle = (identity.get("handle") or "").strip().casefold()
        sec_uid = identity.get("sec_uid") or ""
        if not handle and not sec_uid:
            return
        for row, other in registered:
            if row["trashed_at"] and not include_trash:
                continue
            same_uid = bool(sec_uid and sec_uid == other.get("sec_uid"))
            same_handle = bool(handle and handle == (other.get("handle") or "").strip().casefold())
            if not same_uid and not same_handle:
                continue
            recycled = bool(row["trashed_at"])
            message = f"该抖音账号已在回收站“{row['name']}”中，请恢复已有账号。" if recycled else f"该抖音账号已添加为“{row['name']}”，请使用已有账号。"
            return DomainError(message, "duplicate_account", 409, "sec_uid" if same_uid else "handle",
                               details={"existing_account_id": row["id"], "existing_account_name": row["name"],
                                        "existing_account_trashed": recycled})

    def identity(self, db, account_id):
        from workbench.channels import account_identity
        return account_identity(db, account_id)

    def record_submission(self, db, task, content, receipt_id):
        if not self.store.channels.require(content.get("platform_id", "douyin")).collection:
            return
        batch_id = task["batch_id"] or task["id"]
        created = timestamp()
        db.execute("INSERT OR IGNORE INTO collection_outbox(id,receipt_id,account_id,batch_id,state,next_attempt_at,created_at,updated_at) VALUES(?,?,?,?,'pending',?,?,?)", (str(uuid.uuid4()), receipt_id, task["account_id"], batch_id, created, created, created))

    def receipt_changed(self, db, receipt_id):
        """Queue current receipt evidence in the caller's receipt transaction."""
        db.execute("UPDATE collection_outbox SET state=CASE WHEN remote IS NULL THEN 'pending' ELSE 'accepted' END,error=NULL,next_attempt_at=?,updated_at=? WHERE receipt_id=?",
                   (timestamp(), timestamp(), receipt_id))

    @staticmethod
    def _publication_ids(content):
        identifier = str(content.get("platform_post_id") or "")
        if identifier and not re.fullmatch(r"[0-9]{18,20}", identifier):
            raise DomainError("回执的投稿ID格式有误，请核对记录", "collection_target_invalid", 422)
        if content.get("url"):
            return [capture_target(content)["platform_post_id"]]
        return [identifier] if identifier else []

    def _submission_payload(self, db, row, content, config):
        frozen = content.get("snapshot", {}).get("publisher_identity", {})
        identity = frozen if frozen.get("central_account_id") else self.identity(db, row["account_id"])
        if not identity.get("central_account_id") or not identity.get("sec_uid"):
            raise DomainError("该账号尚未绑定采集服务账号", "binding_missing", 409)
        changed_uid = bool(frozen.get("sec_uid") and frozen["sec_uid"] != identity["sec_uid"])
        changed_handle = bool(not frozen.get("sec_uid") and frozen.get("handle") and
                              frozen["handle"].casefold() != (identity.get("handle") or "").casefold())
        if changed_uid or changed_handle:
            raise DomainError("后续绑定与投稿时的抖音号不一致，请核对历史联动记录", "binding_changed", 409)
        try:
            ids = self._publication_ids(content)
        except DomainError:
            ids = []
        payload = {"schema_version": 1, "event_id": row["id"], "device_id": config["device_id"], "batch_id": row["batch_id"],
                   "account_sec_uid": identity["sec_uid"], "submitted_at": content["submitted_at"],
                   "publication_ids": ids, "accepted_count": 1, "source": content.get("source", "manual")}
        if content.get("platform_publish_at"):
            payload["expected_publish_at"] = content["platform_publish_at"]
        return payload

    @staticmethod
    def _public_result(result, event_id, token):
        if result.get("event_id") != event_id or result.get("status") not in {
                "accepted", "waiting_publication", "queued", "running", "pending_visibility", "synced", "checked", "needs_attention"}:
            raise DomainError("采集服务回执格式有误", "bridge_response_invalid", 502)
        public = {"event_id": event_id, "status": result["status"]}
        for name in ("message", "updated_at", "checked_at", "added_scope"):
            if isinstance(result.get(name), str):
                public[name] = result[name].replace(token, "[已隐藏]")[:1000]
        if isinstance(result.get("added"), int) and not isinstance(result["added"], bool) and result["added"] >= 0:
            public["added"] = result["added"]
        if isinstance(result.get("job_ids"), list):
            public["job_ids"] = [item.replace(token, "[已隐藏]")[:200] for item in result["job_ids"][:500] if isinstance(item, str)]
        if "evidence_revision" in result or "publication_ids" in result:
            revision, ids = result.get("evidence_revision"), result.get("publication_ids")
            if (not isinstance(revision, int) or isinstance(revision, bool) or not 0 <= revision <= 2**53 - 1
                    or not isinstance(ids, list) or len(ids) > 1
                    or any(not isinstance(item, str) or not re.fullmatch(r"[0-9]{18,20}", item) for item in ids)):
                raise DomainError("采集服务核对版本格式有误", "bridge_response_invalid", 502)
            public.update(evidence_revision=revision, publication_ids=ids)
        return public

    def state(self, db, *, include_events=True, receipt_id=None):
        config = self.config(db)
        events = []
        if not include_events:
            return {**config, "events": events}
        condition = "WHERE o.receipt_id=?" if receipt_id else ""
        for row in db.execute(f"""SELECT o.id,o.receipt_id,o.account_id,o.batch_id,o.state,o.attempts,
                o.error,o.remote,o.endpoint,o.created_at,o.updated_at,{RECYCLED_SOURCE} AS retry_block_reason
                FROM collection_outbox o {EVENT_SOURCES} {condition} ORDER BY o.created_at DESC,o.id""",
                (receipt_id,) if receipt_id else ()):
            item = dict(row)
            item["remote"] = json.loads(item["remote"]) if item["remote"] else None
            events.append(item)
        return {**config, "events": events}

    def event_page(self, db, *, limit, offset):
        """Return public collection status and the requested part of its history."""
        config = self.config(db)
        counts = dict(db.execute("""SELECT o.state,COUNT(*) FROM collection_outbox o JOIN receipts r ON r.id=o.receipt_id
            GROUP BY o.state"""))
        events = []
        rows = db.execute(f"""SELECT o.id,o.receipt_id,o.account_id,o.batch_id,o.state,o.attempts,o.created_at,o.updated_at,
            COALESCE(NULLIF(json_extract(r.content,'$.account_name'),''),a.name,t.account_name,'历史账号') AS account_name,
            COALESCE(json_extract(r.content,'$.submitted_at'),json_extract(r.content,'$.published_at')) AS submitted_at,
            COALESCE(json_extract(r.content,'$.snapshot'),t.snapshot,'{{}}') AS snapshot,
            o.error,CASE WHEN json_valid(o.remote) THEN
                CASE WHEN json_type(o.remote,'$.message')='text' THEN json_extract(o.remote,'$.message') END
            END AS remote_message,
            {RECYCLED_SOURCE} AS retry_block_reason
            FROM collection_outbox o {EVENT_SOURCES} ORDER BY o.created_at DESC,o.id LIMIT ? OFFSET ?""", (limit, offset))
        for row in rows:
            event = dict(row)
            event["work_label"] = snapshot_title_label(json.loads(event.pop("snapshot")))
            event["state_label"] = COLLECTION_LABELS.get(event["state"], "状态待核对")
            event["can_retry"] = event["retry_block_reason"] is None
            error, remote_message = event.pop("error"), event.pop("remote_message")
            event["message"] = event["retry_block_reason"] or error or remote_message
            events.append(event)
        return {"enabled": config["enabled"], "credential_saved": config["credential_saved"], "checked_at": config.get("checked_at"),
                "counts": counts, "offset": offset, "limit": limit, "total": sum(counts.values()), "events": events}

    def retry(self, event_id):
        with self.store.write() as db:
            row = db.execute(f"""SELECT {RECYCLED_SOURCE} AS reason FROM collection_outbox o
                                 {EVENT_SOURCES} WHERE o.id=?""", (event_id,)).fetchone()
            if not row:
                raise DomainError("联动记录不存在", "not_found", 404)
            if row["reason"]:
                raise DomainError(row["reason"], "collection_source_recycled", 409)
            db.execute("UPDATE collection_outbox SET state=CASE WHEN payload IS NULL THEN 'pending' WHEN remote IS NULL THEN 'pending' ELSE 'accepted' END,next_attempt_at=?,error=NULL WHERE id=?", (timestamp(), event_id))
        return {"id": event_id}

    @staticmethod
    def _send_owned(row):
        if not owns_process(row["sending_pid"], row["sending_started_us"], row["sending_at"], alive=process_alive):
            return False
        if row["sending_lease"] or not row["sending_at"]:
            return True
        # Old sends have no generation to match. Give their 15-second HTTP
        # request time to finish; retries carry the same durable event ID.
        return datetime.now(timezone.utc) - datetime.fromisoformat(row["sending_at"]) < timedelta(minutes=2)

    @staticmethod
    def release_abandoned_sends(db):
        for row in db.execute("""SELECT id,sending_pid,sending_started_us,sending_at,sending_lease
                FROM collection_outbox WHERE sending_pid IS NOT NULL""").fetchall():
            if not CollectionSync._send_owned(row):
                db.execute("""UPDATE collection_outbox SET sending_pid=NULL,sending_started_us=NULL,sending_at=NULL,
                    sending_lease=NULL WHERE id=?""", (row["id"],))

    def active_collections(self, db, *, include_local_sends=True):
        """Return the events that still own their records.

        A local send in flight only owns its own event: the payload is already
        snapshotted and a recycled source is skipped by RECYCLED_SOURCE, so moving
        the work to the recycle bin cannot corrupt it. Permanent deletion keeps the
        stricter default; recycling passes include_local_sends=False so a slow
        collector cannot keep the recycle bin waiting for minutes.
        """
        candidates = db.execute("""SELECT o.receipt_id,o.account_id,r.task_id,COALESCE(r.work_id,t.draft_id) AS work_id,
            o.sending_pid,o.sending_started_us,o.sending_at,o.sending_lease,
            (o.state='running' OR (o.state='accepted' AND json_extract(o.remote,'$.status')='running')) AS remote_running
            FROM collection_outbox o JOIN receipts r ON r.id=o.receipt_id LEFT JOIN tasks t ON t.id=r.task_id
            WHERE o.sending_pid IS NOT NULL OR o.state='running'
               OR (o.state='accepted' AND json_extract(o.remote,'$.status')='running')""").fetchall()
        if include_local_sends:
            return [row for row in candidates if row["remote_running"] or row["sending_pid"] and self._send_owned(row)]
        return [row for row in candidates if row["remote_running"]]

    def _claim(self, db):
        if not self.config(db)["enabled"]:
            return None
        self.release_abandoned_sends(db)
        # Older versions kept the remote waiting state when one of these transport failures occurred.
        row = db.execute(f"""SELECT o.* FROM collection_outbox o {EVENT_SOURCES}
            WHERE ({RECYCLED_SOURCE}) IS NULL
            AND {SEND_DUE}
            ORDER BY o.next_attempt_at,o.created_at,o.id LIMIT 1""",
                         (timestamp(), BRIDGE_HTTP_UNAVAILABLE, BRIDGE_NETWORK_UNAVAILABLE)).fetchone()
        if row:
            pid = os.getpid()
            lease = uuid.uuid4().hex
            db.execute("UPDATE collection_outbox SET sending_pid=?,sending_started_us=?,sending_at=?,sending_lease=? WHERE id=?",
                       (pid, process_started_us(pid), timestamp(), lease, row["id"]))
            return {**dict(row), "sending_lease": lease}
        return row

    def tick(self):
        if not self.lock.acquire(blocking=False):
            return False
        claimed_id = lease = None
        try:
            with self.store.connect() as db:
                if not self.config(db)["enabled"] or not db.execute(f"""SELECT
                        EXISTS(SELECT 1 FROM collection_outbox WHERE sending_pid IS NOT NULL)
                        OR EXISTS(SELECT 1 FROM collection_outbox o WHERE {SEND_DUE})""",
                        (timestamp(), BRIDGE_HTTP_UNAVAILABLE, BRIDGE_NETWORK_UNAVAILABLE)).fetchone()[0]:
                    return False
            with self.store.write() as db:
                row = self._claim(db)
            if row is None:
                return False
            claimed_id, lease = row["id"], row["sending_lease"]
            token = None
            try:
                config, token = self.connection()
                with self.store.write() as db:
                    latest = self.config(db)
                    if not latest["enabled"] or latest.get("revision", 0) != config.get("revision", 0):
                        raise DomainError("联动配置已改变，请重试当前记录", "configuration_changed", 409)
                    row = db.execute("""SELECT o.*,r.content AS receipt_content,r.revision AS receipt_revision
                        FROM collection_outbox o JOIN receipts r ON r.id=o.receipt_id WHERE o.id=? AND o.sending_lease=?""",
                                     (claimed_id, lease)).fetchone()
                    if row is None:
                        return True
                    content = json.loads(row["receipt_content"])
                    payload = json.loads(row["payload"]) if row["payload"] else None
                    if payload and not row["endpoint"]:
                        raise DomainError("历史通知缺少原联动地址，请先核对发送目标", "destination_unknown", 409)
                    if row["endpoint"] and row["endpoint"] != config["endpoint"] or payload and payload["device_id"] != config["device_id"]:
                        raise DomainError("该记录属于原联动地址或设备，请恢复原配置后处理", "destination_changed", 409)
                    if payload is None:
                        payload = self._submission_payload(db, row, content, config)
                        db.execute("UPDATE collection_outbox SET payload=?,endpoint=?,payload_receipt_revision=? WHERE id=?",
                                   (encoded(payload), config["endpoint"], row["receipt_revision"], row["id"]))
                    payload_revision = row["payload_receipt_revision"] if row["payload"] else row["receipt_revision"]
                path = "/v1/publication-events/" + urllib.parse.quote(row["id"], safe="")
                evidence = None
                if row["remote"]:
                    if row["receipt_revision"] > row["evidence_ack_revision"]:
                        evidence = {"schema_version": 1, "receipt_revision": row["receipt_revision"], "publication_ids": self._publication_ids(content)}
                        result = self._send(config["endpoint"], token, path + "/evidence", evidence)
                    else:
                        result = self._send(config["endpoint"], token, path)
                else:
                    result = self._send(config["endpoint"], token, "/v1/publication-events", payload)
                public = self._public_result(result, row["id"], token)
                confirmed = 0
                if evidence is not None:
                    accepted = result.get("accepted_receipt_revision")
                    if (not isinstance(accepted, int) or isinstance(accepted, bool) or accepted != row["receipt_revision"]
                            or public.get("evidence_revision", -1) < accepted
                            or public["evidence_revision"] == accepted and public["publication_ids"] != evidence["publication_ids"]):
                        raise DomainError("采集服务未确认本次回执链接修订", "bridge_response_invalid", 502)
                    confirmed = accepted
                elif not row["remote"]:
                    confirmed = payload_revision or 0
                with self.store.write() as db:
                    self._save_result(db, row, public, confirmed)
            except DomainError as exc:
                with self.store.write() as db:
                    self._save_failure(db, row, exc, token)
            return True
        finally:
            try:
                if claimed_id:
                    with self.store.write() as db:
                        db.execute("""UPDATE collection_outbox SET sending_pid=NULL,sending_started_us=NULL,
                            sending_at=NULL,sending_lease=NULL WHERE id=? AND sending_lease=?""", (claimed_id, lease))
            finally:
                self.lock.release()

    def _save_result(self, db, sent, public, confirmed):
        latest = db.execute("""SELECT o.*,r.revision AS receipt_revision FROM collection_outbox o
            JOIN receipts r ON r.id=o.receipt_id WHERE o.id=? AND o.sending_lease=?""",
                            (sent["id"], sent["sending_lease"])).fetchone()
        if latest is None:
            return
        if public.get("evidence_revision", 0) > latest["receipt_revision"]:
            raise DomainError("远端保存了更新的回执版本，请核对本机记录后重试", "evidence_ahead", 409)
        previous = json.loads(latest["remote"]) if latest["remote"] else None
        older = previous and (not sent["remote"] or public.get("evidence_revision", 0) < previous.get("evidence_revision", 0))
        state = latest["state"] if older else public["status"]
        if older:
            public = previous
        ack = max(latest["evidence_ack_revision"], confirmed)
        pending = latest["receipt_revision"] > ack
        if pending:
            state = "accepted"
        next_at = timestamp() if pending else (datetime.now(timezone.utc) + timedelta(seconds=30)).isoformat(timespec="seconds")
        db.execute("UPDATE collection_outbox SET state=?,remote=?,evidence_ack_revision=?,error=NULL,attempts=attempts+1,next_attempt_at=?,updated_at=? WHERE id=?",
                   (state, encoded(public), ack, next_at, timestamp(), sent["id"]))

    def _save_failure(self, db, sent, error, token):
        latest = db.execute("""SELECT o.*,r.revision AS receipt_revision FROM collection_outbox o
            JOIN receipts r ON r.id=o.receipt_id WHERE o.id=? AND o.sending_lease=?""",
                            (sent["id"], sent["sending_lease"])).fetchone()
        if latest is None:
            return
        # An older request cannot stop the new link saved while it was running.
        if "receipt_revision" in sent.keys() and latest["receipt_revision"] != sent["receipt_revision"]:
            db.execute("UPDATE collection_outbox SET state=?,error=NULL,next_attempt_at=?,attempts=attempts+1,updated_at=? WHERE id=?",
                       ("accepted" if latest["remote"] else "pending", timestamp(), timestamp(), sent["id"]))
            return
        if latest["evidence_ack_revision"] > sent["evidence_ack_revision"]:
            return
        terminal = error.code in {"binding_missing", "credential_missing"} or error.status in {401, 403, 404, 409, 422}
        state = latest["state"]
        if terminal:
            state = "needs_attention"
        elif state == "needs_attention" and latest["remote"]:
            # Keep the collection service's last response, and let the acknowledged event poll again after backoff.
            state = "accepted"
        delay = min(900, 15 * 2 ** min(latest["attempts"], 6))
        message = str(error).replace(token, "[已隐藏]") if token else str(error)
        db.execute("UPDATE collection_outbox SET state=?,error=?,attempts=attempts+1,next_attempt_at=?,updated_at=? WHERE id=?",
                   (state, message[:1000], (datetime.now(timezone.utc) + timedelta(seconds=delay)).isoformat(timespec="seconds"), timestamp(), sent["id"]))
