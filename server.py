import json
import logging
import mimetypes
import os
import re
import secrets
import shutil
import socket
import sqlite3
import sys
import threading
import time
from uuid import uuid4
from email import policy
from email.parser import BytesParser
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path, PurePosixPath, PureWindowsPath
from urllib.parse import parse_qs, unquote, urlsplit

from workbench.browser import BrowserManager
from workbench.media import IMAGE_EXTENSIONS, MAX_UPLOAD, MEDIA_MIME_TYPES, Media, safe_media_path, upload_reference
from workbench.store import DomainError, Store, public_login_activity, saved_login_activity
from workbench.account_login import AccountLoginManager
from workbench.account_avatar import avatar_bytes
from workbench import browser_driver, native_arrangements, trash_catalog
from workbench.import_progress import ImportProgressRegistry
from workbench.integration import parse_event_page
from workbench.publication import MUSIC_CATEGORIES, scheduling_window
from workbench.publication_queue import arrangement_restrictions, parse_query as parse_queue_query, require_rejection_target
from workbench.tabular import read_title_mapping
from workbench.version import VERSION


ROOT = Path(__file__).resolve().parent
HTTP_EXCEPTION_NAMES = frozenset({
    "DomainError", "ValueError", "KeyError", "TypeError", "UnicodeError", "UnicodeDecodeError",
    "UnicodeEncodeError", "JSONDecodeError", "RuntimeError", "OSError", "TimeoutError",
    "PermissionError", "FileNotFoundError", "OperationalError", "IntegrityError", "DatabaseError",
})
LEGACY_UPLOAD_SLOTS = threading.BoundedSemaphore(2)
if not getattr(sys, "frozen", False):
    _dependencies = ROOT / "output/publisher-deps"
    if _dependencies.is_dir() and any((_dependencies / name).is_dir() for name in browser_driver.SUPPORTED_DRIVERS):
        sys.path.insert(0, str(_dependencies))


class WorkbenchServer(ThreadingHTTPServer):
    daemon_threads = True
    allow_reuse_address = os.name != "nt"

    def server_bind(self):
        if os.name == "nt":
            self.socket.setsockopt(socket.SOL_SOCKET, socket.SO_EXCLUSIVEADDRUSE, 1)
        super().server_bind()

    def __init__(self, address, directory, *, credentials=None, bridge_transport=None, publisher_factory=None, capture_factory=None, login_probe_factory=None, start_workers=True, channels=None, native_handoff=False, native_host=False):
        super().__init__(address, Handler)
        try:
            self.store = Store(directory, credentials=credentials, bridge_transport=bridge_transport, channels=channels,
                               browser_available=True if publisher_factory is not None else None, native_handoff=native_handoff)
        except Exception:
            super().server_close()
            raise
        self.media = Media(directory, ROOT / "web")
        from workbench.thumbnails import Thumbnails
        self.thumbnails = Thumbnails(self.media.directory)
        self.browsers = BrowserManager(directory)
        self.account_logins = AccountLoginManager(self.store, self.browsers, probe_factory=login_probe_factory)
        self.workspace_token = secrets.token_urlsafe(32)
        self.import_progress = ImportProgressRegistry()
        self.native_host = native_host
        # Standalone fixtures can drive the store directly. The launcher sets
        # the actual desktop dispatch policy before publishing the instance.
        self.dispatch_mode = "ready"
        self.instance_id = uuid4().hex
        self._watch_lock = threading.Lock()
        self._watch_db = sqlite3.connect(self.store.path.resolve().as_uri() + "?mode=ro", uri=True, check_same_thread=False)
        from workbench.execution import ExecutionWorker
        self.worker = ExecutionWorker(self.store, self.browsers, publisher_factory=publisher_factory)
        from workbench.evidence_worker import EvidenceWorker
        self.evidence_worker = EvidenceWorker(self.store, self.browsers, self.media, capture_factory=capture_factory, enabled=publisher_factory is None or capture_factory is not None)
        if start_workers:
            self.start_background_workers()

    def start_background_workers(self):
        self.store.deletions.start(self.browsers)
        self.account_logins.start()
        self.worker.start()
        self.evidence_worker.start()

    def server_close(self):
        if hasattr(self, "store"):
            self.store.deletions.stop()
        if hasattr(self, "account_logins"):
            self.account_logins.stop()
        if hasattr(self, "evidence_worker"):
            self.evidence_worker.stop()
        if hasattr(self, "worker"):
            self.worker.stop()
        if hasattr(self, "_watch_db"):
            with self._watch_lock:
                self._watch_db.close()
        super().server_close()

    def state_cursor(self):
        with self._watch_lock:
            # data_version is comparable only on the same open connection.
            version = self._watch_db.execute("PRAGMA data_version").fetchone()[0]
        return f"{self.instance_id}-{version}"

    def _account_window(self, account_id, browser_login):
        if not browser_login:
            return False, None
        try:
            return self.browsers.is_running(account_id), None
        except (OSError, ValueError):
            return False, "无法核对该账号的 Chrome 窗口，请检查原登录档案后刷新。"

    def updates(self, cursor):
        current = self.state_cursor()
        if current != cursor:
            return {"changed": True}
        with self.store.connect() as db:
            accounts = list(db.execute("""SELECT a.id,a.platform_id,a.login_observation,l.content AS identity
                FROM accounts a LEFT JOIN account_links l ON l.account_id=a.id WHERE a.trashed_at IS NULL"""))
        windows, activity = {}, {}
        for row in accounts:
            account_id = row["id"]
            browser_login = bool(getattr(self.store.channels.find(row["platform_id"]), "browser_login", False))
            windows[account_id], _ = self._account_window(account_id, browser_login)
            identity = json.loads(row["identity"]) if row["identity"] else {}
            baseline = public_login_activity(saved_login_activity(row["login_observation"], identity),
                                             "unknown" if browser_login else "not_applicable")
            activity[account_id] = self.account_logins.activity_for(account_id, identity, baseline, windows[account_id])
        return {"changed": False, "execution_monitor": self.worker.monitor.state(),
                "executor_error": self.worker.last_error, "capture_error": self.evidence_worker.last_error,
                "notification_error": self.worker.notification_error,
                "cleanup_error": self.store.deletions.last_error,
                "platform_scheduling": scheduling_window(self.store.clock()),
                "windows": windows, "account_activity": activity}

    def require_executor(self):
        self.require_dispatch()
        from workbench.execution import dependency_status
        if self.worker.factory is None and not self.store.channels.runnable(dependency_status()["available"]):
            raise DomainError("自动投稿组件尚不可用，请使用包含组件的安装版", "executor_unavailable", 409)

    def require_dispatch(self):
        if self.dispatch_mode != "ready":
            message = "隔离验收模式下不可启动投稿执行。" if self.dispatch_mode == "isolated" else "投稿执行器正在启动，请稍后再试。"
            raise DomainError(message, "dispatch_unavailable", 409)

    def runtime_settings(self):
        with self.store.connect() as db:
            options = json.loads(db.execute("SELECT content FROM execution_settings WHERE id=1").fetchone()[0])
            collection = self.store.integration.config(db)
            counts = dict(db.execute("SELECT state,COUNT(*) FROM collection_outbox GROUP BY state"))
        return {"dispatch_mode": self.dispatch_mode, "dispatch_enabled": options["enabled"],
                "post_delay_enabled": options["post_delay_enabled"],
                "post_delay_min_seconds": options["post_delay_min_seconds"], "post_delay_max_seconds": options["post_delay_max_seconds"],
                "preview_enabled": options["preview_enabled"], "execution_error": self.worker.last_error,
                "capture_error": self.evidence_worker.last_error, "collection_error": self.worker.notification_error,
                "collection": {"endpoint": collection["endpoint"], "device_id": collection["device_id"],
                               "enabled": collection["enabled"], "credential_saved": collection["credential_saved"],
                               "checked_at": collection.get("checked_at"), "revision": collection.get("revision", 0),
                               "account_count": len(collection.get("accounts", [])), "counts": counts}}

    def state(self, resource=None, item_id=None):
        cursor = self.state_cursor() if not resource else None
        state = self.store.state(resource, item_id) if resource else self.store.state()
        for account in state["accounts"] if resource in (None, "accounts") else ():
            account["browser_open"], window_error = self._account_window(
                account["id"], account.get("capabilities", {}).get("browser_login", True))
            account["browser_status_error"] = window_error
            baseline = {key: account[key] for key in ("login_status", "login_verified_at", "last_verified_login_status")}
            account.update(self.account_logins.activity_for(account["id"], account["identity"], baseline, account["browser_open"]))
            if window_error or account["browser_open"]:
                account["trash_block_reason"] = window_error or "请先保存手工编辑的内容，并关闭这个账号的 Chrome 窗口，再回收账号。"
                if "trash" in account["allowed_actions"]:
                    account["allowed_actions"].remove("trash")
        for receipt in state["receipts"] + state["trash"]["receipts"]:
            evidence = self.media.preview_export({**state, "receipts": [receipt]}, [receipt["id"]])
            receipt["missing"] = evidence["missing"]
            receipt["pending"] = evidence.get("pending", [])
            receipt["submission_complete"] = receipt.get("status") in {"submitted", "reviewing", "public", "rejected", "unavailable"}
            receipt["receipt_complete"] = receipt["submission_complete"]
            receipt["evidence_complete"] = not receipt["missing"] and not receipt["pending"]
            receipt["delivery_ready"] = receipt["submission_complete"]
            receipt["delivery_source"] = "manual" if receipt.get("source") == "manual" else receipt.get("source", "unknown")
        if resource is not None:
            return state
        state["state_cursor"] = cursor
        state["browser_available"] = bool(self.browsers.executable())
        if self.worker.factory is not None:
            state["executor"]["available"] = True
        state["executor"]["last_error"] = self.worker.last_error
        state["execution_monitor"] = self.worker.monitor.state()
        state["capture_error"] = self.evidence_worker.last_error
        state["notification_error"] = self.worker.notification_error
        state["cleanup_error"] = self.store.deletions.last_error
        state["version"] = VERSION
        state["account_logins"] = self.account_logins.state()
        return state


class Handler(BaseHTTPRequestHandler):
    server_version = "XuZuo/0.1"

    def handle_one_request(self):
        self._failure_operation = "request"
        super().handle_one_request()

    def log_message(self, format, *args):
        pass

    def _log_failure(self, status, failure=None):
        if not 400 <= status <= 599:
            return
        if isinstance(failure, DomainError):
            category = "domain"
        elif isinstance(failure, (ValueError, UnicodeError, KeyError, TypeError)):
            category = "invalid_request"
        elif failure is not None:
            category = "unexpected_exception"
        else:
            category = "http_error"
        exception = "none"
        if failure is not None:
            name = type(failure).__name__
            exception = name if name in HTTP_EXCEPTION_NAMES else "Exception"
        method = getattr(self, "command", None)
        if method not in {"GET", "POST", "PATCH", "HEAD", "OPTIONS"}:
            method = "OTHER"
        # Paths, exception messages and DomainError fields can contain user input.
        # Only fixed operation labels and bounded failure metadata enter the log.
        logging.getLogger("xuzuo.launcher.http").warning(
            "HTTP request failed status=%d method=%s operation=%s category=%s exception=%s",
            status, method, getattr(self, "_failure_operation", "request"), category, exception)

    def send_error(self, code, message=None, explain=None):
        self._log_failure(code)
        super().send_error(code, message, explain)

    def reply(self, status, body, content_type="application/json; charset=utf-8", headers=None, *, failure=None):
        if isinstance(body, dict):
            body = json.dumps(body, ensure_ascii=False).encode("utf-8")
        self._log_failure(status, failure)
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        streaming = hasattr(body, "read")
        self.send_header("Content-Length", str(os.fstat(body.fileno()).st_size if streaming else len(body)))
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Referrer-Policy", "same-origin")
        self.send_header("Cache-Control", "no-store")
        self.send_header("Content-Security-Policy", "default-src 'self'; img-src 'self' blob: data:; media-src 'self' blob:; style-src 'self'; script-src 'self'; object-src 'none'; frame-ancestors 'none'")
        for key, value in (headers or {}).items():
            self.send_header(key, value)
        self.end_headers()
        if streaming:
            shutil.copyfileobj(body, self.wfile, length=256 * 1024)
        else:
            self.wfile.write(body)

    def local_request(self):
        allowed = {f"127.0.0.1:{self.server.server_port}", f"localhost:{self.server.server_port}"}
        if self.headers.get("Host") not in allowed:
            raise ValueError("请通过本机工作台地址访问")
        origin = self.headers.get("Origin")
        if origin and origin not in {"http://" + host for host in allowed}:
            raise ValueError("请求来源与本机工作台不一致")
        if self.headers.get("Sec-Fetch-Site") == "cross-site":
            raise ValueError("请通过本机工作台打开资源")
        expected = self.headers.get("X-Workspace-Instance")
        if expected is not None and expected != self.server.instance_id:
            raise DomainError("工作区实例已变更，请重新打开工作台", "workspace_instance_changed", 409)

    def read_body(self, *, allow_empty=False):
        body = getattr(self, "_request_body", None)
        if body is None:
            lengths = self.headers.get_all("Content-Length", [])
            if self.headers.get("Transfer-Encoding") is not None or len(lengths) > 1:
                raise ValueError("请求体传输格式有误，请使用明确的内容长度")
            length = int(lengths[0]) if lengths else 0
            if length < 0 or length > MAX_UPLOAD + 1024 * 1024:
                raise ValueError("每次上传请控制在 250 MB 以内")
            body = self.rfile.read(length)
            if len(body) != length:
                raise ValueError("请求内容尚未接收完整，请重新操作")
            self._request_body = body
        if not body and not allow_empty:
            raise ValueError("每次上传请控制在 250 MB 以内")
        return body

    def read_json(self):
        if "application/json" not in self.headers.get("Content-Type", ""):
            raise ValueError("请求格式需要为 JSON")
        value = json.loads(self.read_body())
        if not isinstance(value, dict):
            raise ValueError("请求数据格式有误")
        return value

    def uploads(self, *, origins=None):
        content_type = self.headers.get("Content-Type", "")
        if not content_type.startswith("multipart/form-data;") or "boundary=" not in content_type:
            raise ValueError("请重新选择上传文件")
        if not getattr(self, "_upload_slot", False):
            if not LEGACY_UPLOAD_SLOTS.acquire(timeout=2):
                raise DomainError("同时进行的上传较多，请稍后重试", "upload_busy", 429)
            self._upload_slot = True
        message = BytesParser(policy=policy.default).parsebytes(
            f"Content-Type: {content_type}\r\nMIME-Version: 1.0\r\n\r\n".encode() + self.read_body())
        uploads = []
        for part in message.iter_parts():
            name = part.get_filename()
            if not name:
                continue
            uploads.append((name, part.get_payload(decode=True)))
            if origins is not None:
                origin = unquote(str(part.get("X-Source-Path", ""))).replace("\\", "/")
                path = PureWindowsPath(origin)
                if origin and (not (path.is_absolute() or PurePosixPath(origin).is_absolute())
                               or path.name.casefold() != PureWindowsPath(name).name.casefold()
                               or len(origin) > 32767 or any(ord(ch) < 32 for ch in origin) or ".." in path.parts):
                    raise DomainError("素材来源路径无效，请重新选择文件")
                origins.append(origin)
        if len(uploads) > 500 or any(not isinstance(body, bytes) for _, body in uploads):
            raise DomainError("每批最多 500 个普通文件")
        if sum(len(body) for _, body in uploads) > MAX_UPLOAD:
            raise DomainError("每批文件总大小请控制在 250 MB 以内")
        return uploads

    def finish(self):
        try:
            super().finish()
        finally:
            if getattr(self, "_upload_slot", False):
                self._upload_slot = False
                LEGACY_UPLOAD_SLOTS.release()

    def do_GET(self):
        try:
            self.local_request()
            path = unquote(urlsplit(self.path).path)
            if path != "/api/health" and not secrets.compare_digest(
                    self.headers.get("X-Workspace-Token", ""), self.server.workspace_token):
                return self.reply(403, {"error": "工作台连接已更新，请刷新后读取"})
            if path == "/api/v2/imports/local/progress":
                key = parse_qs(urlsplit(self.path).query).get("key", [""])[0]
                if not re.fullmatch(r"[A-Za-z0-9_-]{1,160}", key):
                    raise ValueError("导入标识无效")
                snapshot = self.server.import_progress.snapshot(key)
                return self.reply(200, {"active": snapshot is not None, **(snapshot or {})},
                                  headers={"Cache-Control": "no-store"})
            if path == "/api/v4/music-categories":
                return self.reply(200, {"categories": list(MUSIC_CATEGORIES)}, headers={"Cache-Control": "no-store"})
            if path == "/api/health":
                return self.reply(200, {"service": "XuzuoStudio", "version": VERSION,
                                        "instance_id": self.server.instance_id, "driver": browser_driver.describe()},
                                  headers={"Cache-Control": "no-store"})
            if path == "/api/v4/workspace":
                return self.reply(200, {"service": "XuzuoStudio", "version": VERSION,
                                        "instance_id": self.server.instance_id},
                                  headers={"Cache-Control": "no-store"})
            if path == "/api/v4/overview":
                cursor = self.server.state_cursor()
                return self.reply(200, {"cursor": cursor, **self.server.store.overview_counts()})
            if path == "/api/v4/onboarding":
                return self.reply(200, {**self.server.store.onboarding_progress(),
                                        "chrome_installed": bool(self.server.browsers.executable())},
                                  headers={"Cache-Control": "no-store"})
            if path == "/api/v4/workspace-changes":
                return self.reply(200, {"cursor": self.server.state_cursor(), "dispatch_mode": self.server.dispatch_mode},
                                  headers={"Cache-Control": "no-store"})
            if path == "/api/v4/runtime-settings":
                return self.reply(200, self.server.runtime_settings(), headers={"Cache-Control": "no-store"})
            if path == "/api/v4/storage-retention":
                return self.reply(200, self.server.store.deletions.retention_settings(), headers={"Cache-Control": "no-store"})
            collection_account = re.fullmatch(r"/api/v4/accounts/([a-f0-9]{32})/collection", path)
            if path == "/api/v4/collection" or collection_account:
                store = self.server.store
                with store.connect() as db:
                    db.execute("BEGIN")
                    if collection_account:
                        result = store.integration.account_binding(db, collection_account[1])
                    else:
                        page = parse_event_page(parse_qs(urlsplit(self.path).query, keep_blank_values=True))
                        result = store.integration.event_page(db, **page)
                return self.reply(200, result, headers={"Cache-Control": "no-store"})
            if path == "/api/v4/execution-monitor":
                if not secrets.compare_digest(self.headers.get("X-Workspace-Token", ""), self.server.workspace_token):
                    return self.reply(403, {"error": "工作台连接已更新，请刷新后读取执行进度"})
                monitor = self.server.worker.monitor.state()
                fields = ("status", "task_id", "attempt_id", "phase", "progress", "preview_enabled",
                          "preview_available", "preview_revision", "preview_error")
                return self.reply(200, {key: monitor[key] for key in fields},
                                  headers={"Cache-Control": "no-store, private"})
            if path == "/api/v4/publication-window":
                return self.reply(200, scheduling_window(self.server.store.clock()))
            if path == "/api/v4/native-arrangements/pending":
                with self.server.store.connect() as db:
                    return self.reply(200, native_arrangements.pending(db), headers={"Cache-Control": "no-store"})
            if path == "/api/v4/native-arrangements/restrictions":
                query = parse_qs(urlsplit(self.path).query, keep_blank_values=True)
                with self.server.store.connect() as db:
                    db.execute("BEGIN")
                    return self.reply(200, arrangement_restrictions(db, query.get("work_id", [])),
                                      headers={"Cache-Control": "no-store"})
            if path == "/api/v4/trash":
                with self.server.store.connect() as db:
                    db.execute("BEGIN")
                    records = trash_catalog.read(self.server.store, db)
                return self.reply(200, records)
            if path == "/api/state":
                return self.reply(200, self.server.state())
            if path == "/api/v3/updates":
                cursor = parse_qs(urlsplit(self.path).query).get("cursor", [""])[0]
                return self.reply(200, self.server.updates(cursor))
            if path == "/api/v4/publication-queue":
                section, options = parse_queue_query(parse_qs(urlsplit(self.path).query, keep_blank_values=True))
                cursor = self.server.state_cursor()
                return self.reply(200, {"cursor": cursor, **self.server.store.publication_queue(section, **options)})
            if path == "/api/v2/library-folders":
                store = self.server.store
                with store.connect() as db:
                    db.execute("BEGIN")
                    tree = store.library.state(db)
                return self.reply(200, {"items": tree["folders"], "revision": tree["revision"]})
            thumb = re.fullmatch(r"/api/v3/thumbnails/([a-f0-9]{32}\.[a-z0-9]+)", path)
            if thumb:
                name = thumb.group(1)
                if Path(name).suffix in MEDIA_MIME_TYPES:
                    return self.reply(200, self.server.thumbnails.read(name), "image/png")
            batch = re.fullmatch(r"/api/v3/publication-batches/([a-f0-9]{32})", path)
            if batch:
                return self.reply(200, self.server.store.batch_progress(batch.group(1)))
            if path == "/api/v2/execution/preview":
                if not secrets.compare_digest(self.headers.get("X-Workspace-Token", ""), self.server.workspace_token):
                    return self.reply(403, {"error": "工作台连接已更新，请刷新后读取预览"})
                query = parse_qs(urlsplit(self.path).query)
                attempt_id = query.get("attempt_id", [""])[0]
                revision = query.get("revision", [None])[0]
                if not re.fullmatch(r"[a-f0-9]{32}", attempt_id):
                    raise DomainError("预览执行标识无效", field="attempt_id")
                if revision is not None:
                    if not re.fullmatch(r"[0-9]{1,10}", revision):
                        raise DomainError("预览修订号无效", field="revision")
                    revision = int(revision)
                frame = self.server.worker.monitor.frame(attempt_id, revision)
                return self.reply(200, frame, "image/jpeg", {"Cache-Control": "no-store, private"})
            if path == "/api/v2/account-logins":
                return self.reply(200, {"items": self.server.account_logins.state(),
                                        "chrome_installed": bool(self.server.browsers.executable())},
                                  headers={"Cache-Control": "no-store"})
            login = re.fullmatch(r"/api/v2/account-logins/([a-f0-9]{32})", path)
            if login:
                return self.reply(200, self.server.account_logins.get(login.group(1)))
            avatar = re.fullmatch(r"/api/v2/accounts/([a-f0-9]{32})/avatar", path)
            if avatar:
                body, content_type = avatar_bytes(self.server.store, avatar.group(1))
                return self.reply(200, body, content_type, {"Cache-Control": "no-store, private"})
            preview = re.fullmatch(r"/api/(?:v2/)?imports/([a-f0-9]{32})/files/([a-f0-9]{32})", path)
            if preview:
                body, content_type = self.server.media.read_preview_file(*preview.groups())
                return self.reply(200, body, content_type)
            if path.startswith("/api/v2/"):
                match = re.fullmatch(r"/api/v2/(accounts|works|publication-plans|receipts|library-folders)(?:/([a-f0-9]{32}))?", path)
                if match:
                    resource, item_id = match.groups()
                    key = {"works": "drafts", "publication-plans": "tasks", "library-folders": "folders"}.get(resource, resource)
                    state = self.server.state(key, item_id)
                    active = state["library"]["folders"] if key == "folders" else state[key]
                    if item_id:
                        record = next((item for item in active + state["trash"][key] if item["id"] == item_id), None)
                        if record is None:
                            raise DomainError("记录不存在", "not_found", 404)
                        return self.reply(200, record)
                    return self.reply(200, {"items": active})
            if path == "/api/receipts/export":
                state = self.server.store.state("receipts")
                if not state["receipts"]:
                    raise ValueError("登记第一份发布回执后即可导出")
                with self.server.media.receipt_archive(state) as stream:
                    return self.reply(200, stream, "application/zip",
                                      {"Content-Disposition": 'attachment; filename="publishing-receipts.zip"'})
            if path.startswith("/api/"):
                return self.reply(404, {"error": "接口不存在"})
            if not path.startswith("/media/"):
                return self.reply(404, {"error": "文件不存在"})
            if not re.fullmatch(r"/media/[a-f0-9]{32}\.[a-z0-9]+", path):
                raise ValueError("素材路径有误")
            media = self.server.media.directory
            target = safe_media_path(media / Path(path).name, media.parent)
            if not target.is_file():
                return self.reply(404, {"error": "文件不存在"})
            content_type = MEDIA_MIME_TYPES.get(target.suffix.lower()) or mimetypes.guess_type(str(target))[0] or "application/octet-stream"
            with target.open("rb") as stream:
                return self.reply(200, stream, content_type)
        except DomainError as exc:
            error = {"error": str(exc), "code": exc.code, "field": exc.field}
            if exc.details:
                error["details"] = exc.details
            self.reply(exc.status, error, failure=exc)
        except (ValueError, UnicodeError) as exc:
            self.reply(400, {"error": str(exc)}, failure=exc)
        except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError):
            pass
        except Exception as exc:
            self.reply(500, {"error": "读取暂时失败，请重试；已保存的数据未被清空"}, failure=exc)

    def do_POST(self):
        self._request_body = None
        try:
            self.local_request()
            if not secrets.compare_digest(self.headers.get("X-Workspace-Token", ""), self.server.workspace_token):
                return self.reply(403, {"error": "工作台连接已更新，请刷新页面"})
            # Receive the complete bounded body before a route can mutate or
            # reply. JSON and multipart parsing reuse these same bytes.
            self.read_body(allow_empty=True)
            path = urlsplit(self.path).path
            store = self.server.store
            if path.startswith(("/api/v2/", "/api/v3/", "/api/v4/", "/api/imports/")):
                return self.handle_management(path)
            match = re.fullmatch(r"/api/(drafts|tasks|accounts)/([a-f0-9]{32})(?:/(queue|open))?", path)
            result = {"ok": True}
            if path == "/api/import":
                with self.server.media.transaction():
                    contents = self.server.media.import_files(self.uploads())
                    store.add_drafts(contents)
                result["count"] = len(contents)
            elif path == "/api/examples":
                store.clear_examples()
                store.add_drafts(self.server.media.examples())
            elif path == "/api/examples/clear":
                store.clear_examples()
            elif path == "/api/accounts":
                result["id"] = store.add_account(self.read_json())
            elif path == "/api/settings":
                store.save_settings(self.read_json())
            elif path == "/api/tasks/schedule":
                result["count"] = store.schedule()
            elif path == "/api/receipts":
                data = self.read_json()
                result.update(store.save_receipt(data, require_existing=self.server.native_host))
            elif path == "/api/receipts/upload":
                uploads = self.uploads()
                task_id = self.headers.get("X-Task-Id", "")
                receipt = store.receipt_by_task(task_id)
                if not uploads or any(Path(name).suffix.lower() not in IMAGE_EXTENSIONS for name, _ in uploads):
                    raise ValueError("截图请上传 JPG、PNG 或其他支持的图片")
                with self.server.media.transaction():
                    added = [self.server.media.save(name, body) for name, body in uploads]
                    result.update(store.receipt_attachments(receipt["id"], {"expected_attachments_revision": receipt["attachments_revision"]}, added))
            elif match:
                group, item_id, action = match.groups()
                if group == "accounts" and action == "open":
                    store.require_browser_account(item_id)
                    result["message"] = self.server.browsers.open(item_id, validate=lambda: store.get_account(item_id))
                elif group == "drafts" and action == "queue":
                    result["id"] = store.queue(item_id)
                elif group == "drafts" and action is None:
                    data = self.read_json()
                    if data.get("delete"):
                        store.delete_draft(item_id)
                    else:
                        store.update_draft(item_id, data)
                elif group == "tasks" and action is None:
                    status = self.read_json().get("status")
                    if status == "ready":
                        self.server.require_dispatch()
                    store.update_task(item_id, status)
                else:
                    return self.reply(404, {"error": "操作不存在"})
            else:
                return self.reply(404, {"error": "接口不存在"})
            self.reply(200, result)
        except DomainError as exc:
            error = {"error": str(exc), "code": exc.code, "field": exc.field}
            if exc.details:
                error["details"] = exc.details
            self.reply(exc.status, error, failure=exc)
        except (ValueError, UnicodeError, KeyError, TypeError) as exc:
            self.reply(400, {"error": str(exc) or "数据格式有误，请检查后重试"}, failure=exc)
        except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError):
            pass
        except Exception as exc:
            self.reply(500, {"error": "操作暂时失败，已保存的数据可刷新后查看"}, failure=exc)

    def do_PATCH(self):
        self.do_POST()

    def handle_management(self, path):
        store, media = self.server.store, self.server.media
        result = {"ok": True}
        if path == "/api/v4/storage-retention":
            if self.command != "PATCH":
                return self.reply(405, {"error": "请通过 PATCH 保存保留设置"}, headers={"Allow": "GET, PATCH"})
            return self.reply(200, store.deletions.update_retention_settings(self.read_json()), headers={"Cache-Control": "no-store"})
        if path == "/api/v4/native-arrangements":
            self.server.require_dispatch()
            data = self.read_json()
            with store.write() as db:
                saved = native_arrangements.remember(db, data)
            return self.reply(200, saved)
        acknowledged = re.fullmatch(r"/api/v4/native-arrangements/([a-f0-9]{32})/acknowledge", path)
        if acknowledged:
            self.read_json()
            with store.write() as db:
                saved = native_arrangements.acknowledge(db, acknowledged[1])
            return self.reply(200, saved)
        if path == "/api/v4/publication-queue/remove":
            return self.reply(200, {"ok": True, **store.remove_queue_entries(self.read_json())})
        if path == "/api/v4/publication-queue/cancel":
            return self.reply(200, {"ok": True, **store.cancel_queue_entries(self.read_json())})
        queue_action = re.fullmatch(r"/api/v4/publication-queue/([a-f0-9]{32})/(begin-edit|save-edit|confirm-received)", path)
        if queue_action:
            task_id, action = queue_action.groups()
            return self.reply(200, {"ok": True, **store.act_on_queue_entry(task_id, action, self.read_json())})
        if path == "/api/v2/purge-cleanup/retry":
            data = self.read_json()
            return self.reply(200, {"ok": True, **store.deletions.retry(data.get("deletion_id"), browsers=self.server.browsers)})
        if path == "/api/v2/trash/restore":
            return self.reply(200, {**result, **store.restore_selection(self.read_json())})
        if path == "/api/v2/trash/purge-preview":
            return self.reply(200, {**result, **store.deletions.preview_selection(self.read_json(), browsers=self.server.browsers)})
        if path == "/api/v2/trash/purge":
            return self.reply(200, {**result, **store.deletions.purge_selection(self.read_json(), browsers=self.server.browsers)})
        purge = re.fullmatch(r"/api/v2/(accounts|works|publication-plans|receipts|library-folders)/([a-f0-9]{32})/(purge-preview|purge)", path)
        if purge:
            resource, item_id, action = purge.groups()
            data = self.read_json()
            if action == "purge-preview":
                result.update(store.deletions.preview(resource, item_id, browsers=self.server.browsers))
            else:
                result.update(store.deletions.purge(resource, item_id, data, browsers=self.server.browsers))
            return self.reply(200, result)
        close_browser = re.fullmatch(r"/api/v2/accounts/([a-f0-9]{32})/close-browser", path)
        if close_browser:
            self.read_json()
            return self.reply(200, {"ok": True, **store.deletions.close_browser(close_browser.group(1), self.server.browsers)})
        if path == "/api/v2/account-logins":
            data = self.read_json()
            adapter = store.channels.require(data.get("platform_id", "douyin"))
            if adapter.account_setup != "douyin_login" or adapter.platform_id != "douyin":
                raise DomainError("这个渠道使用自己的账号授权方式", "browser_unavailable", 409)
            return self.reply(200, self.server.account_logins.create(data))
        login = re.fullmatch(r"/api/v2/account-logins/([a-f0-9]{32})/(retry|cancel)", path)
        if login:
            self.read_json()
            session_id, action = login.groups()
            operation = self.server.account_logins.retry if action == "retry" else self.server.account_logins.cancel
            return self.reply(200, operation(session_id))
        if path == "/api/v2/executor":
            data = self.read_json()
            if self.server.native_host and data.get("enabled") is True:
                raise DomainError("请在发布队列选择要继续的任务", "queue_selection_required", 409, field="enabled")
            if data.get("enabled"):
                self.server.require_executor()
            config = store.configure_execution(data)
            self.server.worker.monitor.set_enabled(config["preview_enabled"])
            return self.reply(200, {"ok": True, **config})
        if path == "/api/v2/integration/config":
            return self.reply(200, {"ok": True, **store.integration.configure(self.read_json())})
        if path == "/api/v2/integration/accounts":
            self.read_json()
            return self.reply(200, {"ok": True, **store.integration.refresh_accounts()})
        retry = re.fullmatch(r"/api/v2/integration/events/([a-f0-9-]+)/retry", path)
        if retry:
            self.read_json()
            return self.reply(200, {"ok": True, **store.integration.retry(retry.group(1))})
        if path in {"/api/v2/publication-batches", "/api/v3/publication-batches"}:
            data = self.read_json()
            if path.startswith("/api/v3/"):
                if set(data) - {"targets", "operation_id", "idempotency_key", "expected_targets", "chunk_offset", "start"}:
                    raise DomainError("发布安排含有当前版本无法识别的选项，请重新确认", "unknown_batch_option", field="targets")
                data.setdefault("start", False)
                if "targets" not in data:
                    raise DomainError("请为本批选择作品与渠道账号", field="targets")
            if data.get("start", "items" in data):
                # Strict batches can contain unavailable channels and report
                # them per target. Hosting mode applies to the whole request.
                if path.startswith("/api/v2/"):
                    self.server.require_executor()
                else:
                    self.server.require_dispatch()
            return self.reply(200, {"ok": True, **store.create_batch(data, strict_targets=path.startswith("/api/v3/"))})
        if path == "/api/v2/imports/local/cancel":
            self._failure_operation = "import_preview"
            data = self.read_json()
            key = data.get("key")
            if not isinstance(key, str) or not re.fullmatch(r"[A-Za-z0-9_-]{1,160}", key):
                raise DomainError("导入标识无效", field="key")
            return self.reply(200, {"ok": True, "cancelled": self.server.import_progress.cancel(key)})
        if path == "/api/v2/imports/local":
            self._failure_operation = "import_preview"
            started = time.monotonic()
            data = self.read_json()
            files = data.get("files")
            if not isinstance(files, list) or not files:
                raise DomainError("请选择要导入的素材", "import_files_invalid")
            uploads, origins = [], []
            total_bytes = 0
            for entry in files:
                name = entry.get("name") if isinstance(entry, dict) else None
                source = entry.get("path") if isinstance(entry, dict) else None
                if not isinstance(name, str) or not name or not isinstance(source, str) or not source:
                    raise DomainError("导入文件格式有误，请重新选择素材", "import_files_invalid")
                candidate = Path(source)
                try:
                    resolved = candidate.resolve(strict=True)
                except (OSError, ValueError):
                    raise DomainError("所选素材不存在或无法读取，请重新选择", "import_source_missing", 409) from None
                if not candidate.is_absolute() or candidate.is_symlink() or not resolved.is_file():
                    raise DomainError("所选素材不是可读取的本机文件", "import_source_invalid", 409)
                total_bytes += resolved.stat().st_size
                uploads.append((name, str(resolved)))
                origins.append(str(candidate).replace("\\", "/"))
            key = self.headers.get("X-Import-Key")
            if key is not None and not re.fullmatch(r"[A-Za-z0-9_-]{1,160}", key):
                raise DomainError("导入请求标识无效", field="import_key")
            try:
                progress = self.server.import_progress
                if key is not None:
                    progress.begin(key, len(uploads), total_bytes)
                def stage():
                    return media.preview_import(
                        uploads, grouping="file", origins=origins,
                        resolve_folders=store.preview_import_roots, bounded=False,
                        progress=(lambda files=0, count=0: progress.advance(key, files, count)) if key else None,
                        should_cancel=(lambda: progress.cancelled(key)) if key else None)
                result = store.create_import_preview(uploads, key, stage, media.discard_import, origins=origins)
                try:
                    preview = media.get_preview(result["id"])
                except ValueError:
                    raise DomainError("这次导入已结束或过期，请重新选择素材", "import_closed", 409) from None
                logging.getLogger("xuzuo.launcher.http").info(
                    "Local import preview ready files=%d bytes=%d duration_ms=%d",
                    len(uploads), total_bytes, int((time.monotonic() - started) * 1000))
                return self.reply(200, preview)
            finally:
                if key is not None:
                    self.server.import_progress.finish(key)
        if path in {"/api/v2/imports", "/api/imports/preview"}:
            self._failure_operation = "import_preview"
            origins = []
            uploads = self.uploads(origins=origins)
            key = self.headers.get("X-Import-Key")
            if key is not None and not re.fullmatch(r"[A-Za-z0-9_-]{1,160}", key):
                raise DomainError("导入请求标识无效", field="import_key")
            def stage():
                return media.preview_import(uploads, grouping="file", origins=origins, resolve_folders=store.preview_import_roots)
            result = store.create_import_preview(uploads, key, stage, media.discard_import, origins=origins)
            try:
                preview = media.get_preview(result["id"])
            except ValueError:
                raise DomainError("这次导入已结束或过期，请重新选择素材", "import_closed", 409) from None
            return self.reply(200, preview)
        if path == "/api/v2/library/organize":
            return self.reply(200, store.library.command(self.read_json()))
        match = re.fullmatch(r"/api/(?:v2/)?imports/([a-f0-9]{32})/(commit|discard)", path)
        if match:
            preview_id, action = match.groups()
            self._failure_operation = "import_discard" if action == "discard" else "import_commit"
            data = self.read_json()
            if action == "discard":
                media.discard_import(preview_id)
            else:
                started = time.monotonic()
                with media.transaction():
                    groups = data.get("groups")
                    destination = {"folder_id": data["folder_id"]} if "folder_id" in data else {}
                    result.update(store.commit_import(preview_id, groups, None, data.get("categories"),
                                                      media=media, choices=data.get("choices"), **destination))
                logging.getLogger("xuzuo.launcher.http").info(
                    "Import commit created=%s duration_ms=%d",
                    result.get("created"), int((time.monotonic() - started) * 1000))
            return self.reply(200, result)
        if path in {"/api/v2/title-mappings", "/api/v2/tabular"}:
            uploads = self.uploads()
            if len(uploads) != 1:
                raise DomainError("请选择一份 CSV 或 Excel 文件")
            return self.reply(200, {"rows": read_title_mapping(*uploads[0])})
        if path == "/api/v2/media":
            origins = []
            uploads = self.uploads(origins=origins)
            if not uploads or len(uploads) > 500:
                raise DomainError("每批请选择 1 至 500 个素材")
            with media.transaction():
                assets = [media.save(name, body) for name, body in uploads]
                for asset, origin, (name, _) in zip(assets, origins, uploads):
                    if origin:
                        asset["local_source_path"] = origin
                        asset["source_reference"] = str(upload_reference(name, origin))
                store.register_assets(assets)
            return self.reply(200, {"ok": True, "assets": assets})
        if path == "/api/v2/accounts":
            return self.reply(200, {"ok": True, "id": store.add_account(self.read_json())})
        if path == "/api/v2/works":
            return self.reply(200, {"ok": True, **store.create_work(self.read_json())})
        if path == "/api/v3/works/trash":
            return self.reply(200, {"ok": True, **store.trash_works(self.read_json())})
        if path == "/api/v3/receipts/trash":
            return self.reply(200, {"ok": True, **store.trash_receipts(self.read_json())})
        if path == "/api/v2/works/merge":
            return self.reply(200, {"ok": True, **store.merge_works(self.read_json())})
        if path == "/api/v2/works/batch-preview":
            return self.reply(200, {"ok": True, **store.batch_preview(self.read_json())})
        if path == "/api/v2/works/batch-apply":
            return self.reply(200, {"ok": True, **store.batch_apply(self.read_json())})
        if path == "/api/v2/publication-plans":
            return self.reply(200, {"ok": True, **store.create_plan(self.read_json())})
        batch_action = re.fullmatch(r"/api/v2/publication-plans/batch/(start|clear-schedule)", path)
        if batch_action:
            data = self.read_json()
            if batch_action.group(1) == "start":
                self.server.require_executor()
            return self.reply(200, {"ok": True, **store.batch_plan_action(batch_action.group(1), data)})
        if path == "/api/v2/publication-plans/schedule":
            scheduled = store.schedule(self.read_json())
            return self.reply(200, {"ok": True, **scheduled} if isinstance(scheduled, dict) else {"ok": True, "count": scheduled})
        if path == "/api/v2/receipts":
            data = self.read_json()
            return self.reply(200, {"ok": True, **store.save_receipt(data, require_existing=self.server.native_host)})
        supply_link = re.fullmatch(r"/api/v4/receipts/([a-f0-9]{32})/supply-link", path)
        if supply_link:
            if self.command != "POST":
                raise DomainError("补充作品链接须使用 POST 请求", "method_not_allowed", 405)
            return self.reply(200, {"ok": True, **store.supply_receipt_link(supply_link[1], self.read_json())})
        match = re.fullmatch(r"/api/v2/receipts/([a-f0-9]{32})/capture", path)
        if match:
            self.read_json()
            self.server.require_executor()
            return self.reply(200, {"ok": True, **store.captures.schedule(match[1])})
        if path in {"/api/v2/exports/preview", "/api/v2/exports"}:
            data = self.read_json()
            allow_missing = data.get("allow_missing", False)
            if not isinstance(allow_missing, bool):
                raise DomainError("是否接受缺项须明确选择是或否", field="allow_missing")
            state = store.state("receipts")
            ids = data.get("receipt_ids")
            preview = media.preview_export(state, ids)
            if path.endswith("/preview"):
                return self.reply(200, {"ok": True, **preview})
            if (preview["missing"] or preview.get("pending")) and not allow_missing:
                return self.reply(409, {"error": "回执缺少证据，请补齐或明确接受带缺项导出", "code": "evidence_missing", **preview})
            with media.receipt_archive(state, ids, allow_missing=allow_missing) as stream:
                return self.reply(200, stream, "application/zip", {"Content-Disposition": 'attachment; filename="publishing-receipts.zip"'})
        rejected = re.fullmatch(r"/api/v4/accounts/([a-f0-9]{32})/open-rejected", path)
        if rejected:
            if self.command != "POST":
                raise DomainError("打开审核筛选须使用 POST 请求。", "method_not_allowed", 405)
            resource, item_id, action = "accounts", rejected[1], "open-rejected"
        else:
            match = re.fullmatch(r"/api/v2/(accounts|works|publication-plans|receipts|library-folders)/([a-f0-9]{32})(?:/([a-z-]+))?", path)
            if not match or match[3] == "open-rejected":
                raise DomainError("接口不存在", "not_found", 404)
            resource, item_id, action = match.groups()
        if resource == "library-folders":
            if action is None and self.command == "PATCH":
                return self.reply(200, {**result, **store.library.rename_recycled(item_id, self.read_json())})
            if action != "restore":
                raise DomainError("文件夹操作不存在", "not_found", 404)
        if resource == "receipts" and action == "attachments" and self.command == "POST" and self.headers.get("Content-Type", "").startswith("multipart/"):
            uploads = self.uploads()
            expected = self.headers.get("X-Attachments-Revision")
            if expected is None or not expected.isdigit():
                raise DomainError("请携带截图修订号", field="expected_attachments_revision")
            if not uploads or any(Path(name).suffix.lower() not in IMAGE_EXTENSIONS for name, _ in uploads):
                raise DomainError("截图请上传支持的图片")
            key = self.headers.get("X-Idempotency-Key")
            if key is not None:
                result.update(store.upload_receipt_attachments(item_id, int(expected), key, uploads, media))
                return self.reply(200, result)
            with media.transaction():
                assets = [media.save(name, body) for name, body in uploads]
                result.update(store.receipt_attachments(item_id, {"expected_attachments_revision": int(expected)}, assets))
            return self.reply(200, result)
        data = self.read_json()
        if resource == "receipts" and action == "attachment-result":
            return self.reply(200, {**result, **store.attachment_result(item_id, data.get("idempotency_key"))})
        if resource == "accounts" and action == "identity":
            return self.reply(200, {"ok": True, **store.integration.bind_account(item_id, data)})
        if action in {"trash", "restore"}:
            result.update(store.recycle(resource, item_id, data, action == "restore", browsers=self.server.browsers))
        elif resource == "works":
            if action == "copy":
                result.update(store.copy_work(item_id, data))
            elif action == "save-and-queue":
                if data.get("start"):
                    self.server.require_executor()
                result.update(store.save_and_queue(item_id, data))
            elif action is None:
                result.update(store.update_draft(item_id, data))
            else:
                raise DomainError("作品操作不存在", "not_found", 404)
        elif resource == "accounts":
            if action in {"open-homepage", "open-creator", "open-rejected"}:
                from workbench.evidence_queue import publisher_identity

                fields = {"idempotency_key", "task_id"} if action == "open-rejected" else {"idempotency_key"}
                if set(data) - fields:
                    raise DomainError("账号入口使用固定官方页面，请勿传入网址或其他页面参数。", "invalid_destination", 422)
                task_id = data.get("task_id")
                if "task_id" in data and (not isinstance(task_id, str) or not re.fullmatch(r"[a-f0-9]{32}", task_id)):
                    raise DomainError("请选择有效的已完成稿件。", field="task_id")
                identity = None

                def validate_account():
                    with store.connect() as db:
                        db.execute("BEGIN")
                        current = store._row(db, "accounts", item_id)
                        if task_id:
                            require_rejection_target(db, task_id, item_id)
                        if action == "open-rejected" and identity is not None and (
                                current["platform_id"] != "douyin" or
                                publisher_identity(store.integration.identity(db, item_id)) != publisher_identity(identity)):
                            raise DomainError("账号绑定已变化，请刷新账号后重试。", "identity_changed", 409)
                        return current

                validate_account()
                account = store.require_browser_account(item_id)
                if action == "open-rejected" and account["platform_id"] != "douyin":
                    raise DomainError("此渠道未提供创作者中心审核筛选。", "channel_action_unavailable", 409)

                def before_launch():
                    validate_account()
                    with store.connect() as db:
                        busy = db.execute("""SELECT 1 FROM execution_attempts WHERE account_id=? AND status='running'
                            UNION ALL SELECT 1 FROM receipt_capture_jobs WHERE account_id=? AND state='running' LIMIT 1""",
                                          (item_id, item_id)).fetchone()
                    if busy:
                        raise DomainError("该账号正在发布或截图，当前浏览器暂未提供可复用连接，请等待本次执行结束。", "browser_busy", 409)

                options = {"validate": validate_account, "before_launch": before_launch}
                try:
                    if action in {"open-homepage", "open-rejected"}:
                        with store.connect() as db:
                            identity = store.integration.identity(db, item_id)
                        if action == "open-rejected":
                            result["message"] = self.server.browsers.open_rejected(item_id, identity, **options)
                            result["filtered"] = True
                        else:
                            result["message"] = self.server.browsers.open_homepage(item_id, identity, **options)
                    else:
                        result["message"] = self.server.browsers.open_creator(item_id, **options)
                except DomainError:
                    raise
                except ValueError as exc:
                    raise DomainError(str(exc), "browser_unavailable", 409) from None
            elif action == "open":
                store.require_browser_account(item_id)
                result["message"] = self.server.browsers.open(item_id, validate=lambda: store.get_account(item_id))
            elif action is None:
                result.update(store.update_account(item_id, data))
            else:
                raise DomainError("账号操作不存在", "not_found", 404)
        elif resource == "publication-plans":
            if action == "start":
                self.server.require_executor()
                result.update(store.start_plan(item_id, data))
            else:
                if action in {"publish-now", "resume"}:
                    self.server.require_dispatch()
                result.update(store.task_action(item_id, action, data))
        elif resource == "receipts":
            if action == "attachments":
                if "expected_attachments_revision" not in data:
                    raise DomainError("请携带截图修订号")
                result.update(store.receipt_attachments(item_id, data))
            elif action is None:
                result.update(store.update_receipt(item_id, data))
            else:
                raise DomainError("回执操作不存在", "not_found", 404)
        return self.reply(200, result)


def main():
    from launcher import main as launch
    return launch(["--headless", "--data-dir", str(ROOT / "data"), *sys.argv[1:]])


if __name__ == "__main__":
    raise SystemExit(main())
