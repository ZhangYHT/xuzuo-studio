import hashlib
import json
import random
import re
import sqlite3
import threading
import uuid
import os
import socket
from contextlib import contextmanager, nullcontext
from datetime import datetime, timedelta, timezone
from urllib.parse import urlsplit

from workbench.content_text import normalize_tags, snapshot_title_label, work_label, work_title
from workbench.publication import current_music_settings, music_category, publication_intent, scheduling_window, target_schedule
from workbench.channels import ChannelRegistry, account_identity, initialize_channel_accounts
from workbench.errors import DomainError
from workbench.process_owner import owns_process, process_alive, process_started_us
from workbench.publication_checkpoints import AWAITING_OPERATOR_SQL, CLEANUP_CHECKPOINT_SQL, CLEANUP_DELAYS
from workbench.evidence_queue import POST_ID, capture_target
from workbench.account_avatar import normalize_avatar_url
from workbench.organization import LibraryOrganization, initialize_library
from workbench.import_conflicts import initialize_sources, resolve_import, source_index_key
from workbench.purge import FILE_NAME, media_files
from workbench import catalog_migration, native_arrangements, publication_queue
from workbench.publication_history import ACCEPTED_RECEIPT, EMPTY_WORK_STATS, RECEIPT_REVIEW, accepted_during, receipt_rows, work_stats
from workbench.read_scope import ReadScope
from workbench.workspace import open_generation
from workbench.batches import (
    INCOMPLETE_ATOMIC_BATCH, batch_identifier, declare_intent, init_batches, local_queue_positions,
    progress as batch_progress, remember_targets, require_batch_registered, summaries as batch_summaries,
)
from workbench.tabular import sheet_selection


LOCAL_TIMEZONE = timezone(timedelta(hours=8))
DEFAULT_SETTINGS = {"window_start": "09:30", "window_end": "18:30", "gap_min": 300, "gap_max": 900}
DEFAULT_EXECUTION_SETTINGS = {
    "enabled": False, "channel": "chrome", "preview_enabled": True,
    "action_delay_min_ms": 300, "action_delay_max_ms": 1000,
    "post_delay_enabled": False, "post_delay_min_seconds": 30, "post_delay_max_seconds": 90,
}
TERMINAL_TASKS = {"cancelled", "recorded"}
UNCERTAIN_TASKS = {"submitting", "unknown", "reconciling"}
ACCOUNT_BROWSER_FAILURES = frozenset({"browser_connection_timeout", "browser_connection_interrupted",
                                     "browser_busy", "browser_unavailable", "browser_ambiguous", "editor_attach_timeout"})
# Platform signals that mean "this account needs a break", not "this page changed".
RISK_SIGNAL_CODES = frozenset({"verification_required", "risk_limited"})
CHANNEL_FAILURE_NOTICES = {
    "editor_navigation_rate_limited": " 已暂停本渠道后续自动接领。",
    "editor_navigation_unavailable": " 创作者服务暂不可用，已暂停本渠道后续自动接领。",
}
USE_SOURCE_CATEGORY = object()


def now(timespec="seconds"):
    return datetime.now(LOCAL_TIMEZONE).isoformat(timespec=timespec)


def catalog_display_time(value):
    # Older web and Qt clients re-sort the projected fields as strings.
    if not value or value.endswith("+08:00"):
        return value
    try:
        stamp = datetime.fromisoformat(value)
    except ValueError:
        return value
    return stamp.astimezone(LOCAL_TIMEZONE).isoformat() if stamp.tzinfo else value


def identifier():
    return uuid.uuid4().hex


def encode(value):
    return json.dumps(value, ensure_ascii=False, sort_keys=True)


def account_login_binding(identity):
    return [(identity.get("handle") or "").strip().casefold(), identity.get("sec_uid") or ""]


def saved_login_activity(record, identity):
    activity = json.loads(record) if record else None
    return activity if activity and activity["binding"] == account_login_binding(identity) else {}


def public_login_activity(activity, status="unknown"):
    return {"login_status": status, "login_verified_at": activity.get("verified_at"),
            "last_verified_login_status": activity.get("status")}


def required_text(value, label, limit=200):
    if not isinstance(value, str) or not value.strip():
        raise DomainError(f"请填写{label}")
    if len(value.strip()) > limit:
        raise DomainError(f"{label}最多支持 {limit} 个字符")
    return value.strip()


def parse_time(value):
    try:
        parsed = datetime.fromisoformat(value)
    except (TypeError, ValueError):
        raise DomainError("请填写有效的日期与时间", field="planned_at") from None
    if parsed.tzinfo is None:
        raise DomainError("时间须包含时区", field="planned_at")
    return parsed.astimezone(LOCAL_TIMEZONE).isoformat(timespec="seconds")


def local_schedule_removed(field=None):
    return DomainError("发布已统一使用抖音编辑器预约日期。请取消原计划，在作品中调整公开日期后重新创建计划。",
                       "local_schedule_removed", 410, field)


def reject_local_schedule(value):
    if value not in (None, ""):
        raise local_schedule_removed("planned_at")


def validate_publication(content):
    try:
        return publication_intent(content.get("publication", {"mode": "immediate"}))
    except ValueError as exc:
        raise DomainError(str(exc), field="publication") from None


class Store:
    """Own editing locks, immutable plan snapshots and receipt consistency.

    Media bytes and browser credentials stay outside this module. Clients select
    only server-registered media identifiers. Writes serialize across processes.
    """

    def __init__(self, directory, *, credentials=None, bridge_transport=None, channels=None, clock=None, device=None,
                 browser_available=None, native_handoff=False):
        self.channels = ChannelRegistry(channels)
        self.clock = clock or (lambda: datetime.now(LOCAL_TIMEZONE))
        self.device = device or socket.gethostname()
        self._browser_override = browser_available
        self.directory = directory
        self.lock = threading.RLock()
        prepare = self.prepare_native_handoff if native_handoff else None
        self.workspace_id = open_generation(directory, lambda path: self._initialize(path, credentials, bridge_transport),
                                            before_publish=prepare)
        from workbench.media import recover_interrupted_imports
        recover_interrupted_imports(self, process_alive)

    def _initialize(self, path, credentials, bridge_transport):
        self.path = path
        with self.connect() as db:
            db.executescript("""
                PRAGMA journal_mode=WAL;
                CREATE TABLE IF NOT EXISTS accounts (id TEXT PRIMARY KEY, name TEXT NOT NULL, note TEXT NOT NULL, created_at TEXT NOT NULL);
                CREATE TABLE IF NOT EXISTS drafts (id TEXT PRIMARY KEY, content TEXT NOT NULL, revision INTEGER NOT NULL, updated_at TEXT NOT NULL);
                CREATE TABLE IF NOT EXISTS tasks (id TEXT PRIMARY KEY, draft_id TEXT NOT NULL, revision INTEGER NOT NULL, account_id TEXT NOT NULL, snapshot TEXT NOT NULL, status TEXT NOT NULL, planned_at TEXT, created_at TEXT NOT NULL);
                CREATE TABLE IF NOT EXISTS receipts (id TEXT PRIMARY KEY, task_id TEXT NOT NULL UNIQUE, content TEXT NOT NULL, created_at TEXT NOT NULL);
                CREATE TABLE IF NOT EXISTS settings (id INTEGER PRIMARY KEY CHECK(id=1), content TEXT NOT NULL);
                CREATE TABLE IF NOT EXISTS account_login_sessions (
                    id TEXT PRIMARY KEY,state TEXT NOT NULL,channel TEXT NOT NULL,
                    identity TEXT,result TEXT NOT NULL,created_at TEXT NOT NULL,updated_at TEXT NOT NULL
                );
            """)
        with self.write() as db:
            # The prototype's unique version constraint prevented legitimate
            # reposting after cancellation. Preserve rows when replacing it.
            definition = db.execute("SELECT sql FROM sqlite_master WHERE name='tasks'").fetchone()[0]
            if "UNIQUE(draft_id" in definition:
                db.execute("ALTER TABLE tasks RENAME TO tasks_legacy")
                db.execute("CREATE TABLE tasks (id TEXT PRIMARY KEY, draft_id TEXT NOT NULL, revision INTEGER NOT NULL, account_id TEXT NOT NULL, snapshot TEXT NOT NULL, status TEXT NOT NULL, planned_at TEXT, created_at TEXT NOT NULL)")
                db.execute("INSERT INTO tasks SELECT * FROM tasks_legacy")
                db.execute("DROP TABLE tasks_legacy")
            additions = {
                "account_login_sessions": {"generation": "INTEGER NOT NULL DEFAULT 0"},
                "accounts": {"revision": "INTEGER NOT NULL DEFAULT 1", "status": "TEXT NOT NULL DEFAULT 'active'", "trashed_at": "TEXT"},
                "drafts": {"trashed_at": "TEXT", "created_at": "TEXT"},
                "tasks": {"control_revision": "INTEGER NOT NULL DEFAULT 1", "trashed_at": "TEXT", "account_name": "TEXT", "cancel_requested": "INTEGER NOT NULL DEFAULT 0", "pause_requested": "INTEGER NOT NULL DEFAULT 0", "batch_id": "TEXT", "execution_authorized": "INTEGER NOT NULL DEFAULT 0", "phase": "TEXT", "last_error": "TEXT"},
                "receipts": {"revision": "INTEGER NOT NULL DEFAULT 1", "attachments_revision": "INTEGER NOT NULL DEFAULT 1", "trashed_at": "TEXT", "work_id": "TEXT", "plan_cancelled": "INTEGER NOT NULL DEFAULT 0"},
            }
            for table in ("accounts", "tasks"):
                additions[table]["platform_id"] = "TEXT NOT NULL DEFAULT 'douyin'"
            additions["accounts"]["execution_device"] = "TEXT"
            additions["accounts"].update(updated_at="TEXT", login_observation="TEXT")
            additions["tasks"].update(execution_method="TEXT", local_due_at="TEXT", execution_device="TEXT", last_error_code="TEXT")
            for table, columns in additions.items():
                existing = {row[1] for row in db.execute(f"PRAGMA table_info({table})")}
                for column, declaration in columns.items():
                    if column not in existing:
                        db.execute(f"ALTER TABLE {table} ADD COLUMN {column} {declaration}")
            # Earlier workspaces recorded modification time only. This baseline
            # preserves their available history without moving it on later edits.
            db.execute("UPDATE drafts SET created_at=updated_at WHERE created_at IS NULL")
            db.execute("""UPDATE receipts SET work_id=(SELECT draft_id FROM tasks WHERE tasks.id=receipts.task_id)
                WHERE work_id IS NULL AND EXISTS(SELECT 1 FROM tasks WHERE tasks.id=receipts.task_id)""")
            duplicate = db.execute("SELECT draft_id FROM tasks WHERE status NOT IN ('cancelled','recorded') AND trashed_at IS NULL GROUP BY draft_id,account_id HAVING COUNT(*)>1").fetchone()
            if duplicate:
                raise DomainError("旧数据中同一作品和账号存在多份活动计划，请先核对再迁移", "migration_conflict", 409)
            db.execute("DROP INDEX IF EXISTS one_active_plan_per_work")
            db.execute("CREATE UNIQUE INDEX IF NOT EXISTS one_active_plan_per_work_account ON tasks(draft_id,account_id) WHERE status NOT IN ('cancelled','recorded') AND trashed_at IS NULL")
            db.execute("CREATE TABLE IF NOT EXISTS media_assets (id TEXT PRIMARY KEY, content TEXT NOT NULL)")
            db.execute("""CREATE TABLE IF NOT EXISTS requests (key TEXT PRIMARY KEY, fingerprint TEXT NOT NULL,
                result TEXT NOT NULL, created_at TEXT)""")
            if "created_at" not in {row[1] for row in db.execute("PRAGMA table_info(requests)")}:
                db.execute("ALTER TABLE requests ADD COLUMN created_at TEXT")
            db.execute("UPDATE requests SET created_at=? WHERE created_at IS NULL", (now(),))
            db.execute("CREATE TABLE IF NOT EXISTS batch_previews (id TEXT PRIMARY KEY, content TEXT NOT NULL, created_at TEXT NOT NULL)")
            db.execute("CREATE TABLE IF NOT EXISTS batch_results (preview_id TEXT NOT NULL, item_id TEXT NOT NULL, result TEXT NOT NULL, PRIMARY KEY(preview_id,item_id))")
            db.execute("CREATE TABLE IF NOT EXISTS changes (id INTEGER PRIMARY KEY, entity TEXT NOT NULL, entity_id TEXT NOT NULL, content TEXT NOT NULL, created_at TEXT NOT NULL)")
            db.execute("CREATE INDEX IF NOT EXISTS audit_by_entity ON changes(entity,entity_id)")
            db.execute("DROP INDEX IF EXISTS plan_audit_by_entity")
            db.execute("CREATE TABLE IF NOT EXISTS publication_batches(id TEXT PRIMARY KEY,created_at TEXT NOT NULL)")
            init_batches(db)
            publication_queue.initialize(db)
            native_arrangements.initialize(db)
            db.execute("CREATE TABLE IF NOT EXISTS execution_settings(id INTEGER PRIMARY KEY CHECK(id=1),content TEXT NOT NULL)")
            db.execute("INSERT OR IGNORE INTO execution_settings VALUES(1,?)", (encode(DEFAULT_EXECUTION_SETTINGS),))
            saved = json.loads(db.execute("SELECT content FROM execution_settings WHERE id=1").fetchone()[0])
            execution = {**DEFAULT_EXECUTION_SETTINGS, **saved}
            if "post_delay_enabled" not in saved:
                interval = execution["post_delay_min_seconds"], execution["post_delay_max_seconds"]
                execution["post_delay_enabled"] = interval not in {(0, 0), (30, 90)}
                if not execution["post_delay_enabled"]:
                    execution["next_start_at"] = None
            execution["channel"] = "chrome"
            db.execute("UPDATE execution_settings SET content=? WHERE id=1", (encode(execution),))
            db.execute("CREATE TABLE IF NOT EXISTS execution_attempts(id TEXT PRIMARY KEY,task_id TEXT NOT NULL,account_id TEXT NOT NULL,status TEXT NOT NULL,phase TEXT NOT NULL,owner_pid INTEGER NOT NULL,heartbeat_at TEXT NOT NULL,started_at TEXT NOT NULL,finished_at TEXT,platform_publish_at TEXT,submit_intent_at TEXT,error TEXT)")
            db.execute("CREATE UNIQUE INDEX IF NOT EXISTS one_running_attempt_per_account ON execution_attempts(account_id) WHERE status='running'")
            db.execute("CREATE INDEX IF NOT EXISTS attempt_history_by_plan ON execution_attempts(task_id)")
            if "platform_id" not in {row[1] for row in db.execute("PRAGMA table_info(execution_attempts)")}:
                db.execute("ALTER TABLE execution_attempts ADD COLUMN platform_id TEXT NOT NULL DEFAULT 'douyin'")
            if "owner_started_us" not in {row[1] for row in db.execute("PRAGMA table_info(execution_attempts)")}:
                db.execute("ALTER TABLE execution_attempts ADD COLUMN owner_started_us INTEGER")
            db.execute("CREATE INDEX IF NOT EXISTS local_schedule_queue ON tasks(local_due_at) WHERE local_due_at IS NOT NULL")
            db.execute("INSERT OR IGNORE INTO settings VALUES (1, ?)", (encode(DEFAULT_SETTINGS),))
            db.execute("UPDATE tasks SET account_name=(SELECT name FROM accounts WHERE accounts.id=tasks.account_id) WHERE account_name IS NULL")
            needs_backfill = catalog_migration.prepare(db, self)
            initialize_channel_accounts(db)
            initialize_sources(db)
            initialize_library(db)
            if needs_backfill:
                catalog_migration.finish(db, self)
            self._migrate_local_schedules(db)
            if db.execute("PRAGMA user_version").fetchone()[0] < 6:
                self._migrate_work_titles(db)
                db.execute("PRAGMA user_version=6")
        self.library = LibraryOrganization(self)
        from workbench.integration import CollectionSync
        self.integration = CollectionSync(self, credentials=credentials, transport=bridge_transport)
        from workbench.publication_checkpoints import PublicationCheckpoints
        self.checkpoints = PublicationCheckpoints(self)
        from workbench.evidence_queue import ReceiptCaptures
        self.captures = ReceiptCaptures(self)
        from workbench.purge import PermanentDeletions
        self.deletions = PermanentDeletions(self)

    @contextmanager
    def connect(self):
        db = sqlite3.connect(self.path.resolve().as_uri() + "?mode=rw", uri=True, timeout=20)
        db.create_function("xuzuo_source_key", 1, lambda content: source_index_key(json.loads(content).get("assets", [])))
        db.create_function("xuzuo_media_files", 1, lambda content: json.dumps(sorted(media_files(json.loads(content)))))
        db.create_function("xuzuo_catalog_time", 1, catalog_display_time, deterministic=True)
        db.create_function("xuzuo_same_publisher", 2, publication_queue.same_publisher_identity_from_storage)
        db.row_factory = sqlite3.Row
        try:
            with db:
                yield db
        finally:
            db.close()

    @contextmanager
    def write(self):
        with self.lock, self.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            yield db

    def catalog_timestamp(self):
        return self.clock().astimezone(LOCAL_TIMEZONE).isoformat(timespec="seconds")

    def _row(self, db, table, item_id, include_trash=False):
        row = db.execute(f"SELECT * FROM {table} WHERE id=?", (item_id,)).fetchone()
        if row is None or (not include_trash and row["trashed_at"]):
            raise DomainError("记录不存在或已在回收站", "not_found", 404)
        if table in {"drafts", "tasks", "receipts"} and db.execute(
                "SELECT 1 FROM catalog_recovery WHERE source=? AND record_id=?", (table, item_id)).fetchone():
            raise DomainError(catalog_migration.RECOVERY_MESSAGE, "catalog_recovery_required", 409)
        return row

    def _revision(self, row, data, column="revision"):
        expected = data.get("expected_revision", data.get("revision"))
        if not isinstance(expected, int) or isinstance(expected, bool):
            raise DomainError("请携带有效的记录修订号", field="expected_revision")
        if expected != row[column]:
            raise DomainError("记录已更新，请保留输入并刷新后核对", "revision_conflict", 409)

    def _active(self, db, draft_id, account_id=None):
        return db.execute(f"""SELECT t.* FROM tasks t WHERE t.draft_id=? AND {publication_queue.ACTIVE_TASK}
             AND (? IS NULL OR t.account_id=?)""", (draft_id, account_id, account_id)).fetchone()

    @staticmethod
    def _require_legacy_reconciled(db, work_id, account_id):
        if db.execute(publication_queue.LEGACY_REVIEW_ENTRIES + " AND t.draft_id=? AND t.account_id=? LIMIT 1",
                      (work_id, account_id)).fetchone():
            raise DomainError("这条作品在该账号还有一份待核对的旧投稿，请先核对平台结果", "legacy_submission_unverified", 409)

    @staticmethod
    def _disarm_legacy_duplicates(db, work_id=None, account_id=None):
        db.execute(f"""WITH unresolved AS ({publication_queue.LEGACY_REVIEW_ENTRIES}
            AND (? IS NULL OR t.draft_id=?) AND (? IS NULL OR t.account_id=?))
            UPDATE tasks AS candidate SET execution_authorized=0,status='paused',control_revision=control_revision+1,
                last_error_code='legacy_submission_unverified',last_error='该作品在此账号还有一份旧投稿待核对，请核对后重新开始'
            WHERE candidate.execution_authorized=1 AND candidate.trashed_at IS NULL AND candidate.status IN ('ready','paused')
            AND EXISTS(SELECT 1 FROM unresolved u WHERE u.draft_id=candidate.draft_id AND u.account_id=candidate.account_id)""",
                   (work_id, work_id, account_id, account_id))

    def _editable(self, db, draft_id):
        active = self._active(db, draft_id)
        if active:
            message = "投稿已登记，发布进程尚未结束，请等待执行结束后再编辑" if active["status"] in TERMINAL_TASKS else "作品已锁定，请先完成取消计划再编辑"
            raise DomainError(message, "work_locked", 409)

    def _account(self, db, account_id, require_active=True):
        row = self._row(db, "accounts", account_id, True)
        if row["trashed_at"] or (require_active and row["status"] != "active"):
            raise DomainError("目标账号已停用或回收，请先恢复账号", "account_disabled", 409)
        return row

    def _register_assets(self, db, assets, *, uploaded=False):
        for asset in assets:
            if not isinstance(asset, dict) or any(not isinstance(asset.get(k), str) or not asset[k] for k in ("id", "file")):
                raise DomainError("素材记录有误")
            inserted = db.execute("INSERT OR IGNORE INTO media_assets VALUES (?,?)", (asset["id"], encode(asset))).rowcount
            if uploaded and inserted and FILE_NAME.fullmatch(asset["file"]) and asset["id"] == asset["file"].split(".")[0]:
                db.execute("""INSERT INTO unattached_uploads(asset_id,file,uploaded_at) SELECT ?,?,? WHERE NOT EXISTS(
                    SELECT 1 FROM media_references WHERE file=?)""",
                    (asset["id"], asset["file"], datetime.now(timezone.utc).isoformat(timespec="seconds"), asset["file"]))

    def register_assets(self, assets):
        with self.write() as db:
            self._register_assets(db, assets, uploaded=True)
        return assets

    def _assets(self, db, ids):
        if not isinstance(ids, list) or any(not isinstance(item, str) for item in ids) or len(ids) != len(set(ids)):
            raise DomainError("素材列表有误或存在重复")
        result = []
        for item in ids:
            row = db.execute("SELECT content FROM media_assets WHERE id=?", (item,)).fetchone()
            if row is None:
                raise DomainError("素材不存在，请重新上传", "asset_missing", 422)
            result.append(json.loads(row[0]))
        return result

    @staticmethod
    def _migrate_work_titles(db):
        # Only work drafts change. Each plan and receipt keeps the text approved at the time.
        for row in db.execute("""SELECT id,content FROM drafts WHERE NOT EXISTS(
                SELECT 1 FROM catalog_recovery WHERE source='drafts' AND record_id=drafts.id)""").fetchall():
            content = json.loads(row["content"])
            name = content.get("title", "")
            sent_title = content.pop("platform_title", "") or ""
            content["title"] = sent_title.strip()
            if not content["title"] and not content.get("body", "").strip():
                content["body"] = name
            renamed = work_label(content) != name
            if renamed and name:
                content["previous_local_title"] = name
            db.execute("UPDATE drafts SET content=?,revision=revision+? WHERE id=?",
                       (encode(content), int(renamed), row["id"]))
        # A previous preview offered to change a local name independently of the public title.
        # Keep already applied rows replayable and ask for a new preview of outstanding title edits.
        for row in db.execute("SELECT id,content FROM batch_previews").fetchall():
            stored = json.loads(row["content"])
            commands = stored["commands"] if isinstance(stored, dict) else stored
            changed = False
            for cmd in commands:
                if not cmd.get("preview_error") and {"title", "platform_title"}.intersection(cmd.get("changes", {})):
                    cmd["preview_error"] = {"id": cmd["id"], "ok": False, "code": "preview_obsolete",
                                            "error": "作品标题已统一，请重新预览这条修改。"}
                    changed = True
            if changed:
                db.execute("UPDATE batch_previews SET content=? WHERE id=?", (encode(stored), row["id"]))

    def _content(self, db, previous, data):
        content = dict(previous)
        content.pop("platform_title", None)
        content["title"] = work_title(data, previous.get("title", ""))
        for key in ("body", "tags", "account_id", "music_category", "publication", "kind"):
            if key in data:
                content[key] = data[key]
        content = current_music_settings(content)
        body = content.setdefault("body", "")
        if not isinstance(body, str) or len(body) > 5000:
            raise DomainError("发布文案格式有误或超过 5000 字符", field="body")
        try:
            content["tags"] = normalize_tags(content.get("tags", []))
        except ValueError as exc:
            raise DomainError(str(exc), field="tags") from None
        if len(content["tags"]) > 30 or any(len(tag) > 50 for tag in content["tags"]):
            raise DomainError("标签最多 30 个，每个最多 50 字", field="tags")
        account_id = content.get("account_id") or None
        if account_id:
            self._row(db, "accounts", account_id, True)
        content["account_id"] = account_id
        kind = content.get("kind", "image")
        if kind not in {"image", "video"}:
            raise DomainError("请选择图文或视频", field="kind")
        content["kind"] = kind
        try:
            content["publication"] = publication_intent(content.get("publication", {"mode": "immediate"}),
                                                        check_window="publication" in data, current=self.clock())
        except ValueError as exc:
            raise DomainError(str(exc), field="publication") from None
        if "asset_ids" in data:
            content["assets"] = self._assets(db, data["asset_ids"])
        elif "asset_order" in data:
            ids = data["asset_order"]
            if sorted(ids) != sorted(asset["id"] for asset in content.get("assets", [])):
                raise DomainError("图片顺序与原素材不一致，请重新打开作品")
            content["assets"] = self._assets(db, ids)
        content.setdefault("assets", [])
        for asset in content["assets"]:
            actual = "video" if asset.get("mime", "").startswith("video/") else "image"
            if actual != kind:
                raise DomainError("作品类型与素材不一致，请分别保存图文或视频", field="asset_ids")
        if kind == "video" and len(content["assets"]) > 1:
            raise DomainError("一条视频作品只接受一个视频文件", field="asset_ids")
        return content

    @staticmethod
    def _check_fixed_work_media(previous, data):
        if not previous.get("assets"):
            return
        asset_ids = [asset["id"] for asset in previous["assets"]]
        if "kind" in data and data["kind"] != previous.get("kind", "image"):
            raise DomainError("作品素材与类型已固定，更换素材或类型请新建作品", "work_media_readonly", 409, field="kind")
        for field in ("asset_ids", "asset_order"):
            if field not in data:
                continue
            requested = data[field]
            if (not isinstance(requested, list) or any(not isinstance(item, str) for item in requested)
                    or len(requested) != len(asset_ids) or set(requested) != set(asset_ids)):
                raise DomainError("作品只能调整原有素材的顺序，更换素材请新建作品", "work_media_readonly", 409, field=field)

    def _execution_time(self, snapshot, current, *, submitting=False):
        channel = self.channels.require(snapshot.get("platform_id", "douyin"))
        channel.validate_snapshot(snapshot)
        try:
            intent = publication_intent(snapshot.get("publication", {"mode": "immediate"}), check_window=False)
        except ValueError as exc:
            raise DomainError(str(exc), "schedule_expired", 409, "publication") from None
        method = snapshot.get("execution_method", intent["mode"])
        if (method not in {"needs_choice", "immediate", "local_scheduled", "platform_scheduled"}
                or (method == "immediate") != (intent["mode"] == "immediate")):
            raise DomainError("计划日期与已确认的执行方式不符，请重新确认", "schedule_expired", 409)
        if (snapshot.get("capability_version", channel.version) != channel.version
                or method == "platform_scheduled" and not channel.platform_scheduling
                or method == "local_scheduled" and channel.platform_scheduling):
            raise DomainError("渠道的投稿规则已变更，请重新确认本条计划", "channel_capability_changed", 409)
        if submitting and method == "platform_scheduled":
            # The submit step validates the stored minute through
            # check_selected_minute instead: the two-hour lead is a selection
            # rule, and re-resolving here would expire plans whose upload
            # crossed the moving floor. Capability checks above still apply.
            return None
        if method == "platform_scheduled":
            try:
                return channel.scheduled_minute(intent, current)
            except DomainError:
                raise
            except ValueError as exc:
                raise DomainError(str(exc), "schedule_expired", 409, "publication") from None
        if method == "needs_choice":
            raise DomainError("待选择执行方式，请为此目标设置软件端定时或立即发布", "schedule_choice_required", 409)
        if method == "local_scheduled":
            if snapshot["execution_device"] != self.device:
                raise DomainError("本机定时只能在原先选定的电脑执行", "device_mismatch", 409)
            if current.astimezone(LOCAL_TIMEZONE).date().isoformat() > intent["date"]:
                raise DomainError("排队已跨过期望公开日期，请确认补发或重新排期", "schedule_expired", 409)
        return None

    def _expire(self, db, *, interrupted=False, task_id=None):
        current = self.clock()
        scope, params = (" AND id=?", (task_id,)) if task_id else ("", ())
        db.execute("""UPDATE tasks SET status='expired',execution_authorized=0,
            last_error='已错过本机执行时间，请确认补发或重新排期',last_error_code='schedule_expired',control_revision=control_revision+1
            WHERE status IN ('ready','paused') AND execution_method='local_scheduled'
            AND NOT EXISTS(SELECT 1 FROM catalog_recovery WHERE source='tasks' AND record_id=tasks.id)
            AND COALESCE(last_error_code,'')<>'channel_capability_changed'
            AND local_due_at<=? AND trashed_at IS NULL AND (? OR execution_authorized=0
                OR (status='paused' AND NOT EXISTS(SELECT 1 FROM execution_attempts e WHERE e.task_id=tasks.id)))""" + scope,
                   (current.astimezone(LOCAL_TIMEZONE).isoformat(timespec="seconds"), interrupted, *params))
        for row in db.execute("""SELECT id,snapshot FROM tasks WHERE status='ready' AND trashed_at IS NULL
                AND NOT EXISTS(SELECT 1 FROM catalog_recovery WHERE source='tasks' AND record_id=tasks.id)
                AND (execution_method IS NULL OR execution_method IN ('platform_scheduled','local_scheduled'))""" + scope, params).fetchall():
            try:
                self._execution_time(json.loads(row["snapshot"]), current)
            except DomainError as exc:
                status = "expired" if exc.code == "schedule_expired" else "paused"
                db.execute("UPDATE tasks SET status=?,execution_authorized=0,last_error=?,last_error_code=?,control_revision=control_revision+1 WHERE id=?",
                           (status, str(exc), exc.code, row["id"]))

    def _migrate_local_schedules(self, db, *, task_id=None):
        rows = db.execute("""SELECT t.* FROM tasks t WHERE t.status IN ('ready','paused','expired')
            AND (? IS NULL OR t.id=?)
            AND t.planned_at IS NOT NULL AND t.trashed_at IS NULL
            AND NOT EXISTS(SELECT 1 FROM catalog_recovery WHERE source='tasks' AND record_id=t.id)
            AND NOT EXISTS(SELECT 1 FROM execution_attempts e WHERE e.task_id=t.id
                AND (e.status='running' OR e.submit_intent_at IS NOT NULL))""", (task_id, task_id)).fetchall()
        for row in rows:
            snapshot = json.loads(row["snapshot"])
            intent = snapshot.get("publication")
            try:
                if isinstance(intent, dict) and intent.get("mode") == "platform_scheduled":
                    intent = publication_intent(intent, check_window=False)
                else:
                    intent = {"mode": "platform_scheduled", "date": parse_time(row["planned_at"])[:10]}
            except (DomainError, ValueError):
                db.execute("INSERT INTO catalog_recovery VALUES('tasks',?,?,?)",
                           (row["id"], row["snapshot"], "旧计划的预约日期异常，请核对修复后再操作"))
                db.execute("UPDATE tasks SET execution_authorized=0 WHERE id=?", (row["id"],))
                continue
            snapshot["publication"] = intent
            after = {**dict(row), "snapshot": encode(snapshot), "planned_at": None,
                     "execution_authorized": 0, "control_revision": row["control_revision"] + 1}
            db.execute("UPDATE tasks SET snapshot=?,planned_at=NULL,execution_authorized=0,control_revision=control_revision+1 WHERE id=?",
                       (after["snapshot"], row["id"]))
            db.execute("INSERT INTO changes(entity,entity_id,content,created_at) VALUES ('plan',?,?,?)",
                       (row["id"], encode({"action": "migrate_platform_publication", "before": dict(row), "after": after}), now()))

    def browser_runtime_available(self):
        from workbench.execution import dependency_status
        return self._browser_override if self._browser_override is not None else dependency_status()["available"]

    def require_channel_runtime(self, channel):
        if channel.browser_login and not self.browser_runtime_available():
            raise DomainError(f"{channel.name}缺少浏览器自动投稿组件，安装后可开始执行", "executor_unavailable", 409)

    def overview_counts(self):
        today = self.clock().astimezone(LOCAL_TIMEZONE).replace(hour=0, minute=0, second=0, microsecond=0)
        with self.connect() as db:
            db.execute("BEGIN")
            row = db.execute("""SELECT
                (SELECT COUNT(*) FROM drafts WHERE trashed_at IS NULL) AS works,
                (SELECT COUNT(*) FROM accounts WHERE trashed_at IS NULL AND status='active') AS accounts""").fetchone()
            return {**dict(row), "received_today": accepted_during(db, today, today + timedelta(days=1))}

    def onboarding_progress(self):
        with self.connect() as db:
            db.execute("BEGIN")
            facts = db.execute(f"""SELECT
                EXISTS(SELECT 1 FROM accounts WHERE trashed_at IS NULL AND status='active') AS active_account,
                EXISTS(SELECT 1 FROM drafts WHERE trashed_at IS NULL) AS works,
                EXISTS(SELECT 1 FROM receipts r LEFT JOIN tasks t ON t.id=r.task_id
                       WHERE r.trashed_at IS NULL AND ({ACCEPTED_RECEIPT} OR ({RECEIPT_REVIEW}) IS NOT NULL)) AS received""").fetchone()
            queue = publication_queue.onboarding_sections(db)
            verified = any(
                saved_login_activity(row["login_observation"], account_identity(db, row["id"])).get("status") == "signed_in"
                for row in db.execute("""SELECT id,login_observation FROM accounts
                    WHERE trashed_at IS NULL AND status='active' AND login_observation IS NOT NULL""")
            )
            return {**{key: bool(facts[key]) for key in facts.keys()}, **queue, "arranged": any(queue.values()),
                    "verified_account": verified}

    def _project_task_schedule(self, db, task, read_time):
        if (task["status"] in {"paused", "ready"} and task["local_due_at"] and task["last_error_code"] != "channel_capability_changed"
                and datetime.fromisoformat(task["local_due_at"]) <= read_time
                and (not task["execution_authorized"] or task["status"] == "paused" and not db.execute(
                    "SELECT 1 FROM execution_attempts WHERE task_id=? LIMIT 1", (task["id"],)).fetchone())):
            task.update(status="expired", execution_authorized=0, last_error="已错过本机执行时间，请确认补发或重新排期",
                        control_revision=task["control_revision"] + 1)
        if task["status"] == "ready" and task["execution_method"] in {"platform_scheduled", "local_scheduled"}:
            try:
                self._execution_time(task["snapshot"], read_time)
            except DomainError as exc:
                task.update(status="expired" if exc.code == "schedule_expired" else "paused", execution_authorized=0,
                            last_error=str(exc), control_revision=task["control_revision"] + 1)

    def state(self, resource=None, item_id=None):
        from workbench.integration import COLLECTION_LABELS, binding_label

        scope = ReadScope(resource, item_id)
        with self.connect() as db:
            db.execute("BEGIN")
            placements = self.library.placements(db, scope.work_ids(db))
            folder_locations = self.library.folder_locations(db)
            accounts = [dict(row) for row in scope.rows(db, "accounts", "*", "created_at,id")]
            executing = {row[0] for row in db.execute("SELECT task_id FROM execution_attempts WHERE status='running'")}
            submitted_schedules = {row["task_id"]: row["platform_publish_at"] for row in db.execute(
                "SELECT task_id,platform_publish_at FROM execution_attempts WHERE submit_intent_at IS NOT NULL ORDER BY started_at,rowid")}
            tasks = []
            read_time = self.clock()
            runnable = self.channels.runnable(self.browser_runtime_available())
            for row in scope.rows(db, "tasks", "*,rowid AS queue_order", "created_at,rowid"):
                task = dict(row)
                task["snapshot"] = json.loads(task["snapshot"])
                task["snapshot"].setdefault("platform_id", task["platform_id"])
                channel = self.channels.find(task["platform_id"])
                task["platform_name"] = channel.name if channel else task["platform_id"]
                task["execution_method"] = task["execution_method"] or task["snapshot"].get("publication", {}).get("mode", "immediate")
                task["timezone"] = task["snapshot"].get("timezone", "Asia/Shanghai")
                self._project_task_schedule(db, task, read_time)
                if task["status"] not in TERMINAL_TASKS and task["id"] not in submitted_schedules:
                    task["snapshot"] = current_music_settings(task["snapshot"])
                origin = task["snapshot"].get("library_origin", {"folder_id": None, "category_path": []})
                fallback = {**origin, **folder_locations.get(origin.get("folder_id"), {})}
                task.update(placements.get(task["draft_id"], fallback))
                task["execution_active"] = task["id"] in executing
                task["platform_publish_at"] = submitted_schedules.get(task["id"])
                task["submit_attempted"] = task["id"] in submitted_schedules
                task["allowed_actions"] = self._task_actions(task, accounts, task["submit_attempted"], runnable)
                tasks.append(task)
            if any(t["status"] == "ready" and t["local_due_at"] for t in tasks):
                ahead = local_queue_positions(db)
                for task in tasks:
                    if task["status"] == "ready" and task["id"] in ahead:
                        task["queue_ahead"] = ahead[task["id"]]
            locks = {}
            for task in tasks:
                if task["execution_active"] or task["status"] not in TERMINAL_TASKS and not task["trashed_at"]:
                    locks.setdefault(task["draft_id"], []).append(task)
            legacy_reviews = set()
            if resource in (None, "drafts"):
                legacy_reviews = {row["draft_id"] for row in db.execute(publication_queue.LEGACY_REVIEW_ENTRIES
                    + " AND (? IS NULL OR t.draft_id=?)", (item_id, item_id))}
            drafts = []
            for row in scope.rows(db, "drafts", "*,rowid AS created_order",
                                  "julianday(updated_at) DESC,xuzuo_catalog_time(updated_at) DESC,"
                                  "julianday(created_at) DESC,xuzuo_catalog_time(created_at) DESC,rowid DESC"):
                draft = {**current_music_settings(json.loads(row["content"])), "id": row["id"], "revision": row["revision"],
                         "updated_at": catalog_display_time(row["updated_at"]), "created_at": catalog_display_time(row["created_at"]),
                         "created_order": row["created_order"], "trashed_at": row["trashed_at"]}
                draft.update(placements.get(row["id"], {"folder_id": None, "category_path": [], "library_position": row["created_order"]}))
                related = locks.get(row["id"], [])
                lock = related[0] if related else None
                reason = ""
                if lock:
                    reason = f"仍有 {len(related)} 份关联计划，请先完成取消或等待结束"
                    if lock["status"] in TERMINAL_TASKS:
                        reason = "投稿已登记，发布进程尚未结束，请等待执行结束后再编辑"
                draft.update(locked=bool(lock), lock_task_id=lock["id"] if lock else None,
                             lock_task_ids=[task["id"] for task in related], active_plan_count=len(related), lock_reason=reason,
                             has_related_queue_entries=row["id"] in legacy_reviews or any(
                                 task["status"] not in TERMINAL_TASKS and not task["trashed_at"]
                                 and not task["queue_removed_at"] for task in related))
                draft["allowed_actions"] = ["restore", "purge"] if row["trashed_at"] else (["copy", "view"] if lock else ["edit", "copy", "trash", "queue"])
                drafts.append(draft)
            publications = work_stats(db, [draft["id"] for draft in drafts])
            for draft in drafts:
                draft.update(publications.get(draft["id"], EMPTY_WORK_STATS))
            receipts = []
            tasks_by_id = {task["id"]: task for task in tasks}
            integration = self.integration.state(db, include_events=resource in (None, "receipts"),
                                                 receipt_id=item_id if resource == "receipts" else None)
            events_by_receipt = {event["receipt_id"]: event for event in integration["events"]}
            records = receipt_rows(db, item_id) if resource in (None, "receipts") else ()
            for row in records:
                receipt = {**json.loads(row["content"]), "id": row["id"], "task_id": row["task_id"], "created_at": row["created_at"], "revision": row["revision"], "attachments_revision": row["attachments_revision"], "trashed_at": row["trashed_at"]}
                receipt.update(accepted=bool(row["accepted"]), accepted_at=row["accepted_at"])
                if row["review"]:
                    review = json.loads(row["review"])
                    evidence = review["evidence"]
                    receipt.update(status="submitted", accepted=True, accepted_at=evidence["submit_intent_at"],
                                   submitted_at=evidence["submit_intent_at"], submitted_at_source="submit_intent_at",
                                   submission_evidence=evidence)
                    if review["platform_publish_at"]:
                        receipt.update(platform_publish_at=review["platform_publish_at"], platform_publish_at_source="submission_attempt")
                if not receipt.get("submitted_at") and receipt.get("published_at"):
                    receipt["submitted_at_source"] = "published_at"
                receipt["submitted_at"] = receipt.get("submitted_at") or receipt.get("published_at")
                receipt.setdefault("platform_id", "douyin")
                channel = self.channels.find(receipt["platform_id"])
                receipt["platform_name"] = channel.name if channel else receipt["platform_id"]
                receipt.setdefault("requested_publish_date", receipt.get("snapshot", {}).get("publication", {}).get("date"))
                task = tasks_by_id.get(receipt["task_id"])
                if task and not receipt.get("account_id"):
                    receipt["account_id"] = task["account_id"]
                receipt["plan_cancelled"] = bool(row["plan_cancelled"] or task and task["status"] == "cancelled")
                work_id = row["work_id"] or (task["draft_id"] if task else None)
                origin = receipt.get("snapshot", {}).get("library_origin", {"folder_id": None, "category_path": []})
                fallback = {**origin, **folder_locations.get(origin.get("folder_id"), {})}
                receipt.update(placements.get(work_id, fallback))
                receipt["work_id"] = work_id
                event = events_by_receipt.get(receipt["id"])
                if event:
                    event.update(work_label=snapshot_title_label(receipt.get("snapshot") or {}),
                                 submitted_at=receipt["submitted_at"], account_name=receipt.get("account_name") or "")
                    remote = event["remote"]
                    message = remote.get("message") if isinstance(remote, dict) else None
                    receipt["collection"] = {"state": event["state"],
                                             "state_label": COLLECTION_LABELS.get(event["state"], "状态待核对"),
                                             "message": event["error"] or (message if isinstance(message, str) else "")}
                else:
                    receipt["collection"] = None
                if resource == "receipts" and item_id:
                    capture = db.execute("SELECT state,error FROM receipt_capture_jobs WHERE receipt_id=?", (item_id,)).fetchone()
                    receipt["capture"] = dict(capture) if capture else None
                    receipt["recorded_publication_url"] = None
                    if receipt["platform_id"] == "douyin":
                        try:
                            receipt["recorded_publication_url"] = capture_target(receipt)["url"] or None
                        except DomainError:
                            pass
                if row["trashed_at"]:
                    receipt["allowed_actions"] = ["restore", "purge"]
                elif receipt["plan_cancelled"]:
                    receipt["allowed_actions"] = ["view", "trash", "export"]
                else:
                    receipt["allowed_actions"] = ["edit", "attachments", "trash", "export"]
                    if (receipt["accepted"] and receipt["platform_id"] == "douyin"
                            and self._missing_receipt_target(receipt)):
                        receipt["allowed_actions"].append("supply-link")
                receipts.append(receipt)
            authorized = {entry["sec_uid"]: entry for entry in integration["accounts"]}
            for account in accounts:
                channel = self.channels.find(account["platform_id"])
                account["platform_name"] = channel.name if channel else account["platform_id"]
                account["capabilities"] = channel.capabilities() if channel else {"available": False, "browser_login": False, "platform_scheduling": False}
                account["identity"] = account_identity(db, account["id"])
                observation = saved_login_activity(account.pop("login_observation"), account["identity"])
                account.update(public_login_activity(observation, "unknown" if channel and channel.browser_login else "not_applicable"))
                local_update = account["updated_at"] or account["created_at"]
                link_update = db.execute("""SELECT updated_at FROM account_links WHERE account_id=?
                    AND julianday(updated_at)>julianday(?)""", (account["id"], local_update)).fetchone()
                account["updated_at"] = link_update[0] if link_update else local_update
                account["capabilities"]["available"] = account["platform_id"] in runnable
                runtime_error = ""
                if account["platform_id"] not in runnable:
                    runtime_error = f"{account['platform_name']}自动投稿组件不可用"
                elif account["execution_device"] and account["execution_device"] != self.device:
                    runtime_error = "该账号属于另一台执行电脑"
                elif account["trashed_at"] or account["status"] != "active":
                    runtime_error = "该账号已停用或回收"
                else:
                    try:
                        channel.require_identity(account["identity"])
                    except DomainError as exc:
                        runtime_error = str(exc)
                account["execution_available"] = not runtime_error
                account["execution_unavailable_reason"] = runtime_error
                account["collection_binding"] = binding_label(account["identity"], integration, authorized) if channel and channel.collection else "此渠道未接入采集"
                account["name"] = account["identity"].get("nickname") or account["name"]
                account["avatar_url"] = account["identity"].get("avatar_url", "")
                account["allowed_actions"] = ["restore", "purge"] if account["trashed_at"] else ["edit", "trash", "open", "disable" if account["status"] == "active" else "enable"]
                if (not channel or not channel.browser_login) and "open" in account["allowed_actions"]:
                    account["allowed_actions"].remove("open")
            collections = {"accounts": accounts, "drafts": drafts, "tasks": tasks, "receipts": receipts}
            issues = {(row["source"], row["record_id"]): row["reason"] for row in
                      db.execute("SELECT source,record_id,reason FROM catalog_recovery")}
            trash_blockers = self._trash_blockers(db)
            for table, items in collections.items():
                for item in items:
                    if (table, item["id"]) in issues:
                        item.update(allowed_actions=[], recovery_required=True,
                                    trash_block_reason=issues[(table, item["id"])])
                        continue
                    blocker = trash_blockers.get((table, item["id"])) if not item["trashed_at"] else None
                    item["trash_block_reason"] = blocker[1] if blocker else ""
                    if blocker and "trash" in item["allowed_actions"]:
                        item["allowed_actions"].remove("trash")
            result = {key: [item for item in values if not item["trashed_at"]] for key, values in collections.items()}
            if issues:
                result["migration_issues"] = [{"table": table, "id": identifier, "reason": reason}
                                              for (table, identifier), reason in issues.items()]
            result["trash"] = {key: [item for item in values if item["trashed_at"]] for key, values in collections.items()}
            if resource in (None, "folders", "drafts"):
                result["trash"]["folders"] = self.library.recycled_trees(db, result["trash"]["drafts"])
            else:
                result["trash"]["folders"] = []
            result["library"] = self.library.state(db) if resource in (None, "folders") else {"folders": []}
            if resource is None or resource == "accounts":
                result["channels"] = self.channels.descriptions()
                for key, description in result["channels"].items():
                    description["capabilities"]["available"] = key in runnable
            if resource is not None:
                return result
            result["settings"] = json.loads(db.execute("SELECT content FROM settings WHERE id=1").fetchone()[0])
            result["platform_scheduling"] = scheduling_window(self.clock())
            message = "可执行渠道：" + "、".join(self.channels.require(key).name for key in runnable) if runnable else "当前缺少自动投稿组件，可继续管理内容"
            result["executor"] = {"available": bool(runnable), "message": message,
                                  "cleanup_attention": self.checkpoints.attention(db),
                                  **json.loads(db.execute("SELECT content FROM execution_settings WHERE id=1").fetchone()[0])}
            result["integration"] = integration
            result["captures"] = self.captures.state(db)
            result["deletions"] = self.deletions.state(db)
            result["batches"] = batch_summaries(db)
            return result

    def _task_actions(self, task, accounts, has_submit_intent, runnable):
        if task["trashed_at"]:
            return ["restore", "purge"]
        if task["status"] in TERMINAL_TASKS:
            return ["view", "receipt"] if task["execution_active"] else ["view", "trash", "receipt"]
        actions = ["view", "cancel", "receipt"]
        if task["status"] in {"unknown", "reconciling"} and not task["execution_active"]:
            actions.append("resolve-not-submitted")
        account_available = any(a["id"] == task["account_id"] and a["status"] == "active" and not a["trashed_at"] for a in accounts)
        if (account_available and task["execution_method"] in {"local_scheduled", "needs_choice"}
                and task["status"] in {"ready", "paused", "expired"} and not has_submit_intent and not task["execution_active"]):
            if not task["execution_authorized"] or task["status"] == "expired":
                actions.append("configure-schedule")
            if task["status"] == "expired" and task["execution_method"] == "local_scheduled" and task["platform_id"] in runnable:
                actions.append("publish-now")
            if task["execution_method"] == "needs_choice":
                return actions
        if task["status"] == "ready":
            actions.append("pause")
        if (task["status"] in {"ready", "paused"} and account_available and task["platform_id"] in runnable and not task["planned_at"]
                and not task["execution_active"] and not has_submit_intent and not task["cancel_requested"]):
            actions.append("start")
            if task["status"] == "paused":
                actions.append("resume")
        return actions

    def add_account(self, data):
        channel = self.channels.require(data.get("platform_id", "douyin"))
        name = required_text(data.get("name"), "账号名称", 40)
        note = data.get("note", "")
        if not isinstance(note, str) or len(note) > 300:
            raise DomainError("备注最多 300 字", field="note")
        with self.write() as db:
            def create():
                item_id = identifier()
                db.execute("INSERT INTO accounts(id,name,note,created_at,platform_id,execution_device) VALUES (?,?,?,?,?,?)",
                           (item_id, name, note, now(), channel.platform_id, self.device))
                if not channel.browser_login:
                    if channel.account_setup != "public_subject":
                        raise DomainError("此渠道尚未提供可用的账号授权入口", "account_setup_unavailable", 409)
                    identity = channel.normalize_identity(data)
                    existing = db.execute("""SELECT a.id,a.name,a.trashed_at FROM accounts a JOIN account_links l ON l.account_id=a.id
                            WHERE a.platform_id=? AND json_extract(l.content,'$.subject')=?""",
                                  (channel.platform_id, identity["subject"])).fetchone()
                    if existing:
                        raise DomainError("此渠道的账号身份已存在", "duplicate_account", 409, "subject",
                                          details={"existing_account_id": existing["id"], "existing_account_name": existing["name"],
                                                   "existing_account_trashed": bool(existing["trashed_at"])})
                    db.execute("INSERT INTO account_links VALUES(?,?,?)", (item_id, encode(identity), now()))
                    return item_id
                handle, sec_uid = data.get("handle", ""), data.get("sec_uid", "")
                if isinstance(handle, str):
                    handle = handle.strip()
                if handle != "" or sec_uid != "":
                    self.integration._bind_account(db, item_id, {"expected_revision": 1, "handle": handle, "sec_uid": sec_uid})
                return item_id
            if "idempotency_key" in data:
                return self._request(db, data["idempotency_key"], {"operation": "create_account", "data": data}, create)
            return create()

    def get_account(self, account_id):
        with self.connect() as db:
            return dict(self._account(db, account_id, require_active=False))

    def require_browser_account(self, account_id):
        account = self.get_account(account_id)
        if not self.channels.require(account["platform_id"]).browser_login:
            raise DomainError("当前渠道没有浏览器登录或后台入口", "channel_action_unavailable", 409)
        return account

    def complete_account_login(self, session_id, identity, *, generation=None, observed_at=None):
        """Save a verified browser identity and its reserved profile atomically."""
        with self.write() as db:
            session = db.execute("SELECT * FROM account_login_sessions WHERE id=?", (session_id,)).fetchone()
            if session is None:
                raise DomainError("本次添加账号不存在，请重新开始", "not_found", 404)
            if session["state"] == "saved":
                return json.loads(session["result"])
            if session["state"] not in {"waiting_login", "verifying"}:
                raise DomainError("本次添加已停止，登录结果未保存", "account_login_closed", 409)
            if generation is not None and session["generation"] != generation:
                raise DomainError("本次登录已重新开始，请继续等待当前窗口", "account_login_restarted", 409)
            handle, sec_uid = identity.get("handle", ""), identity.get("sec_uid", "")
            nickname = identity.get("nickname", "")
            if not isinstance(handle, str) or not isinstance(sec_uid, str) or not isinstance(nickname, str):
                raise DomainError("登录身份信息无效，请重新核对", "identity_unverifiable", 422)
            handle = handle.strip()
            if (not handle or len(handle) > 64 or len(sec_uid) > 256 or
                    any(c.isspace() or c in '/?#' for c in handle + sec_uid)):
                raise DomainError("尚未识别到当前账号的公开身份", "identity_unverifiable", 422)
            authorized = self.integration.config(db).get("accounts", [])
            central = next((item for item in authorized if sec_uid and item.get("sec_uid") == sec_uid), None)
            content = {"handle": handle, "sec_uid": sec_uid, "nickname": nickname[:200],
                       "avatar_url": normalize_avatar_url(identity.get("avatar_url")),
                       "central_account_id": central.get("id") if central else None,
                       "source": "browser_login", "bound_at": now()}
            self.integration.assert_unique_identity(db, session_id, content)
            name = (nickname.strip() or handle)[:200]
            observed_at = observed_at or now("milliseconds")
            activity = {"binding": account_login_binding(content), "status": "signed_in", "verified_at": observed_at}
            db.execute("INSERT INTO accounts(id,name,note,created_at,execution_device,login_observation) VALUES (?,?,?,?,?,?)",
                       (session_id, name, "", observed_at, self.device, encode(activity)))
            db.execute("INSERT INTO account_links VALUES(?,?,?)", (session_id, encode(content), observed_at))
            result = {"account_id": session_id, "message": "已登录并保存账号"}
            db.execute("UPDATE account_login_sessions SET state='saved',identity=?,result=?,updated_at=? WHERE id=?",
                       (encode(content), encode(result), now(), session_id))
            return result

    def record_account_login_observation(self, account_id, observation):
        with self.write() as db:
            row = db.execute("SELECT login_observation FROM accounts WHERE id=? AND trashed_at IS NULL", (account_id,)).fetchone()
            if row is None:
                return
            identity = account_identity(db, account_id)
            if account_login_binding(identity) != observation["binding"]:
                return
            current = saved_login_activity(row["login_observation"], identity)
            if current != observation and (not current or current["verified_at"] <= observation["verified_at"]):
                db.execute("UPDATE accounts SET login_observation=? WHERE id=?", (encode(observation), account_id))

    def refresh_account_metadata(self, account_id, identity):
        """Refresh public presentation only for the same observed login identity."""
        if not isinstance(identity, dict):
            raise DomainError("当前账号公开信息无效", "identity_unverifiable", 422)
        with self.write() as db:
            row = self._row(db, "accounts", account_id)
            current = self.integration.identity(db, account_id)
            handle = identity.get("handle")
            if (not isinstance(handle, str) or not current.get("handle")
                    or handle.strip().casefold() != current["handle"].casefold()
                    or current.get("sec_uid") and identity.get("sec_uid") != current["sec_uid"]):
                raise DomainError("当前登录账号的抖音号与保存记录不一致", "identity_mismatch", 409)
            nickname = identity.get("nickname")
            if not isinstance(nickname, str) or len(nickname) > 200:
                raise DomainError("当前账号昵称无效", "identity_unverifiable", 422)
            updated = dict(current)
            if nickname.strip():
                updated["nickname"] = nickname.strip()
            avatar = normalize_avatar_url(identity.get("avatar_url"))
            if avatar:
                updated["avatar_url"] = avatar
            name = updated.get("nickname") or row["name"]
            if updated != current or name != row["name"]:
                stamp = now()
                db.execute("UPDATE account_links SET content=?,updated_at=? WHERE account_id=?", (encode(updated), stamp, account_id))
                db.execute("UPDATE accounts SET name=?,revision=revision+1,updated_at=? WHERE id=?", (name, stamp, account_id))
            return {"id": account_id, "updated": updated != current or name != row["name"]}

    def update_account(self, item_id, data):
        with self.write() as db:
            def update():
                row = self._row(db, "accounts", item_id)
                self._revision(row, data)
                if "name" in data and data["name"] != row["name"]:
                    raise DomainError("账号昵称由抖音登录信息同步", "account_name_readonly", 422, "name")
                note, status = data.get("note", row["note"]), data.get("status", row["status"])
                if not isinstance(note, str) or len(note) > 300 or status not in {"active", "disabled"}:
                    raise DomainError("账号备注或状态有误")
                if status == "active" and row["status"] == "disabled":
                    self.integration.assert_unique_identity(db, item_id, self.integration.identity(db, item_id), include_trash=False)
                updated_at = now() if (note, status) != (row["note"], row["status"]) else row["updated_at"]
                db.execute("UPDATE accounts SET note=?,status=?,revision=revision+1,updated_at=? WHERE id=?", (note, status, updated_at, item_id))
                if status == "disabled":
                    self._pause_account(db, item_id)
                return {"id": item_id, "revision": row["revision"] + 1}
            if "idempotency_key" in data:
                return self._request(db, data["idempotency_key"], {"operation": "update_account", "account_id": item_id, "data": data}, update)
            return update()

    def _pause_account(self, db, item_id):
        affected = [dict(row) for row in db.execute("SELECT id,status FROM tasks WHERE account_id=? AND status NOT IN ('cancelled','recorded') AND trashed_at IS NULL", (item_id,))]
        db.execute("UPDATE tasks SET status=CASE WHEN status IN ('ready','expired') THEN 'paused' ELSE status END,pause_requested=1,control_revision=control_revision+1 WHERE account_id=? AND status NOT IN ('cancelled','recorded') AND trashed_at IS NULL", (item_id,))
        return affected

    def add_drafts(self, contents):
        with self.write() as db:
            return self._add_drafts(db, contents)

    def preview_import_roots(self, sources):
        with self.connect() as db:
            db.execute("BEGIN")
            return {source: path for source, (_, path) in self.library.import_roots(db, sources).items()}

    def create_import_preview(self, uploads, key, produce, discard, *, origins=None):
        if key is None:
            return {"id": produce()["id"]}
        def fingerprint_item(name, body):
            if isinstance(body, bytes):
                return {"name": name, "size": len(body), "sha256": hashlib.sha256(body).hexdigest()}
            path = os.fspath(body)
            info = os.stat(path)
            return {"name": name, "size": info.st_size, "mtime_ns": info.st_mtime_ns, "local_path": path}

        fingerprint = {"operation": "create_import_preview", "files": [fingerprint_item(name, body) for name, body in uploads]}
        if origins and any(origins):
            fingerprint["origins"] = origins
        request_key = "import-preview:" + key
        def cached(db):
            result = self._cached_request(db, request_key, fingerprint)
            if result and db.execute("SELECT 1 FROM requests WHERE key=?", ("import:" + result["id"],)).fetchone():
                raise DomainError("这次导入已结束或过期，请重新选择素材", "import_closed", 409)
            return result
        with self.connect() as db:
            result = cached(db)
        if result is not None:
            return result
        preview_id = produce()["id"]
        registered = False
        try:
            with self.write() as db:
                result = cached(db) or self._request(db, request_key, fingerprint, lambda: {"id": preview_id})
            registered = result["id"] == preview_id
            return result
        finally:
            if not registered:
                discard(preview_id)

    def _add_drafts(self, db, contents, *, created_by_import=False, folder_id=USE_SOURCE_CATEGORY):
        ids = []
        for content in contents:
            self._register_assets(db, content.get("assets", []))
            content = self._content(db, content, {key: content[key] for key in ("title", "platform_title") if key in content})
            category_path = content.pop("category_path", [])
            item_id = identifier()
            created_at = now("microseconds")
            db.execute("INSERT INTO drafts(id,content,revision,updated_at,created_at) VALUES (?,?,1,?,?)", (item_id, encode(content), created_at, created_at))
            if folder_id is USE_SOURCE_CATEGORY:
                self.library.add_work(db, item_id, category_path, created_by_import=created_by_import)
            else:
                self.library.add_work_to_folder(db, item_id, folder_id)
            ids.append(item_id)
        return ids

    def commit_import(self, preview_id, groups, produce, categories=None, *, media=None, choices=None, folder_id=USE_SOURCE_CATEGORY):
        if categories is not None and not isinstance(categories, list):
            raise DomainError("分类列表格式有误", field="categories")
        fingerprint = {"operation": "import", "preview_id": preview_id, "groups": groups}
        if folder_id is not USE_SOURCE_CATEGORY:
            if media is None or categories is not None or not isinstance(groups, list) or len(groups) != 1:
                raise DomainError("指定保存目录时，本次只能新建一条作品", field="groups")
            if folder_id is not None and (not isinstance(folder_id, str) or not folder_id):
                raise DomainError("请选择有效的保存文件夹", field="folder_id")
            fingerprint["folder_id"] = folder_id
        if categories:
            fingerprint["categories"] = categories
        if choices:
            fingerprint["choices"] = choices
        request_key = "import:" + preview_id

        class ConcurrentReplay(Exception):
            """Roll back prepared files before returning a concurrent winner."""

        def prepared_import():
            with self.connect() as db:
                replay = self._cached_request(db, request_key, fingerprint)
                if replay is not None:
                    return replay
                if media is not None:
                    manifest = media.get_preview(preview_id)
                    decisions = {} if choices is None else choices
                    selected, before = resolve_import(self, db, manifest, groups, decisions)
            if media is None:
                prepared = list(produce())
            else:
                prepared = media.commit_selection(preview_id, [g for g, (mode, _) in zip(selected, before) if mode != "skip"])
                media.journal_prepared(preview_id)
            def action():
                if media is None:
                    for category in categories or []:
                        self.library.ensure_path(db, category, created_by_import=True)
                    ids = self._add_drafts(db, prepared, created_by_import=True)
                    db.executemany("INSERT INTO import_origins SELECT id,xuzuo_source_key(content) FROM drafts WHERE id=?",
                                   ((work_id,) for work_id in ids))
                    return {"ids": ids, "count": len(ids), "created": len(ids), "replaced": 0, "skipped": 0,
                            "items": [{"disposition": "created", "work_id": work_id} for work_id in ids]}
                selected, actions = resolve_import(self, db, manifest, groups, decisions)
                incoming_by_index = dict(zip((index for index, (mode, _) in enumerate(actions) if mode != "skip"),
                                             prepared, strict=True))
                new_paths = {index: incoming_by_index[index]["category_path"]
                             for index, (mode, _) in enumerate(actions) if mode == "create"}
                if folder_id is USE_SOURCE_CATEGORY:
                    folders = self.library.place_import_folders(db, categories, new_paths, media.source_placements(manifest, selected),
                                                               media.source_roots(manifest))
                else:
                    # A stable catalog ID selects the destination of a new work only.
                    folders = dict.fromkeys(new_paths, folder_id)
                media.promote_prepared()
                ids, replaced, skipped = [], 0, 0
                items = []
                old_files = set()
                for index, (mode, target) in enumerate(actions):
                    if mode == "skip":
                        skipped += 1
                        items.append({"disposition": "skipped", "work_id": target["id"] if target else None})
                        continue
                    incoming = incoming_by_index[index]
                    if mode == "create":
                        ids.extend(self._add_drafts(db, [incoming], folder_id=folders[index]))
                        db.execute("INSERT INTO import_origins SELECT id,xuzuo_source_key(content) FROM drafts WHERE id=?",
                                   (ids[-1],))
                        items.append({"disposition": "created", "work_id": ids[-1]})
                        continue
                    old = json.loads(target["content"])
                    old_files.update(asset["file"] for asset in old["assets"] if asset.get("file"))
                    self._register_assets(db, incoming["assets"])
                    fields = ["assets", "kind", "source_path", "source_names", "original_name", "source_name", "raw_text", "filename_warnings"]
                    if mode == "media_and_copy":
                        fields.extend(("body", "tags", "music_category"))
                    content = self._content(db, {**old, **{key: incoming[key] for key in fields}}, {})
                    db.execute("UPDATE drafts SET content=?,revision=revision+1,updated_at=? WHERE id=?",
                               (encode(content), now("microseconds"), target["id"]))
                    ids.append(target["id"])
                    items.append({"disposition": "replaced", "work_id": target["id"]})
                    replaced += 1
                if old_files:
                    self.deletions.replaced_media(db, preview_id, old_files)
                return {"ids": ids, "count": len(ids), "created": len(ids)-replaced, "replaced": replaced,
                        "skipped": skipped, "items": items}
            with self.write() as db:
                replay = self._cached_request(db, request_key, fingerprint)
                if replay is not None:
                    raise ConcurrentReplay(replay)
                return self._request(db, request_key, fingerprint, action)

        try:
            with media.lock if media is not None else nullcontext(), media.preparing(preview_id) if media is not None else nullcontext():
                with media.transaction() if media is not None else nullcontext():
                    return prepared_import()
        except ConcurrentReplay as replay:
            return replay.args[0]

    def create_work(self, data):
        with self.write() as db:
            def create():
                content = self._content(db, {"is_demo": False}, data)
                item_id = identifier()
                created_at = now("microseconds")
                db.execute("INSERT INTO drafts(id,content,revision,updated_at,created_at) VALUES (?,?,1,?,?)", (item_id, encode(content), created_at, created_at))
                if "folder_id" in data:
                    self.library.add_work_to_folder(db, item_id, data["folder_id"])
                else:
                    self.library.add_work(db, item_id, data.get("category_path", []))
                return {"id": item_id, "revision": 1}
            if "idempotency_key" in data:
                return self._request(db, data["idempotency_key"], {"operation": "create_work", "data": data}, create)
            return create()

    def _update_draft(self, db, draft_id, data):
        row = self._row(db, "drafts", draft_id)
        self._revision(row, data)
        self._editable(db, draft_id)
        old = json.loads(row["content"])
        self._check_fixed_work_media(old, data)
        content = self._content(db, old, data)
        revision = self._persist_draft_content(db, draft_id, old, content, row["revision"])
        return {"id": draft_id, "revision": revision}

    @staticmethod
    def _persist_draft_content(db, draft_id, old, content, revision):
        if content != old:
            revision += 1
            db.execute("UPDATE drafts SET content=?,revision=?,updated_at=? WHERE id=?", (encode(content), revision, now("microseconds"), draft_id))
        return revision

    def update_draft(self, draft_id, data):
        with self.write() as db:
            if "idempotency_key" in data:
                return self._request(db, data["idempotency_key"], {"operation": "update_work", "work_id": draft_id, "data": data},
                                     lambda: self._update_draft(db, draft_id, data))
            return self._update_draft(db, draft_id, data)

    def copy_work(self, item_id, data=None):
        data = data or {}
        with self.write() as db:
            def create():
                row = self._row(db, "drafts", item_id)
                content = current_music_settings(json.loads(row["content"]))
                copied_id = identifier()
                created_at = now("microseconds")
                db.execute("INSERT INTO drafts(id,content,revision,updated_at,created_at) VALUES (?,?,1,?,?)", (copied_id, encode(content), created_at, created_at))
                self.library.add_work(db, copied_id, copy_from=item_id)
                return {"id": copied_id, "revision": 1}
            if "idempotency_key" in data:
                return self._request(db, data["idempotency_key"], {"operation": "copy_work", "work_id": item_id, "data": data}, create)
            return create()

    def merge_works(self, data):
        """Create a reviewed image work while retaining every original record."""
        with self.write() as db:
            def action():
                items, changes = data.get("items"), data.get("changes", {})
                if not isinstance(items, list) or len(items) < 2 or any(not isinstance(item, dict) for item in items):
                    raise DomainError("请选择至少两条图文作品合并")
                if not isinstance(changes, dict) or len({item.get("id") for item in items}) != len(items):
                    raise DomainError("合并内容有误或重复选择作品")
                sources = []
                for item in items:
                    row = self._row(db, "drafts", item.get("id"))
                    self._revision(row, item)
                    self._editable(db, row["id"])
                    content = current_music_settings(json.loads(row["content"]))
                    if content.get("kind") != "image" or not content.get("assets"):
                        raise DomainError("合并只支持含图片的图文作品，视频请单独投稿")
                    sources.append(content)
                for field in ("body", "tags"):
                    if len({encode(source.get(field, [] if field == "tags" else "")) for source in sources}) > 1 and field not in changes:
                        raise DomainError("所选作品文案不同，请选择采用哪份文案或重新填写", field=field)
                assets = {asset["id"]: asset for source in sources for asset in source["assets"]}
                order = data.get("asset_ids", list(assets))
                if not isinstance(order, list) or any(not isinstance(item, str) for item in order) or len(order) != len(set(order)) or set(order) != set(assets):
                    raise DomainError("请确认合并后的全部图片及顺序", field="asset_ids")
                previous = dict(sources[0])
                previous.update(assets=list(assets.values()), is_demo=any(source.get("is_demo") for source in sources), merged_from=[item["id"] for item in items])
                previous["merge_sources"] = [{"id": item["id"], "revision": item["expected_revision"], "snapshot": source} for item, source in zip(items, sources)]
                previous.update(source_name="", source_path="", original_name="")
                categories = {source["music_category"] for source in sources}
                if len(categories) == 1:
                    category = sources[0]["music_category"]
                else:
                    selected = changes.get("music_category")
                    if not isinstance(selected, str) or not selected.strip():
                        raise DomainError("所选作品的音乐分类不同，请选择合并稿使用的音乐分类", field="music_category")
                    category = music_category(selected)
                if "publication" not in changes:
                    raise DomainError("请选择合并稿的公开方式或抖音定时日期", field="publication")
                if len({source.get("account_id") for source in sources}) > 1:
                    previous["account_id"] = None
                previous["source_names"] = [name for source in sources for name in source.get("source_names", [source.get("source_name", source.get("title", ""))])]
                previous["raw_text"] = [source.get("raw_text", "") for source in sources]
                content = self._content(db, previous, {**changes, "music_category": category, "kind": "image", "asset_ids": order})
                item_id = identifier()
                created_at = now("microseconds")
                db.execute("INSERT INTO drafts(id,content,revision,updated_at,created_at) VALUES (?,?,1,?,?)", (item_id, encode(content), created_at, created_at))
                self.library.add_work(db, item_id, copy_from=items[0]["id"])
                return {"id": item_id, "revision": 1}
            return self._request(db, data.get("idempotency_key"), {"operation": "merge_works", **data}, action)

    def delete_draft(self, draft_id):
        with self.connect() as db:
            revision = self._row(db, "drafts", draft_id)["revision"]
        return self.recycle("works", draft_id, {"expected_revision": revision})

    def clear_examples(self):
        with self.write() as db:
            for row in db.execute("SELECT id,content FROM drafts").fetchall():
                if json.loads(row["content"]).get("is_demo"):
                    self.library.remove_work(db, row["id"])
                    db.execute("DELETE FROM drafts WHERE id=?", (row["id"],))

    def _cached_request(self, db, key, payload):
        if not isinstance(key, str) or not key.strip() or len(key) > 200:
            raise DomainError("请提供本次操作的幂等标识", field="idempotency_key")
        fingerprint = hashlib.sha256(encode(payload).encode()).hexdigest()
        previous = db.execute("SELECT * FROM requests WHERE key=?", (key,)).fetchone()
        if previous:
            if previous["fingerprint"] != fingerprint:
                raise DomainError("该操作标识已用于不同内容，请重新预览", "idempotency_conflict", 409)
            return json.loads(previous["result"])
        return None

    def _request(self, db, key, payload, operation):
        previous = self._cached_request(db, key, payload)
        if previous is not None:
            return previous
        fingerprint = hashlib.sha256(encode(payload).encode()).hexdigest()
        result = operation()
        db.execute("INSERT INTO requests(key,fingerprint,result,created_at) VALUES (?,?,?,?)",
                   (key, fingerprint, encode(result), now()))
        return result

    def _queue(self, db, draft_id, expected_revision, planned_at=None, *, batch_id=None, authorize=False,
               defer_start=False, target_account_id=None, overrides=None, allow_content_overrides=False,
               placements=None, target_options=None):
        reject_local_schedule(planned_at)
        options = target_options or {}
        if "platform_id" in options:
            self.channels.require(options["platform_id"])
        changes = {} if overrides is None else overrides
        allowed = {"title", "platform_title", "body", "tags", "music_name", "music_category", "publication"}
        if not isinstance(changes, dict) or set(changes) - allowed:
            raise DomainError("本次投稿设置包含无效字段", field="overrides")
        if changes and not allow_content_overrides:
            raise DomainError("请先在作品库编辑并保存稿件，再安排发布账号", "work_content_readonly", 409,
                              field="overrides")
        # The arrangement window may only rename this one publication; the
        # work draft keeps its saved content.
        if set(changes) - {"title", "tags"}:
            raise DomainError("安排发布只能临时修改作品名称和标签", "work_content_readonly", 409,
                              field="overrides")
        if target_account_id is not None and (not isinstance(target_account_id, str) or not target_account_id):
            raise DomainError("请选择有效的目标账号", field="account_id")
        row = self._row(db, "drafts", draft_id)
        self._revision(row, {"expected_revision": expected_revision})
        content = current_music_settings(json.loads(row["content"]))
        if changes:
            content = self._content(db, content, changes)
        effective_account_id = target_account_id or content.get("account_id")
        if effective_account_id:
            self._require_legacy_reconciled(db, draft_id, effective_account_id)
            active = self._active(db, draft_id, effective_account_id)
            if active:
                message = "投稿已登记，发布进程尚未结束，请等待执行结束后再入队" if active["status"] in TERMINAL_TASKS else "此作品和目标账号已经加入队列，请先处理原计划"
                raise DomainError(message, "work_locked", 409)
        if target_account_id is not None:
            content = self._content(db, content, {"account_id": target_account_id})
        if content.get("is_demo") or any(asset.get("demo") or str(asset.get("url", "")).startswith("/assets/") for asset in content.get("assets", [])):
            raise DomainError("示例作品不能发布，请先导入你的素材")
        if not content.get("account_id"):
            raise DomainError("请勾选作品对应的发布账号", field="account_id")
        account = self._account(db, content["account_id"])
        channel = self.channels.require(options.get("platform_id", account["platform_id"]))
        if account["platform_id"] != channel.platform_id:
            raise DomainError("所选渠道与账号归属不符", "platform_mismatch", 409, "platform_id")
        if account["execution_device"] and account["execution_device"] != self.device:
            raise DomainError("该账号属于另一台执行电脑", "device_mismatch", 409)
        if not content.get("assets"):
            raise DomainError("请为作品添加素材")
        # Freeze both platform fields. Old plans keep the exact values previously approved.
        channel.freeze_content(content)
        content.update(target_schedule(channel, content, options, self.clock(), self.device))
        content["publisher_identity"] = account_identity(db, account["id"])
        content["library_origin"] = (placements if placements is not None else self.library.placements(db)).get(
            draft_id, {"folder_id": None, "category_path": []})
        needs_choice = content["execution_method"] == "needs_choice"
        authorize = authorize and not needs_choice
        if authorize:
            self.require_channel_runtime(channel)
            channel.require_identity(content["publisher_identity"])
        authorize = authorize and not defer_start
        task_id = identifier()
        db.execute("INSERT INTO tasks(id,draft_id,revision,account_id,snapshot,status,planned_at,created_at,account_name) VALUES (?,?,?,?,?,'ready',NULL,?,?)", (task_id, draft_id, row["revision"], account["id"], encode(content), now(), account["name"]))
        db.execute("""UPDATE tasks SET batch_id=?,execution_authorized=?,platform_id=?,execution_method=?,local_due_at=?,
                      execution_device=?,status=?,last_error=? WHERE id=?""",
                   (batch_id, int(authorize), channel.platform_id, content["execution_method"], content["local_due_at"],
                    content["execution_device"], "paused" if needs_choice else "ready",
                    "待选择执行方式，请为此目标设置软件端定时或立即发布" if needs_choice else None, task_id))
        return {"id": task_id, "work_id": draft_id, "revision": row["revision"], "control_revision": 1,
                "execution_authorized": bool(authorize)}

    def queue(self, draft_id, expected_revision=None):
        with self.write() as db:
            row = self._row(db, "drafts", draft_id)
            return self._queue(db, draft_id, row["revision"] if expected_revision is None else expected_revision)["id"]

    def create_plan(self, data):
        reject_local_schedule(data.get("planned_at"))
        with self.write() as db:
            return self._request(db, data.get("idempotency_key"), {"operation": "create_plan", **data},
                                 lambda: self._queue(db, data.get("work_id"), data.get("expected_revision"), data.get("planned_at"),
                                                     target_account_id=data.get("account_id"), overrides=data.get("overrides"),
                                                     target_options=data))

    def save_and_queue(self, draft_id, data):
        reject_local_schedule(data.get("planned_at"))
        with self.write() as db:
            def action():
                result = self._update_draft(db, draft_id, {**data.get("changes", {}), "expected_revision": data.get("expected_revision")})
                start = data.get("start") is True
                batch_id = identifier() if start else None
                queued = self._queue(db, draft_id, result["revision"], data.get("planned_at"), batch_id=batch_id, authorize=start)
                if start:
                    self._save_batch(db, batch_id, [queued["id"]], start=True)
                return queued
            return self._request(db, data.get("idempotency_key"), {"operation": "save_and_queue", "work_id": draft_id, **data}, action)

    def _save_batch(self, db, batch_id, plan_ids, start, items=None):
        db.execute("INSERT OR IGNORE INTO publication_batches VALUES(?,?)", (batch_id, now()))
        if items:
            remember_targets(db, batch_id, items)
        if start and plan_ids:
            self._enable_execution(db, plan_ids)

    def batch_progress(self, batch_id):
        with self.connect() as db:
            db.execute("BEGIN")
            return batch_progress(db, batch_id)

    def publication_queue(self, section="processing", *, account_id=None, batch_id=None, work_id=None, state=None,
                          include_accounts=False, offset=0, limit=50, folder_path=None, folder_descendants=True,
                          include_folders=False, group_batches=False, expanded_group=None, member_offset=0, member_limit=50,
                          selected_ids=None):
        with self.connect() as db:
            db.execute("BEGIN")
            return publication_queue.read(self, db, section, account_id=account_id, batch_id=batch_id, work_id=work_id, state=state,
                                          include_accounts=include_accounts, offset=offset, limit=limit, folder_path=folder_path,
                                          folder_descendants=folder_descendants, include_folders=include_folders, group_batches=group_batches,
                                          expanded_group=expanded_group, member_offset=member_offset, member_limit=member_limit,
                                          selected_ids=selected_ids)

    def act_on_queue_entry(self, task_id, action, data):
        change = {"begin-edit": publication_queue.begin_edit, "save-edit": publication_queue.save_edit,
                  "confirm-received": publication_queue.confirm_received}[action]
        with self.write() as db:
            return self._request(db, data.get("idempotency_key"),
                                 {"operation": action, "task_id": task_id, "data": data},
                                 lambda: change(self, db, task_id, data))

    def remove_queue_entries(self, data):
        items = self._plan_selection(data)
        with self.write() as db:
            def apply():
                results = []
                for item in items:
                    try:
                        result = publication_queue.remove(self, db, item, now())
                    except DomainError as exc:
                        results.append({"id": item["id"], "ok": False, "error": str(exc), "code": exc.code})
                    else:
                        results.append({**result, "ok": True})
                return self._plan_results(results)
            return self._request(db, data.get("idempotency_key"), {"operation": "remove_queue_entries", "items": items}, apply)

    def cancel_queue_entries(self, data):
        items = self._plan_selection(data)
        with self.write() as db:
            def apply():
                results = []
                for item in items:
                    try:
                        results.append(publication_queue.cancel(self, db, item))
                    except DomainError as exc:
                        results.append({"id": item["id"], "ok": False, "error": str(exc), "code": exc.code})
                result = self._plan_results(results)
                skipped = sum(bool(item.get("skipped")) for item in results)
                return {**result, "skipped": skipped, "failed": result["failed"] - skipped}
            return self._request(db, data.get("idempotency_key"), {"operation": "cancel_queue_entries", "items": items}, apply)

    def _enable_execution(self, db, selected_ids, *, batch_id=None):
        """Reopen a stopped executor for precisely the plans selected in this write."""
        if not selected_ids and batch_id is None:
            return
        config = json.loads(db.execute("SELECT content FROM execution_settings WHERE id=1").fetchone()[0])
        if config["enabled"]:
            return
        if batch_id is None:
            placeholders = ",".join("?" for _ in selected_ids)
            unrelated, values = f"id NOT IN ({placeholders})", selected_ids
        else:
            unrelated, values = "COALESCE(batch_id,'')<>?", (batch_id,)
        db.execute(f"""UPDATE tasks SET execution_authorized=0,control_revision=control_revision+1
                       WHERE status IN ('ready','paused') AND execution_authorized=1 AND trashed_at IS NULL
                       AND {unrelated}""", values)
        config["enabled"] = True
        db.execute("UPDATE execution_settings SET content=? WHERE id=1", (encode(config),))

    def create_batch(self, data, *, strict_targets=False):
        reject_local_schedule(data.get("planned_at"))
        if "targets" in data:
            return self._create_target_batch(data, strict_targets=strict_targets)
        items = data.get("items")
        if not isinstance(items, list) or not 1 <= len(items) <= 500 or any(not isinstance(item, dict) or not isinstance(item.get("id"), str) or not item["id"] for item in items) or len({item.get("id") for item in items}) != len(items):
            raise DomainError("每轮请选择 1 至 500 条不同作品")
        for item in items:
            reject_local_schedule(item.get("planned_at"))
        start = data.get("start", True)
        if not isinstance(start, bool):
            raise DomainError("请选择保存计划或开始执行", field="start")
        with self.write() as db:
            def action():
                batch_id, results = batch_identifier(data, identifier), []
                native_arrangements.validate_chunk(db, batch_id, [], None, None, start)
                declare_intent(db, batch_id, {}, start, len(items))
                placements = self.library.placements(db)
                for item in items:
                    try:
                        queued = self._queue(db, item.get("id"), item.get("expected_revision"), batch_id=batch_id, authorize=start,
                                             placements=placements, target_options=item)
                        results.append({**queued, "id": item["id"], "task_id": queued["id"], "ok": True})
                    except DomainError as exc:
                        results.append({"id": item.get("id"), "ok": False, "error": str(exc), "code": exc.code})
                selected_ids = [item["task_id"] for item in results if item["ok"]]
                authorized = [item["task_id"] for item in results if item["ok"] and item.get("execution_authorized", start)]
                self._save_batch(db, batch_id, authorized, start, results)
                return {"batch_id": batch_id, "items": results, "succeeded": len(selected_ids), "failed": len(results) - len(selected_ids)}
            return self._request(db, data.get("idempotency_key"), {"operation": "create_batch", **data}, action)

    def _create_target_batch(self, data, *, strict_targets=False):
        targets = data.get("targets")
        if (not isinstance(targets, list) or not 1 <= len(targets) <= 500 or
                any(not isinstance(target, dict) or not isinstance(target.get("work_id"), str) or
                    not isinstance(target.get("account_id"), str) or not target["account_id"] for target in targets)):
            raise DomainError("每轮请选择 1 至 500 组作品与账号对应关系", field="targets")
        for target in targets:
            reject_local_schedule(target.get("planned_at"))
        pairs = {(target["work_id"], target["account_id"]) for target in targets}
        if len(pairs) != len(targets):
            raise DomainError("同一作品与账号不能在本轮重复安排", field="targets")
        start = data.get("start", False)
        if not isinstance(start, bool):
            raise DomainError("请选择保存计划或开始执行", field="start")
        with self.write() as db:
            def action():
                batch_id, results = batch_identifier(data, identifier), []
                if strict_targets:
                    native_arrangements.validate_chunk(db, batch_id, targets, data.get("chunk_offset"),
                                                       data.get("expected_targets"), start)
                else:
                    native_arrangements.validate_chunk(db, batch_id, [], None, None, False)
                complete = declare_intent(db, batch_id, data, start, len(targets), atomic_start=strict_targets)
                placements = self.library.placements(db)
                for target in targets:
                    result = {"id": target["work_id"], "work_id": target["work_id"], "account_id": target["account_id"]}
                    try:
                        if strict_targets:
                            if set(target) - {"work_id", "account_id", "expected_revision", "platform_id",
                                              "publication", "local_schedule", "local_due_at", "overrides"}:
                                raise DomainError("该项含有无法识别的发布选项，请重新确认渠道与排期", "unknown_target_option")
                            native_arrangements.validate_overrides(target.get("overrides"))
                        queued = self._queue(db, target["work_id"], target.get("expected_revision"), target.get("planned_at"),
                                             batch_id=batch_id, authorize=start, defer_start=complete is False,
                                             target_account_id=target["account_id"],
                                             overrides=target.get("overrides"), allow_content_overrides=strict_targets,
                                             placements=placements, target_options=target)
                        result.update(task_id=queued["id"], revision=queued["revision"], control_revision=1, ok=True,
                                      execution_authorized=queued.get("execution_authorized", start))
                    except DomainError as exc:
                        result.update(ok=False, error=str(exc), code=exc.code)
                    if isinstance(target.get("platform_id"), str) and target["platform_id"]:
                        result["platform_id"] = target["platform_id"]
                    if isinstance(target.get("publication"), dict):
                        result["publication"] = target["publication"]
                    if target.get("local_schedule") is True:
                        result["execution_method"] = "local_scheduled"
                        result["local_due_at"] = target.get("local_due_at") if isinstance(target.get("local_due_at"), str) else ""
                    results.append(result)
                selected = [result for result in results if result["ok"]]
                authorized = [result["task_id"] for result in selected if result["execution_authorized"]]
                if complete is None:
                    self._save_batch(db, batch_id, authorized, start, results)
                    granted = bool(authorized)
                else:
                    self._save_batch(db, batch_id, [], False, results)
                    if complete:
                        db.execute("UPDATE publication_batch_intents SET registration_complete=1 WHERE id=?", (batch_id,))
                    granted = self._finish_atomic_batch(db, batch_id, bool(authorized)) if complete and start else False
                return {"batch_id": batch_id, "items": results, "succeeded": len(selected),
                        "failed": len(results) - len(selected), "execution_authorized": granted}
            operation = "arrange_targets_v3" if strict_targets else "create_target_batch"
            return self._request(db, data.get("idempotency_key"), {**data, "operation": operation}, action)

    def _finish_atomic_batch(self, db, batch_id, authorized):
        prior = db.execute("""UPDATE tasks AS t SET execution_authorized=1,control_revision=control_revision+1
            WHERE t.batch_id=? AND t.status='ready' AND t.execution_authorized=0 AND t.control_revision=1
              AND t.cancel_requested=0 AND t.pause_requested=0 AND t.trashed_at IS NULL
              AND EXISTS(SELECT 1 FROM accounts a WHERE a.id=t.account_id AND a.status='active' AND a.trashed_at IS NULL)
              AND EXISTS(SELECT 1 FROM drafts d WHERE d.id=t.draft_id AND d.trashed_at IS NULL)""", (batch_id,))
        if not authorized and not prior.rowcount:
            return False
        self._enable_execution(db, (), batch_id=batch_id)
        return True

    def configure_execution(self, data):
        with self.write() as db:
            config = json.loads(db.execute("SELECT content FROM execution_settings WHERE id=1").fetchone()[0])
            if "enabled" in data:
                if not isinstance(data["enabled"], bool):
                    raise DomainError("请选择是否接领自动发布任务")
                config["enabled"] = data["enabled"]
                if data["enabled"]:
                    self.checkpoints.retry_cleanup(db)
            if "channel" in data:
                if data["channel"] not in {"msedge", "chrome"}:
                    raise DomainError("工作台统一使用 Chrome", field="channel")
            # Legacy clients may still send the old preference. It never
            # changes the browser used by a saved account environment.
            config["channel"] = "chrome"
            if "preview_enabled" in data:
                if not isinstance(data["preview_enabled"], bool):
                    raise DomainError("请选择是否显示执行预览", field="preview_enabled")
                config["preview_enabled"] = data["preview_enabled"]
            for minimum, maximum, limit in (("action_delay_min_ms", "action_delay_max_ms", 10000),
                                            ("post_delay_min_seconds", "post_delay_max_seconds", 3600)):
                for field in (minimum, maximum):
                    value = data.get(field, config[field])
                    if not isinstance(value, int) or isinstance(value, bool) or not 0 <= value <= limit:
                        raise DomainError(f"间隔需要为 0 至 {limit} 的整数", field=field)
                    config[field] = value
                if config[minimum] > config[maximum]:
                    raise DomainError("最短间隔不能大于最长间隔", field=minimum)
            if "post_delay_enabled" in data:
                if not isinstance(data["post_delay_enabled"], bool):
                    raise DomainError("请选择是否启用作品间隔", field="post_delay_enabled")
                config["post_delay_enabled"] = data["post_delay_enabled"]
            elif "post_delay_min_seconds" in data or "post_delay_max_seconds" in data:
                # Clients predating the switch explicitly configure the range.
                config["post_delay_enabled"] = config["post_delay_max_seconds"] > 0
            if not config["post_delay_enabled"] and (
                    "post_delay_enabled" in data or "post_delay_max_seconds" in data or "post_delay_min_seconds" in data):
                config["next_start_at"] = None
            db.execute("UPDATE execution_settings SET content=? WHERE id=1", (encode(config),))
        return config

    def start_plan(self, task_id, data):
        with self.write() as db:
            if "idempotency_key" in data:
                return self._request(db, data["idempotency_key"], {"operation": "start_plan", "task_id": task_id, "data": data},
                                     lambda: self._start_plan(db, task_id, data))
            return self._start_plan(db, task_id, data)

    @staticmethod
    def _require_claiming_stopped(db, data):
        applies = data.get("only_if_claiming_stopped", False)
        if not isinstance(applies, bool):
            raise DomainError("请指定有效的恢复条件", field="only_if_claiming_stopped")
        if applies and db.execute("SELECT json_extract(content,'$.enabled') FROM execution_settings WHERE id=1").fetchone()[0]:
            raise DomainError("执行器已经恢复接领，请刷新后重新选择", "claiming_state_changed", 409)

    def _start_plan(self, db, task_id, data, *, enable=True):
        if enable:
            self._require_claiming_stopped(db, data)
        reject_local_schedule(data.get("planned_at"))
        row = self._row(db, "tasks", task_id)
        self._revision(row, data, "control_revision")
        require_batch_registered(db, task_id)
        account = self._account(db, row["account_id"])
        if account["execution_device"] and account["execution_device"] != self.device:
            raise DomainError("该账号属于另一台执行电脑", "device_mismatch", 409)
        if row["status"] not in {"ready", "paused"}:
            if row["status"] == "cancelled":
                raise DomainError("该计划已取消，请回作品库重新创建发布计划", "state_conflict", 409)
            if row["status"] in UNCERTAIN_TASKS:
                raise DomainError("该计划已有提交操作，请先核对目标渠道是否收到稿件", "state_conflict", 409)
            raise DomainError("仅待开始或提交前暂停的计划可以开始", "state_conflict", 409)
        reject_local_schedule(row["planned_at"])
        self._require_legacy_reconciled(db, row["draft_id"], row["account_id"])
        self._ensure_no_submission(db, row)
        snapshot = json.loads(row["snapshot"])
        identity = snapshot.get("publisher_identity") or account_identity(db, row["account_id"])
        channel = self.channels.require(row["platform_id"])
        self.require_channel_runtime(channel)
        channel.require_identity(identity)
        self._execution_time(snapshot, self.clock())
        if (row["local_due_at"] and datetime.fromisoformat(row["local_due_at"]) <= self.clock()
                and not db.execute("SELECT 1 FROM execution_attempts WHERE task_id=?", (task_id,)).fetchone()):
            raise DomainError("本机执行时间已过，请确认补发或重新排期", "schedule_expired", 409)
        snapshot["publisher_identity"] = identity
        self.checkpoints.retry_cleanup(db, row["account_id"])
        batch_id = row["batch_id"] or identifier()
        db.execute("INSERT OR IGNORE INTO publication_batches VALUES(?,?)", (batch_id, now()))
        db.execute("""UPDATE tasks SET snapshot=?,batch_id=?,execution_authorized=1,status='ready',
                      pause_requested=0,phase=NULL,last_error=NULL,last_error_code=NULL,control_revision=control_revision+1 WHERE id=?""",
                   (encode(snapshot), batch_id, task_id))
        if enable:
            self._enable_execution(db, [task_id])
        result = {"id": task_id, "batch_id": batch_id, "status": "ready",
                  "control_revision": row["control_revision"] + 1,
                  "planned_at": row["planned_at"], "execution_authorized": True}
        db.execute("INSERT INTO changes(entity,entity_id,content,created_at) VALUES ('plan',?,?,?)",
                   (task_id, encode({"action": "start", "before": dict(row), "result": result}), now()))
        return result

    @staticmethod
    def _ensure_no_submission(db, row):
        if row["cancel_requested"] or db.execute("""SELECT 1 FROM execution_attempts
                WHERE task_id=? AND (status='running' OR submit_intent_at IS NOT NULL) LIMIT 1""",
                (row["id"],)).fetchone():
            raise DomainError("该计划已有执行、取消或提交记录，请先核对当前状态", "state_conflict", 409)

    @staticmethod
    def _plan_selection(data):
        items = data.get("items")
        if (not isinstance(items, list) or not items
                or any(not isinstance(item, dict) or not isinstance(item.get("id"), str) or not item["id"] for item in items)
                or len({item["id"] for item in items}) != len(items)):
            raise DomainError("请选择不同的计划", field="items")
        return items

    @staticmethod
    def _plan_results(items):
        succeeded = sum(item["ok"] for item in items)
        return {"items": items, "count": succeeded, "succeeded": succeeded, "failed": len(items) - succeeded}

    def batch_plan_action(self, action, data):
        if action == "clear-schedule":
            raise local_schedule_removed()
        if action != "start":
            raise DomainError("批量计划操作不存在", "not_found", 404)
        items = self._plan_selection(data)
        with self.write() as db:
            def apply():
                self._require_claiming_stopped(db, data)
                results = []
                for item in items:
                    try:
                        saved = self._start_plan(db, item["id"], item, enable=False)
                        results.append({**saved, "ok": True})
                    except DomainError as exc:
                        results.append({"id": item["id"], "ok": False, "error": str(exc), "code": exc.code, "field": exc.field})
                result = self._plan_results(results)
                self._enable_execution(db, [item["id"] for item in results if item["ok"]])
                batch_id = identifier()
                members = []
                for item in results:
                    task = db.execute("SELECT draft_id,account_id FROM tasks WHERE id=?", (item["id"],)).fetchone()
                    members.append({**item, "work_id": task["draft_id"] if task else item["id"],
                                    "account_id": task["account_id"] if task else "", "task_id": item["id"],
                                    "selection_key": item["id"]})
                self._save_batch(db, batch_id, [], False, members)
                result["batch_id"] = batch_id
                return result
            return self._request(db, data.get("idempotency_key"), {"operation": "batch_plan_action", "action": action, "data": data}, apply)

    def prepare_native_handoff(self):
        """Retire pre-cutover start grants once in this catalog generation."""
        with self.write() as db:
            db.execute("""CREATE TABLE IF NOT EXISTS workspace_handoffs(
                generation_id TEXT NOT NULL, interface TEXT NOT NULL, PRIMARY KEY(generation_id,interface))""")
            transition = (self.path.parent.name, "avalonia")
            if db.execute("SELECT 1 FROM workspace_handoffs WHERE generation_id=? AND interface=?", transition).fetchone():
                return 0
            # The launcher holds the workspace instance lock and has not started workers.
            # Settle dead owners in the catalog before checking for genuinely active work.
            self._recover_interrupted_execution(db)
            self.captures.recover_interrupted(db)
            self.integration.release_abandoned_sends(db)
            if self.checkpoints.has_active_operation(db) or db.execute("""SELECT
                EXISTS(SELECT 1 FROM tasks WHERE status IN ('running','submitting','cancelling')) OR
                EXISTS(SELECT 1 FROM collection_outbox WHERE sending_pid IS NOT NULL)""").fetchone()[0]:
                raise DomainError("原工作区还有投稿、截图或编辑页收尾任务，请待其处理后重试。", "workspace_busy", 409)
            disarmed = db.execute("""UPDATE tasks SET execution_authorized=0,control_revision=control_revision+1
                WHERE status IN ('ready','paused') AND execution_authorized<>0 AND trashed_at IS NULL
                  AND NOT EXISTS(SELECT 1 FROM receipts r WHERE r.task_id=tasks.id)
                  AND NOT EXISTS(SELECT 1 FROM execution_attempts e WHERE e.task_id=tasks.id
                                 AND (e.submit_intent_at IS NOT NULL OR e.status='uncertain'))
                  AND NOT EXISTS(SELECT 1 FROM publication_checkpoints c WHERE c.task_id=tasks.id AND c.state='fenced')""").rowcount
            db.execute("INSERT INTO workspace_handoffs VALUES(?,?)", transition)
            return disarmed

    def recover_execution(self):
        with self.write() as db:
            self._expire(db, interrupted=True)
            self._recover_interrupted_execution(db)
            self.checkpoints.retry_cleanup(db)

    def _recover_interrupted_execution(self, db):
        for attempt in db.execute("SELECT * FROM execution_attempts WHERE status='running'").fetchall():
            # A slow live owner may still be operating the platform. Keep
            # its exclusive slot until it finishes or its process exits.
            if owns_process(attempt["owner_pid"], attempt["owner_started_us"], attempt["heartbeat_at"], alive=process_alive):
                continue
            accepted = self._observed_execution_acceptance(db, attempt["task_id"], attempt["id"])
            if accepted is not None:
                db.execute("SAVEPOINT recover_accepted_execution")
                try:
                    parse_time(accepted.get("evidence", {}).get("observed_at"))
                    self._complete_execution(db, attempt["task_id"], attempt["id"], accepted)
                except DomainError:
                    db.execute("ROLLBACK TO recover_accepted_execution")
                else:
                    db.execute("RELEASE recover_accepted_execution")
                    continue
                db.execute("RELEASE recover_accepted_execution")
            status = "unknown" if attempt["submit_intent_at"] else "paused"
            db.execute("UPDATE tasks SET status=?,last_error=?,control_revision=control_revision+1 WHERE id=? AND status NOT IN ('cancelled','recorded')", (status, "上次执行中断，提交阶段需先核对" if status == "unknown" else "上次执行中断，请检查后恢复", attempt["task_id"]))
            db.execute("UPDATE execution_attempts SET status='interrupted',finished_at=? WHERE id=?", (now(), attempt["id"]))
        self.checkpoints.recover(db, process_alive)

    def checkpoint_update(self, checkpoint_id, lease_id, event, data):
        with self.write() as db:
            return self.checkpoints.update(db, checkpoint_id, lease_id, event, data)

    def owned_checkpoint(self, checkpoint_id, lease_id):
        with self.connect() as db:
            return self.checkpoints._descriptor(self.checkpoints._owned(db, checkpoint_id, lease_id))

    def checkpoint_status(self, checkpoint_id):
        with self.connect() as db:
            row = self.checkpoints._row(db, checkpoint_id)
            return self.checkpoints._descriptor(row) if row else None

    def checkpoint_cleanup_failed(self, checkpoint, code, *, uncertain=False):
        with self.write() as db:
            return self.checkpoints.cleanup_failed(db, checkpoint, code, uncertain=uncertain)

    def checkpoint_attention_message(self):
        from workbench.publication_checkpoints import CLEANUP_ATTENTION
        with self.connect() as db:
            entries = self.checkpoints.attention(db)
        return f"账号「{entries[0]['account_name']}」{CLEANUP_ATTENTION}" if entries else None

    def claim_checkpoint_recovery(self, *, recheck_owners=False):
        with self.connect() as db:
            pending = db.execute(f"""SELECT
                EXISTS(SELECT 1 FROM publication_checkpoints WHERE {CLEANUP_CHECKPOINT_SQL}
                    AND cleanup_failures<=? AND (cleanup_after IS NULL OR julianday(cleanup_after)<=julianday('now')))
                OR (? AND (EXISTS(SELECT 1 FROM execution_attempts WHERE status='running')
                           OR EXISTS(SELECT 1 FROM receipt_capture_jobs WHERE state='running')
                           OR EXISTS(SELECT 1 FROM publication_checkpoints WHERE lease_id IS NOT NULL)))""",
                                 (len(CLEANUP_DELAYS), recheck_owners)).fetchone()[0]
            if not pending:
                return None
        with self.write() as db:
            if recheck_owners:
                # A previous holder may still be exiting at startup. Retry in
                # the existing poll transaction without expiring scheduled work.
                self._recover_interrupted_execution(db)
                self.captures.recover_interrupted(db)
            return self.checkpoints.claim_recovery(db)

    def expire_missed_execution(self):
        """Recheck the requested platform day after a suspended worker resumes."""
        with self.write() as db:
            self._expire(db, interrupted=True)

    def _due_execution_candidates(self, db, current, platforms, *, first=False):
        platform_slots = ",".join("?" for _ in platforms)
        order = "ORDER BY t.local_due_at IS NULL,t.local_due_at,t.created_at,t.rowid LIMIT 1" if first else ""
        # A legacy plan can retain authorization after recycling or an attempted submission.
        return db.execute(f"""SELECT t.* FROM tasks t
            JOIN accounts a ON a.id=t.account_id JOIN drafts d ON d.id=t.draft_id
            WHERE t.status='ready' AND t.execution_authorized=1 AND t.planned_at IS NULL
            AND NOT EXISTS(SELECT 1 FROM catalog_recovery WHERE source='tasks' AND record_id=t.id)
            AND NOT EXISTS(SELECT 1 FROM catalog_recovery WHERE source='drafts' AND record_id=t.draft_id)
            AND (t.local_due_at IS NULL OR t.local_due_at<=?)
            AND t.platform_id IN ({platform_slots})
            AND t.trashed_at IS NULL AND d.trashed_at IS NULL AND a.trashed_at IS NULL AND a.status='active'
            AND NOT {INCOMPLETE_ATOMIC_BATCH}
            AND NOT EXISTS(SELECT 1 FROM publication_checkpoints c
                WHERE c.account_id=t.account_id AND {AWAITING_OPERATOR_SQL})
            AND NOT EXISTS(SELECT 1 FROM receipts r WHERE r.task_id=t.id)
            AND NOT EXISTS(SELECT 1 FROM execution_attempts e WHERE e.task_id=t.id
                AND (e.submit_intent_at IS NOT NULL OR e.status='uncertain'))
            {order}""", (current.isoformat(timespec="seconds"), *platforms))

    def _validate_execution_candidate(self, db, row, current):
        snapshot = current_music_settings(json.loads(row["snapshot"]))
        channel = self.channels.require(row["platform_id"])
        chosen = self._execution_time(snapshot, current)
        account = self._account(db, row["account_id"])
        if account["execution_device"] and account["execution_device"] != self.device:
            raise DomainError("该账号属于另一台执行电脑", "device_mismatch", 409)
        return channel, snapshot, chosen

    def has_due_execution(self, db):
        """Reserve the shared slot for due authorized work across the submission interval."""
        current = self.clock().astimezone(LOCAL_TIMEZONE)
        platforms = self.channels.runnable(self.browser_runtime_available())
        if not platforms:
            return False
        for row in self._due_execution_candidates(db, current, platforms):
            try:
                self._require_legacy_reconciled(db, row["draft_id"], row["account_id"])
                self._validate_execution_candidate(db, row, current)
            except DomainError:
                continue
            return True
        return False

    def claim_execution(self, *, browser_available=None):
        # Expiration also runs while dispatch is off. Preserve that side
        # effect for scheduled work without taking the writer slot when idle.
        with self.connect() as db:
            pending = db.execute("""SELECT 1 FROM tasks WHERE trashed_at IS NULL AND
                ((status='ready' AND (execution_authorized=1 OR execution_method IS NULL
                    OR execution_method IN ('platform_scheduled','local_scheduled')))
                OR (status='paused' AND execution_method='local_scheduled' AND local_due_at<=?)) LIMIT 1""",
                                 (self.clock().astimezone(LOCAL_TIMEZONE).isoformat(timespec="seconds"),)).fetchone()
            if pending is None:
                return None
        with self.write() as db:
            self._expire(db)
            current = self.clock().astimezone(LOCAL_TIMEZONE)
            config = json.loads(db.execute("SELECT content FROM execution_settings WHERE id=1").fetchone()[0])
            if not config["enabled"] or (config.get("next_start_at") and datetime.fromisoformat(config["next_start_at"]) > current):
                return None
            if self.checkpoints.has_active_operation(db, dispatch=True):
                return None
            platforms = self.channels.runnable(self.browser_runtime_available() if browser_available is None else browser_available)
            if not platforms:
                return None
            self._disarm_legacy_duplicates(db)
            row = self._due_execution_candidates(db, current, platforms, first=True).fetchone()
            if row is None:
                return None
            try:
                channel, snapshot, chosen = self._validate_execution_candidate(db, row, current)
            except DomainError as exc:
                status = "expired" if exc.code == "schedule_expired" else "paused"
                db.execute("UPDATE tasks SET status=?,execution_authorized=0,last_error=?,last_error_code=?,control_revision=control_revision+1 WHERE id=?",
                           (status, str(exc), exc.code, row["id"]))
                return None
            attempt_id = identifier()
            pid = os.getpid()
            db.execute("""INSERT INTO execution_attempts(id,task_id,account_id,status,phase,owner_pid,owner_started_us,
                heartbeat_at,started_at,platform_publish_at,platform_id)
                VALUES(?,?,?,'running','checking_identity',?,?,?,?,?,?)""",
                       (attempt_id, row["id"], row["account_id"], pid, process_started_us(pid), now(),
                        current.isoformat(timespec="seconds"), chosen, row["platform_id"]))
            db.execute("UPDATE tasks SET status='running',phase='checking_identity',last_error=NULL,snapshot=?,control_revision=control_revision+1 WHERE id=?",
                       (encode(snapshot), row["id"]))
            checkpoint = self.checkpoints.claim(db, row, attempt_id) if channel.browser_login else None
            options = {field: config[field] for field in DEFAULT_EXECUTION_SETTINGS if field not in {"enabled", "channel"}}
            return {**dict(row), "snapshot": snapshot, "attempt_id": attempt_id, "platform_publish_at": chosen,
                    "channel": config["channel"], "execution_options": options, "checkpoint": checkpoint}

    def _next_execution(self, db):
        config = json.loads(db.execute("SELECT content FROM execution_settings WHERE id=1").fetchone()[0])
        delay = random.randint(config["post_delay_min_seconds"], config["post_delay_max_seconds"]) if config["post_delay_enabled"] else 0
        config["next_start_at"] = (self.clock() + timedelta(seconds=delay)).isoformat(timespec="microseconds")
        db.execute("UPDATE execution_settings SET content=? WHERE id=1", (encode(config),))

    def advance_execution(self, task_id, attempt_id, phase):
        with self.write() as db:
            task = self._row(db, "tasks", task_id)
            attempt = db.execute("SELECT * FROM execution_attempts WHERE id=? AND task_id=? AND status='running'", (attempt_id, task_id)).fetchone()
            if attempt is None or task["status"] not in {"running", "submitting"}:
                raise DomainError("执行已被停止，保持当前计划状态", "execution_stopped", 409)
            self._account(db, task["account_id"])
            if task["cancel_requested"] or task["pause_requested"]:
                raise DomainError("计划收到停止请求", "execution_stopped", 409)
            if phase == "submitting" and attempt["submit_intent_at"]:
                raise DomainError("本次执行已尝试提交，请先核对平台结果", "submission_uncertain", 409)
            if phase == "submitting":
                self._require_legacy_reconciled(db, task["draft_id"], task["account_id"])
            chosen = None
            if phase in {"scheduling", "submitting"}:
                snapshot = json.loads(task["snapshot"])
                current = self.clock()
                intent = snapshot.get("publication") or {}
                method = snapshot.get("execution_method", intent.get("mode"))
                fixed = intent.get("time") if method == "platform_scheduled" else None
                if phase == "scheduling" and not fixed:
                    chosen = self._execution_time(snapshot, current)
                    db.execute("UPDATE execution_attempts SET platform_publish_at=? WHERE id=?", (chosen, attempt_id))
                else:
                    self._execution_time(snapshot, current, submitting=True)
                    chosen = attempt["platform_publish_at"]
                    if fixed or chosen:
                        self.channels.require(task["platform_id"]).check_selected_minute(chosen, current)
                    if fixed and datetime.fromisoformat(chosen).astimezone(LOCAL_TIMEZONE).strftime("%Y-%m-%dT%H:%M") != f"{intent['date']}T{fixed}":
                        raise DomainError("已领取的预约时刻与固定计划不一致，请重新核对", "schedule_expired", 409)
            if phase == "submitting":
                self.checkpoints.fence(db, task_id, attempt_id)
            db.execute("UPDATE execution_attempts SET phase=?,heartbeat_at=?,submit_intent_at=CASE WHEN ?='submitting' THEN ? ELSE submit_intent_at END WHERE id=?", (phase, now(), phase, now(), attempt_id))
            db.execute("UPDATE tasks SET phase=?,status=CASE WHEN ?='submitting' THEN 'submitting' ELSE status END WHERE id=?", (phase, phase, task_id))
            if phase == "scheduling":
                return {"platform_publish_at": chosen}

    def execution_should_cancel(self, task_id, attempt_id=None):
        with self.connect() as db:
            row = db.execute("""SELECT t.status,t.cancel_requested,t.pause_requested,a.status account_status,a.trashed_at
                FROM tasks t JOIN accounts a ON a.id=t.account_id WHERE t.id=? AND (? IS NULL OR EXISTS(
                    SELECT 1 FROM execution_attempts e WHERE e.id=? AND e.task_id=t.id AND e.status='running'))""",
                             (task_id, attempt_id, attempt_id)).fetchone()
            return not row or row["cancel_requested"] or row["pause_requested"] or row["status"] not in {"running", "submitting"} or row["account_status"] != "active" or row["trashed_at"]

    def execution_feedback(self, task_id):
        with self.connect() as db:
            row = db.execute("SELECT status,last_error FROM tasks WHERE id=?", (task_id,)).fetchone()
            return dict(row) if row else {}

    def heartbeat_execution(self, attempt_id):
        with self.write() as db:
            db.execute("UPDATE execution_attempts SET heartbeat_at=? WHERE id=? AND status='running'", (now(), attempt_id))
            self.checkpoints.heartbeat(db, attempt_id)

    @staticmethod
    def _account_recovery_hint(db, task, error_code):
        if error_code == "verification_required":
            return "该账号需要在创作者中心完成人工验证，本条尚未提交。验证完成后，请在发布队列继续所选稿件。"
        if error_code == "risk_limited":
            return "平台提示该账号操作频繁，本条尚未提交。请隔一段时间再继续，期间不要重复尝试。"
        if error_code in ACCOUNT_BROWSER_FAILURES:
            return "该账号的专用 Chrome 暂不可用，本条尚未执行。核对账号窗口后，请继续所选任务。"
        if error_code == "account_profile_missing":
            return "该账号的原登录档案不可用，本条尚未执行。请通过账号管理恢复并核验原登录环境。"
        if error_code == "editor_navigation_forbidden":
            return "创作者中心拒绝打开该账号的投稿页，本条尚未执行。请先核对账号权限和平台提示。"
        if error_code == "identity_mismatch":
            from workbench.evidence_queue import publisher_identity
            link = db.execute("SELECT content FROM account_links WHERE account_id=?", (task["account_id"],)).fetchone()
            if link is None:
                return None
            expected = account_login_binding(publisher_identity(json.loads(task["snapshot"]).get("publisher_identity")))
            current = account_login_binding(publisher_identity(json.loads(link["content"])))
            if any(expected) and expected == current:
                return "该账号专用 Chrome 的登录身份不匹配，本条尚未执行。请在账号管理核对登录后继续所选任务。"
        return None

    def fail_execution(self, task_id, attempt_id, message, *, uncertain=False, error_code=None):
        with self.write() as db:
            row = self._row(db, "tasks", task_id, True)
            attempt = db.execute("SELECT * FROM execution_attempts WHERE id=? AND task_id=?", (attempt_id, task_id)).fetchone()
            if attempt is None or attempt["status"] != "running":
                return
            uncertain = uncertain or bool(attempt["submit_intent_at"])
            if row["status"] == "recorded" and db.execute("SELECT 1 FROM receipts WHERE task_id=?", (task_id,)).fetchone():
                self.checkpoints.consume(db, task_id)
                db.execute("UPDATE execution_attempts SET status=?,finished_at=?,error=? WHERE id=?",
                           ("uncertain" if uncertain else "stopped", now(), message, attempt_id))
                self._next_execution(db)
                return
            self.checkpoints.finish(db, task_id, attempt_id, uncertain=uncertain)
            if not uncertain and (error_code in {"page_changed", "page_ambiguous"} or error_code in CHANNEL_FAILURE_NOTICES):
                other_channel = db.execute("SELECT 1 FROM tasks WHERE platform_id<>? AND status='ready' AND execution_authorized=1 AND trashed_at IS NULL LIMIT 1",
                                           (row["platform_id"],)).fetchone()
                if other_channel:
                    db.execute("""UPDATE tasks SET execution_authorized=0,control_revision=control_revision+1
                        WHERE platform_id=? AND status IN ('ready','paused') AND execution_authorized=1 AND trashed_at IS NULL""",
                        (row["platform_id"],))
                else:
                    config = json.loads(db.execute("SELECT content FROM execution_settings WHERE id=1").fetchone()[0])
                    config["enabled"] = False
                    db.execute("UPDATE execution_settings SET content=? WHERE id=1", (encode(config),))
                message += CHANNEL_FAILURE_NOTICES.get(error_code, "。本渠道页面适配需要核对，后续自动接领已暂停")
            if not uncertain and error_code == "login_required":
                db.execute("""UPDATE tasks SET status='paused',last_error=?,control_revision=control_revision+1
                    WHERE account_id=? AND id<>? AND status='ready' AND execution_authorized=1 AND trashed_at IS NULL""",
                           ("该账号尚未登录，请在账号管理重新登录后手动恢复发布计划", row["account_id"], task_id))
            if not uncertain and error_code in RISK_SIGNAL_CODES:
                # Keep the signal in the audit trail so repeated hits are visible.
                db.execute("INSERT INTO changes(entity,entity_id,content,created_at) VALUES ('account',?,?,?)",
                           (row["account_id"], encode({"action": "risk_signal", "code": error_code,
                                                       "platform_id": row["platform_id"], "task_id": task_id,
                                                       "message": message}), now()))
            account_recovery = (self._account_recovery_hint(db, row, error_code)
                                if not uncertain and not row["cancel_requested"] else None)
            if account_recovery:
                paused = db.execute("""UPDATE tasks SET status='paused',execution_authorized=0,last_error=?,last_error_code=?,
                    control_revision=control_revision+1 WHERE account_id=? AND platform_id=? AND id<>?
                    AND status='ready' AND execution_authorized=1 AND trashed_at IS NULL""",
                    (account_recovery, error_code, row["account_id"], row["platform_id"], task_id)).rowcount
                db.execute("UPDATE tasks SET execution_authorized=0 WHERE id=?", (task_id,))
                if paused:
                    message += f" 本账号另有 {paused} 条待执行稿件已暂停。"
            status = "reconciling" if uncertain and row["cancel_requested"] else "unknown" if uncertain else "cancelled" if row["cancel_requested"] else "paused"
            if status == "paused" and error_code in {"schedule_expired", "channel_capability_changed", "legacy_submission_unverified"}:
                if error_code == "schedule_expired":
                    status = "expired"
                db.execute("UPDATE tasks SET execution_authorized=0 WHERE id=?", (task_id,))
            if row["status"] not in TERMINAL_TASKS:
                db.execute("UPDATE tasks SET status=?,last_error=?,last_error_code=?,control_revision=control_revision+1 WHERE id=?", (status, message, error_code, task_id))
            db.execute("UPDATE execution_attempts SET status=?,finished_at=?,error=? WHERE id=?", ("uncertain" if uncertain else "stopped", now(), message, attempt_id))
            self._next_execution(db)

    def record_execution_diagnostic(self, task_id, attempt_id, diagnostic):
        from workbench.publisher_types import safe_publication_diagnostic
        facts = safe_publication_diagnostic(diagnostic)
        if not facts:
            return
        with self.write() as db:
            attempt = db.execute("SELECT phase,status FROM execution_attempts WHERE id=? AND task_id=?",
                                 (attempt_id, task_id)).fetchone()
            if attempt is None or attempt["status"] == "running":
                raise DomainError("执行结果尚未保存，诊断稍后记录", "execution_unsettled", 409)
            if db.execute("SELECT 1 FROM changes WHERE entity='execution_attempt' AND entity_id=?", (attempt_id,)).fetchone():
                return
            content = {"action": "failure_diagnostic", "phase": attempt["phase"],
                       "status": attempt["status"], "diagnostic": facts}
            db.execute("INSERT INTO changes(entity,entity_id,content,created_at) VALUES ('execution_attempt',?,?,?)",
                       (attempt_id, encode(content), now()))

    @staticmethod
    def _observed_execution_acceptance(db, task_id, attempt_id):
        row = db.execute("""SELECT json_extract(content,'$.result') FROM changes
            WHERE entity='plan' AND entity_id=?
              AND json_extract(content,'$.action')='observe-accepted-submission'
              AND json_extract(content,'$.attempt_id')=?
              AND json_type(content,'$.result')='object'
              AND json_type(content,'$.result.evidence')='object'
            ORDER BY id LIMIT 1""", (task_id, attempt_id)).fetchone()
        return json.loads(row[0]) if row and row[0] is not None else None

    @staticmethod
    def _require_accepting_execution(task, attempt):
        if attempt is None or attempt["status"] != "running":
            raise DomainError("本次执行归属已经改变，请先核对提交结果", "submission_uncertain", 409)
        if (not attempt["submit_intent_at"] or attempt["account_id"] != task["account_id"]
                or attempt["platform_id"] != task["platform_id"]):
            raise DomainError("本次执行缺少对应的提交记录，请先核对平台结果", "submission_uncertain", 409)

    def record_execution_acceptance(self, task_id, attempt_id, result):
        """Remember the observed platform acceptance without ending the editor's lease."""
        with self.write() as db:
            task = self._row(db, "tasks", task_id, True)
            attempt = db.execute("SELECT * FROM execution_attempts WHERE id=? AND task_id=?",
                                 (attempt_id, task_id)).fetchone()
            self._require_accepting_execution(task, attempt)
            if self._observed_execution_acceptance(db, task_id, attempt_id) is not None:
                return
            channel = self.channels.require(attempt["platform_id"])
            if not isinstance(result, dict):
                raise DomainError("渠道返回的受理证据无法识别，请核对本条投稿", "submission_uncertain", 409)
            evidence = channel.accepted_evidence(result)
            observed_at = parse_time(evidence.get("observed_at"))
            accepted = {"evidence": {"kind": evidence["kind"], "text": evidence["text"], "observed_at": observed_at},
                        "submitted_at": observed_at}
            music = result.get("selected_music")
            if isinstance(music, dict) and all(isinstance(music.get(key), str) and len(music[key]) <= 256
                                               for key in ("name", "category")):
                accepted["selected_music"] = {key: music[key] for key in ("name", "category")}
            content = {"action": "observe-accepted-submission", "attempt_id": attempt_id, "result": accepted}
            db.execute("INSERT INTO changes(entity,entity_id,content,created_at) VALUES ('plan',?,?,?)",
                       (task_id, encode(content), now()))

    def complete_execution(self, task_id, attempt_id, result):
        with self.write() as db:
            observed = self._observed_execution_acceptance(db, task_id, attempt_id)
            if observed is not None:
                result = {**(result if isinstance(result, dict) else {}), **observed}
            return self._complete_execution(db, task_id, attempt_id, result)

    def _complete_execution(self, db, task_id, attempt_id, result):
        task = self._row(db, "tasks", task_id, True)
        attempt = db.execute("SELECT * FROM execution_attempts WHERE id=? AND task_id=?", (attempt_id, task_id)).fetchone()
        previous = db.execute("SELECT * FROM receipts WHERE task_id=?", (task_id,)).fetchone()
        if attempt and attempt["status"] == "submitted" and previous:
            return {"id": previous["id"], "revision": previous["revision"]}
        self._require_accepting_execution(task, attempt)
        channel = self.channels.require(attempt["platform_id"])
        if not isinstance(result, dict):
            raise DomainError("渠道返回的受理证据无法识别，请核对本条投稿", "submission_uncertain", 409)
        evidence = channel.accepted_evidence(result)
        if previous:
            # A user may have already confirmed successful submission while
            # this publisher was waiting for its platform response. Preserve
            # their receipt and its single notification, and release only
            # the outstanding execution ownership on the late success.
            self.checkpoints.consume(db, task_id)
            db.execute("UPDATE execution_attempts SET status='submitted',phase='submitted',finished_at=? WHERE id=?", (now(), attempt_id))
            self._next_execution(db)
            return {"id": previous["id"], "revision": previous["revision"]}
        snapshot = current_music_settings(json.loads(task["snapshot"]))
        url = result.get("url") or ""
        try:
            parsed = urlsplit(url) if isinstance(url, str) and len(url) <= 2000 else None
            if not parsed or parsed.scheme != "https" or not parsed.hostname or parsed.username or parsed.password:
                url = ""
        except ValueError:
            url = ""
        try:
            observed_at = parse_time(evidence.get("observed_at") or result.get("submitted_at") or self.clock().isoformat())
        except DomainError:
            observed_at = now()
        try:
            submitted_at = parse_time(result.get("submitted_at") or observed_at)
        except DomainError:
            submitted_at = observed_at
        requested = snapshot.get("missed_schedule", snapshot)
        content = self._receipt_content({"platform_id": channel.platform_id, "requested_publish_date": requested.get("publication", {}).get("date")}, {"url": url, "submitted_at": submitted_at, "status": "submitted", "platform_publish_at": attempt["platform_publish_at"]})
        content.update(source="platform", snapshot=snapshot, account_id=task["account_id"], account_name=task["account_name"],
                       screenshots=[], submission_evidence={**evidence, "observed_at": observed_at}, actual_music=result.get("selected_music"),
                       execution_method=snapshot.get("execution_method", snapshot.get("publication", {}).get("mode", "immediate")),
                       local_due_at=requested.get("local_due_at"))
        post_id = channel.post_id({**result, "url": url})
        if post_id:
            content["platform_post_id"] = post_id
        receipt_id = self._insert_receipt(db, task, content)
        self.captures.record_submission(db, task, content, receipt_id)
        self.checkpoints.consume(db, task_id)
        db.execute("UPDATE tasks SET status='recorded',phase='submitted',last_error=NULL,control_revision=control_revision+1 WHERE id=?", (task_id,))
        db.execute("UPDATE execution_attempts SET status='submitted',phase='submitted',finished_at=? WHERE id=?", (now(), attempt_id))
        self._next_execution(db)
        return {"id": receipt_id, "revision": 1}

    def task_action(self, item_id, action, data):
        if action in {"reschedule", "clear-schedule"}:
            raise local_schedule_removed()
        with self.write() as db:
            if "idempotency_key" in data:
                return self._request(db, data["idempotency_key"], {"operation": "task_action", "task_id": item_id, "action": action, "data": data},
                                     lambda: self._task_action(db, item_id, action, data))
            return self._task_action(db, item_id, action, data)

    def _task_action(self, db, item_id, action, data):
        if action in {"reschedule", "clear-schedule"}:
            raise local_schedule_removed()
        self._expire(db, task_id=item_id if action == "cancel" else None)
        row = self._row(db, "tasks", item_id, action == "restore")
        self._revision(row, data, "control_revision")
        if action in {"publish-now", "resume"}:
            require_batch_registered(db, item_id)
        if action == "publish-now":
            self._require_claiming_stopped(db, data)
        status, planned = row["status"], row["planned_at"]
        if action == "requeue-unsent":
            require_batch_registered(db, item_id)
            if not db.execute(f"SELECT 1 FROM tasks t WHERE t.id=? AND {publication_queue.CAN_REQUEUE_UNSENT}",
                              (item_id,)).fetchone():
                raise DomainError("当前稿件无法重新入队，请刷新并检查此作品已有的发布安排", "state_conflict", 409)
            self._require_legacy_reconciled(db, row["draft_id"], row["account_id"])
            new_id = identifier()
            # The negative verification belongs to the old attempt. A new plan
            # gets the same frozen copy, account and schedule, without a start grant.
            db.execute("""INSERT INTO tasks(id,draft_id,revision,account_id,snapshot,status,planned_at,created_at,
                          account_name,batch_id,platform_id,execution_method,local_due_at,execution_device)
                          SELECT ?,draft_id,revision,account_id,snapshot,'ready',planned_at,?,
                          account_name,batch_id,platform_id,execution_method,local_due_at,execution_device
                          FROM tasks WHERE id=?""", (new_id, now(), item_id))
            db.execute("UPDATE tasks SET queue_removed_at=?,control_revision=control_revision+1 WHERE id=?", (now(), item_id))
            result = {"id": new_id, "status": "ready", "execution_authorized": False}
            db.execute("INSERT INTO changes(entity,entity_id,content,created_at) VALUES ('plan',?,?,?)",
                       (item_id, encode({"action": action, "result": result}), now()))
            return result
        if action in {"trash", "restore"}:
            return self._recycle(db, "tasks", row, action == "restore")
        if status == "recorded" and action == "resolve-not-submitted":
            legacy_review = publication_queue.reconcilable_legacy_task(self, db, item_id, data)
        else:
            legacy_review = None
        if status in TERMINAL_TASKS and legacy_review is None:
            raise DomainError("计划已经结束，不能继续执行此操作", "state_conflict", 409)
        cancel_requested = row["cancel_requested"]
        authorized, phase, last_error = row["execution_authorized"], row["phase"], row["last_error"]
        resolution = None
        if action == "resolve-not-submitted":
            if status not in {"unknown", "reconciling"} and legacy_review is None:
                raise DomainError("只有提交结果待核对的计划可以登记核对结论", "state_conflict", 409)
            if db.execute("SELECT 1 FROM execution_attempts WHERE task_id=? AND status='running'", (item_id,)).fetchone():
                raise DomainError("发布进程仍在结束本次提交，请等待执行停止后再确认未提交", "execution_active", 409)
            if data.get("confirmed") is not True:
                raise DomainError("请明确确认已核对且平台未收到投稿", field="confirmed")
            note = required_text(data.get("note"), "核对说明", 2000)
            resolution = {"source": "manual", "outcome": "not_submitted", "note": note, "observed_at": now()}
            if legacy_review is not None:
                resolution["attempt_id"] = legacy_review["received_attempt_id"]
                self._disarm_legacy_duplicates(db, row["draft_id"], row["account_id"])
            self.checkpoints.resolve_not_submitted(db, item_id)
            cancel_requested, status, authorized = 1, "cancelled", 0
        elif action in {"configure-schedule", "publish-now"}:
            if row["execution_method"] not in {"needs_choice", "local_scheduled"} or status not in {"ready", "paused", "expired"}:
                raise DomainError("当前计划无法调整本机执行时间", "state_conflict", 409)
            if row["execution_authorized"] and status != "expired":
                raise DomainError("已开始的计划请先取消，再调整本机执行时间", "state_conflict", 409)
            if action == "publish-now":
                self._require_legacy_reconciled(db, row["draft_id"], row["account_id"])
            self._ensure_no_submission(db, row)
            account = self._account(db, row["account_id"])
            if account["execution_device"] and account["execution_device"] != self.device:
                raise DomainError("该账号属于另一台执行电脑", "device_mismatch", 409)
            channel = self.channels.require(row["platform_id"])
            snapshot = json.loads(row["snapshot"])
            if action == "publish-now":
                if status != "expired" or row["execution_method"] != "local_scheduled":
                    raise DomainError("仅错过的本机定时计划可以补发", "state_conflict", 409)
                self.require_channel_runtime(channel)
                channel.require_identity(snapshot["publisher_identity"])
                snapshot["missed_schedule"] = {key: snapshot.get(key) for key in ("publication", "local_due_at", "execution_device")}
                options = {"publication": {"mode": "immediate"}}
            else:
                options = data
            snapshot.update(target_schedule(channel, snapshot, options, self.clock(), self.device))
            if action == "publish-now":
                snapshot["schedule_authorization_source"] = "confirmed_catch_up"
            authorized = int(action == "publish-now")
            status = "paused" if snapshot["execution_method"] == "needs_choice" else "ready"
            phase, last_error = None, "待选择执行方式" if status == "paused" else None
            db.execute("UPDATE tasks SET snapshot=?,execution_method=?,local_due_at=?,execution_device=?,last_error_code=NULL WHERE id=?",
                       (encode(snapshot), snapshot["execution_method"], snapshot["local_due_at"], snapshot["execution_device"], item_id))
            if authorized:
                self._enable_execution(db, [item_id])
        elif action == "cancel":
            cancel_requested = 1
            authorized = 0
            if status in UNCERTAIN_TASKS:
                status = "reconciling"
            elif status in {"ready", "paused", "expired"}:
                submitted = db.execute("""SELECT
                    EXISTS(SELECT 1 FROM execution_attempts WHERE task_id=? AND (submit_intent_at IS NOT NULL OR status='uncertain')) OR
                    EXISTS(SELECT 1 FROM publication_checkpoints WHERE task_id=? AND state='fenced')""", (item_id, item_id)).fetchone()[0]
                status = "reconciling" if submitted else "cancelled"
            else:
                status = "cancelling"
        elif action == "pause":
            if status not in {"ready", "paused"}:
                raise DomainError("当前阶段不能直接暂停", "state_conflict", 409)
            status = "paused"
        elif action == "resume":
            self._account(db, row["account_id"])
            if status != "paused":
                raise DomainError("仅暂停计划可以恢复；过期计划请取消后调整作品的预约日期并重建", "state_conflict", 409)
            reject_local_schedule(planned)
            self._require_legacy_reconciled(db, row["draft_id"], row["account_id"])
            self._ensure_no_submission(db, row)
            self._execution_time(json.loads(row["snapshot"]), self.clock())
            if row["local_due_at"] and datetime.fromisoformat(row["local_due_at"]) <= self.clock():
                raise DomainError("本机执行时间已过，请重新排期", "schedule_expired", 409)
            self.checkpoints.retry_cleanup(db, row["account_id"])
            status = "ready"
            phase = last_error = None
        else:
            raise DomainError("操作不存在", "not_found", 404)
        db.execute("UPDATE tasks SET status=?,planned_at=?,cancel_requested=?,pause_requested=0,execution_authorized=?,phase=?,last_error=?,control_revision=control_revision+1 WHERE id=?",
                   (status, planned, cancel_requested, authorized, phase, last_error, item_id))
        message = "先核对是否已经提交；完成核对前作品仍锁定" if status == "reconciling" else "操作已保存"
        result = {"id": item_id, "status": status, "control_revision": row["control_revision"] + 1,
                  "planned_at": planned, "execution_authorized": bool(authorized), "message": message}
        db.execute("INSERT INTO changes(entity,entity_id,content,created_at) VALUES ('plan',?,?,?)", (item_id, encode({"action": action, "before": dict(row), "result": result, "resolution": resolution}), now()))
        return result

    def cancel_task(self, task_id, data=None):
        if data is None:
            with self.connect() as db:
                data = {"expected_revision": self._row(db, "tasks", task_id)["control_revision"]}
        return self.task_action(task_id, "cancel", data)

    def update_task(self, task_id, status):
        if status not in {"ready", "paused"}:
            raise DomainError("任务状态有误")
        with self.connect() as db:
            revision = self._row(db, "tasks", task_id)["control_revision"]
        return self.task_action(task_id, "resume" if status == "ready" else "pause", {"expected_revision": revision})

    def _trash_blockers(self, db):
        """Resolve ownership in the same SQLite transaction as state or recycling."""
        blockers = {}

        def block_related(rows, code, message):
            for row in rows:
                for table, column in (("accounts", "account_id"), ("drafts", "work_id"),
                                      ("tasks", "task_id"), ("receipts", "receipt_id")):
                    if row[column]:
                        blockers.setdefault((table, row[column]), (code, message))

        # A receipt entered by hand can mark a plan as recorded before the live
        # publisher has finished. Its attempt still owns all four records.
        publications = db.execute("""WITH busy(task_id) AS (
            SELECT task_id FROM execution_attempts WHERE status='running'
            UNION SELECT id FROM tasks WHERE status IN ('running','submitting','unknown','reconciling','cancelling')
            UNION SELECT e.task_id FROM execution_attempts e JOIN tasks t ON t.id=e.task_id
                WHERE (e.submit_intent_at IS NOT NULL OR e.status='uncertain') AND t.status NOT IN ('cancelled','recorded'))
            SELECT t.account_id,t.draft_id AS work_id,t.id AS task_id,r.id AS receipt_id FROM busy
            JOIN tasks t ON t.id=busy.task_id LEFT JOIN receipts r ON r.task_id=t.id""")
        block_related(publications, "execution_active", "关联发布仍在执行或提交结果待核对，请先处理发布计划")

        checkpoints = db.execute("""SELECT c.account_id,c.work_id,c.task_id,r.id AS receipt_id
            FROM publication_checkpoints c LEFT JOIN receipts r ON r.task_id=c.task_id
            WHERE c.lease_id IS NOT NULL OR c.upload_pending=1
                OR (c.page_closed=0 AND (c.retired=1 OR c.state IN ('invalid','consumed')))""")
        block_related(checkpoints, "execution_active", "关联编辑页正在上传或收尾，请等待处理结束")

        captures = db.execute("""SELECT j.account_id,COALESCE(r.work_id,t.draft_id) AS work_id,r.task_id,j.receipt_id
            FROM receipt_capture_jobs j JOIN receipts r ON r.id=j.receipt_id LEFT JOIN tasks t ON t.id=r.task_id
            WHERE j.state='running'""")
        block_related(captures, "capture_running", "关联回执正在截图，请等待截图结束")
        # Only a collection the service is still running owns the record here. A
        # send in flight finishes on its own and the recycled source is skipped,
        # so it must not keep the recycle bin waiting.
        block_related(self.integration.active_collections(db, include_local_sends=False), "collection_running",
                      "关联回执正在采集联动，请等待本次处理结束")
        for entry in db.execute(publication_queue.LEGACY_REVIEW_ENTRIES):
            blockers.setdefault(("tasks", entry["id"]), ("legacy_submission_unverified", "旧投稿仍待核对，请核对平台结果后再回收计划"))

        # A waiting plan reserves its work. Recycling its account may still
        # pause it through _pause_account, with manual resumption after restore.
        for plan in db.execute("SELECT id,draft_id FROM tasks WHERE trashed_at IS NULL AND status NOT IN ('cancelled','recorded')"):
            blockers.setdefault(("tasks", plan["id"]), ("state_conflict", "活动计划必须先完成取消，才能放入回收站"))
            blockers.setdefault(("drafts", plan["draft_id"]), ("work_locked", "作品已锁定，请先完成取消关联计划再回收"))
        return blockers

    def _recycle(self, db, table, row, restore, *, blockers=None):
        if table == "library_folders":
            if not restore:
                raise DomainError("请从作品库选择需要回收的文件夹", "state_conflict", 409)
            return self.library.restore_tree(db, row)
        if table == "drafts" and restore:
            folder = db.execute("SELECT folder_id FROM library_placement WHERE work_id=?", (row["id"],)).fetchone()
            if folder:
                self.library.restore_auto_recycled_parent(db, folder["folder_id"])
        if table == "accounts" and restore:
            self.integration.assert_unique_identity(db, row["id"], self.integration.identity(db, row["id"]), include_trash=False)
        if not restore:
            if blockers is None:
                blockers = self._trash_blockers(db)
            blocker = blockers.get((table, row["id"]))
            if blocker:
                code, message = blocker
                raise DomainError(message, code, 409)
        revision = "control_revision" if table == "tasks" else "revision"
        stamp = self.catalog_timestamp()
        if restore and table in {"tasks", "receipts"}:
            db.execute("INSERT OR IGNORE INTO retained_history VALUES(?,?)", (table, row["id"]))
        if table == "accounts":
            db.execute("UPDATE accounts SET trashed_at=?,revision=revision+1,updated_at=? WHERE id=?",
                       (None if restore else stamp, stamp, row["id"]))
        else:
            db.execute(f"UPDATE {table} SET trashed_at=?,{revision}={revision}+1 WHERE id=?", (None if restore else stamp, row["id"]))
        result = {"id": row["id"], revision: row[revision] + 1}
        if table == "accounts" and not restore:
            result["affected_plans"] = self._pause_account(db, row["id"])
        return result

    def recycle(self, resource, item_id, data, restore=False, *, browsers=None):
        table = {"works": "drafts", "accounts": "accounts", "publication-plans": "tasks", "receipts": "receipts",
                 "library-folders": "library_folders"}.get(resource)
        if table is None:
            raise DomainError("对象类型有误")
        cleanup_empty_folders = False
        if table == "drafts" and not restore:
            cleanup_empty_folders = self._cleanup_empty_folders_option(data)
        check_window = browsers is not None and table == "accounts" and not restore
        with (browsers.lock if check_window else nullcontext()), self.write() as db:
            def change():
                row = self._row(db, table, item_id, restore)
                self._revision(row, data, "control_revision" if table == "tasks" else "revision")
                if restore and not row["trashed_at"]:
                    raise DomainError("记录未在回收站", "state_conflict", 409)
                if check_window and browsers.is_running(item_id):
                    raise DomainError("请先保存手工编辑的内容，并关闭这个账号的 Chrome 窗口，再回收账号。", "browser_open", 409)
                result = self._recycle(db, table, row, restore)
                if cleanup_empty_folders:
                    result["recycled_folder_count"] = self.library.recycle_emptied_work_folders(db, [item_id])
                return result
            if "idempotency_key" in data:
                return self._request(db, data["idempotency_key"], {"operation": "restore" if restore else "trash", "resource": resource, "id": item_id, "data": data}, change)
            return change()

    def save_settings(self, data):
        raise local_schedule_removed()

    @staticmethod
    def _cleanup_empty_folders_option(data):
        option = data.get("cleanup_empty_folders", False)
        if type(option) is not bool:
            raise DomainError("是否一并回收空文件夹须为布尔值", field="cleanup_empty_folders")
        return option

    def trash_works(self, data):
        return self._trash_items(data, "drafts")

    def trash_receipts(self, data):
        return self._trash_items(data, "receipts")

    def _trash_items(self, data, table):
        works = table == "drafts"
        label = "作品" if works else "发布记录"
        key = data.get("operation_id")
        if not isinstance(key, str) or not key.strip() or len(key) > 200:
            raise DomainError("请提供本次回收的操作标识", field="operation_id")
        items = data.get("items")
        if not isinstance(items, list) or not 1 <= len(items) <= 500:
            raise DomainError(f"每次请选择 1 至 500 条不同{label}", field="items")
        cleanup_empty_folders = works and self._cleanup_empty_folders_option(data)
        seen = set()
        for item in items:
            if (not isinstance(item, dict) or not isinstance(item.get("id"), str)
                    or not re.fullmatch(r"[a-f0-9]{32}", item["id"])
                    or type(item.get("expected_revision")) is not int or item["expected_revision"] < 1):
                raise DomainError(f"请选择带有有效标识和修订号的{label}", field="items")
            if item["id"] in seen:
                raise DomainError(f"同一{label}不能重复选择", field="items")
            seen.add(item["id"])
        with self.write() as db:
            def apply():
                blockers = self._trash_blockers(db)
                results = []
                for item in items:
                    db.execute("SAVEPOINT trash_item")
                    try:
                        row = self._row(db, table, item["id"])
                        self._revision(row, item)
                        saved = self._recycle(db, table, row, False, blockers=blockers)
                    except DomainError as exc:
                        db.execute("ROLLBACK TO trash_item")
                        results.append({"id": item["id"], "ok": False, "error": str(exc), "code": exc.code})
                    else:
                        results.append({**saved, "ok": True})
                    db.execute("RELEASE trash_item")
                response = {"results": results}
                if cleanup_empty_folders:
                    succeeded = [item["id"] for item in results if item["ok"]]
                    response["recycled_folder_count"] = self.library.recycle_emptied_work_folders(db, succeeded)
                return response
            request = {"operation": "trash_works" if works else "trash_receipts", "items": items}
            if cleanup_empty_folders:
                request["cleanup_empty_folders"] = True
            return self._request(db, key, request, apply)

    def restore_selection(self, data):
        from workbench.purge import RESOURCES, recycled_selection
        items = recycled_selection(data)
        with self.write() as db:
            def restore():
                positions = range(len(items))
                if any(item["resource"] == "library-folders" for item in items):
                    paths = self.library.folder_locations(db, include_trash=True)
                    positions = sorted(positions, key=lambda i: (0, len(paths.get(items[i]["id"], {}).get("category_path", [])))
                                       if items[i]["resource"] == "library-folders" else (1, 0))
                results = [None] * len(items)
                for index in positions:
                    item = items[index]
                    table = RESOURCES[item["resource"]]
                    db.execute("SAVEPOINT restore_item")
                    try:
                        row = self._row(db, table, item["id"], True)
                        if not row["trashed_at"]:
                            raise DomainError("这条记录已恢复", "not_recycled", 409)
                        self._revision(row, item, "control_revision" if table == "tasks" else "revision")
                        self._recycle(db, table, row, True)
                    except DomainError as exc:
                        db.execute("ROLLBACK TO restore_item")
                        results[index] = {**item, "ok": False, "error": str(exc), "code": exc.code}
                    else:
                        results[index] = {**item, "ok": True}
                    db.execute("RELEASE restore_item")
                return {"items": results}
            return self._request(db, data.get("idempotency_key"), {"operation": "restore_selection", "data": data}, restore)

    def schedule(self, data=None):
        raise local_schedule_removed()

    def _operations(self, previous, operations):
        result = {}
        for field, spec in operations.items():
            if field == "music_name":
                continue  # Older clients included an operation for every field.
            if field not in {"title", "body", "tags", "music_category", "platform_title", "publication", "account_id"} or not isinstance(spec, dict):
                raise DomainError("批量字段或操作有误")
            mode, value = spec.get("mode", "keep"), spec.get("value")
            if mode == "keep":
                continue
            if mode in {"set", "replace"}:
                result[field] = value
            elif mode == "clear":
                result[field] = [] if field == "tags" else None if field == "account_id" else {"mode": "immediate"} if field == "publication" else ""
            elif field == "tags" and mode in {"append", "remove"}:
                try:
                    old, value = normalize_tags(previous.get("tags", [])), normalize_tags(value)
                except ValueError as exc:
                    raise DomainError(str(exc), field="tags") from None
                result[field] = list(dict.fromkeys(old + value)) if mode == "append" else [tag for tag in old if tag not in value]
            else:
                raise DomainError("此字段不支持该批量操作")
        return result

    def batch_preview(self, data):
        items = data.get("items")
        if (not isinstance(items, list) or len(items) > 500 or (not items and "sheet_rows" not in data)
                or any(not isinstance(item, dict) or not isinstance(item.get("id"), str) for item in items)):
            raise DomainError("每批请选择 1 至 500 条作品")
        target_ids = {item["id"] for item in items}
        if len(target_ids) != len(items):
            raise DomainError("同一批次不能重复选择作品")
        sheet_rows, row_errors = sheet_selection(data["sheet_rows"], target_ids) if "sheet_rows" in data else (None, {})
        preview, commands = [], []
        with self.write() as db:
            for item in items:
                item_id = item.get("id")
                command = {"id": item_id, "expected_revision": item.get("expected_revision"), "changes": {}}
                try:
                    input_error = row_errors.get(item_id) or item.get("input_error")
                    if input_error:
                        raise DomainError(required_text(input_error, "表格行错误", 500), "mapping_row_error")
                    row = self._row(db, "drafts", item_id)
                    self._revision(row, item)
                    self._editable(db, item_id)
                    before = current_music_settings(json.loads(row["content"]))
                    changes = {**self._operations(before, data.get("operations", {})), **item.get("changes", {})}
                    changes.pop("music_name", None)
                    self._check_fixed_work_media(before, changes)
                    after = self._content(db, before, changes)
                    command["changes"] = changes
                    if "asset_ids" in changes or "asset_order" in changes:
                        # A pending command may add the first upload to a blank
                        # draft. Reserve those files until the preview is replayed.
                        command["reserved_media"] = [{"file": asset["file"]} for asset in after["assets"]]
                    preview.append({"id": item_id, "ok": True, "before": before, "after": after})
                except (DomainError, TypeError, KeyError) as exc:
                    preview.append({"id": item_id, "ok": False, "error": str(exc), "code": getattr(exc, "code", "invalid")})
                    command["preview_error"] = preview[-1]
                commands.append(command)
            preview_id = identifier()
            stored = commands if sheet_rows is None else {"commands": commands, "sheet_rows": sheet_rows}
            db.execute("INSERT INTO batch_previews VALUES (?,?,?)", (preview_id, encode(stored), now()))
        result = {"preview_id": preview_id, "items": preview}
        if sheet_rows is not None:
            result["sheet_rows"] = sheet_rows
        return result

    def batch_apply(self, data):
        preview_id, key = data.get("preview_id"), data.get("idempotency_key")
        if not isinstance(key, str) or not key:
            raise DomainError("请提供批次幂等标识")
        fingerprint = hashlib.sha256(encode({"operation": "batch", "preview_id": preview_id}).encode()).hexdigest()
        with self.write() as db:
            existing = db.execute("SELECT * FROM requests WHERE key=?", (key,)).fetchone()
            if existing:
                if existing["fingerprint"] != fingerprint:
                    raise DomainError("幂等标识已用于其他操作", "idempotency_conflict", 409)
                saved = json.loads(existing["result"])
                if not saved.get("pending"):
                    return saved
            row = db.execute("SELECT content FROM batch_previews WHERE id=?", (preview_id,)).fetchone()
            if row is None:
                raise DomainError("批量预览不存在，请重新预览", "not_found", 404)
            stored = json.loads(row[0])
            commands = stored["commands"] if isinstance(stored, dict) else stored
            db.execute("INSERT OR IGNORE INTO requests(key,fingerprint,result,created_at) VALUES (?,?,?,?)",
                       (key, fingerprint, encode({"pending": True}), now()))
        results = []
        for command in commands:
            with self.write() as db:
                previous = db.execute("SELECT result FROM batch_results WHERE preview_id=? AND item_id=?", (preview_id, command["id"])).fetchone()
                if previous:
                    result = json.loads(previous[0])
                elif command.get("preview_error"):
                    result = command["preview_error"]
                else:
                    try:
                        result = {**self._update_draft(db, command["id"], {**command["changes"], "expected_revision": command["expected_revision"]}), "ok": True}
                    except DomainError as exc:
                        result = {"id": command["id"], "ok": False, "error": str(exc), "code": exc.code}
                db.execute("INSERT OR IGNORE INTO batch_results VALUES (?,?,?)", (preview_id, command["id"], encode(result)))
                results.append(result)
        result = {"items": results, "succeeded": sum(item["ok"] for item in results), "failed": sum(not item["ok"] for item in results)}
        if isinstance(stored, dict):
            result["sheet_rows"] = stored["sheet_rows"]
        with self.write() as db:
            db.execute("UPDATE requests SET result=? WHERE key=? AND fingerprint=?", (encode(result), key, fingerprint))
            if any("reserved_media" in command for command in commands):
                for command in commands:
                    command.pop("reserved_media", None)
                db.execute("UPDATE batch_previews SET content=? WHERE id=?", (encode(stored), preview_id))
        return result

    def receipt_plan_cancelled(self, db, task_id):
        return bool(db.execute("""SELECT 1 FROM tasks WHERE id=? AND status='cancelled'
            UNION ALL SELECT 1 FROM receipts WHERE task_id=? AND plan_cancelled=1 LIMIT 1""", (task_id, task_id)).fetchone())

    def assert_receipt_plan_writable(self, db, task_id):
        if self.receipt_plan_cancelled(db, task_id):
            raise DomainError("计划已取消，回执历史只读", "state_conflict", 409)

    def _insert_receipt(self, db, task, content):
        receipt_id = identifier()
        db.execute("INSERT INTO receipts(id,task_id,content,created_at,work_id) VALUES(?,?,?,?,?)",
                   (receipt_id, task["id"], encode(content), now(), task["draft_id"]))
        self.integration.record_submission(db, task, content, receipt_id)
        return receipt_id

    def _record_confirmed_receipt(self, db, task):
        submitted = parse_time(task["received_attempt_at"])
        observed = parse_time(self.clock().isoformat())
        evidence = {"kind": "creator_center_user_confirmation", "observed_at": observed,
                    "attempt_id": task["received_attempt_id"], "submit_intent_at": submitted}
        if task["legacy_review_required"]:
            self._disarm_legacy_duplicates(db, task["draft_id"], task["account_id"])
        if task["receipt_id"]:
            # The audit confirms this attempt while preserving the older receipt and its delivery record.
            receipt = self._row(db, "receipts", task["receipt_id"], True)
            result = {key: receipt[key] for key in ("id", "revision", "attachments_revision")}
        else:
            snapshot = task["snapshot"]
            requested = snapshot.get("missed_schedule", snapshot)
            content = self._receipt_content(
                {"platform_id": task["platform_id"], "requested_publish_date": requested.get("publication", {}).get("date")},
                {"status": "submitted", "submitted_at": submitted, "platform_publish_at": task["received_appointment"]})
            content.update(source="manual", snapshot=snapshot, account_id=task["account_id"], account_name=task["account_name"],
                           screenshots=[], submission_evidence=evidence, submitted_at_source="submit_intent_at",
                           execution_method=task["execution_method"], local_due_at=requested.get("local_due_at"))
            if content["platform_publish_at"]:
                content["platform_publish_at_source"] = "submission_attempt"
            result = {"id": self._insert_receipt(db, task, content), "revision": 1, "attachments_revision": 1}
        self.checkpoints.consume(db, task["id"])
        db.execute("""UPDATE tasks SET status='recorded',phase='submitted',last_error=NULL,last_error_code=NULL,
            execution_authorized=0,control_revision=control_revision+1 WHERE id=?""", (task["id"],))
        db.execute("INSERT INTO changes(entity,entity_id,content,created_at) VALUES ('plan',?,?,?)",
                   (task["id"], encode({"action": "confirm-received", "before_status": task["status"],
                                       "receipt_id": result["id"], "evidence": evidence}), observed))
        return {**result, "control_revision": task["control_revision"] + 1, "state": "completed"}

    def save_receipt(self, data, *, require_existing=False):
        with self.write() as db:
            def save():
                task = self._row(db, "tasks", data.get("task_id"), True)
                self.assert_receipt_plan_writable(db, task["id"])
                previous = db.execute("SELECT * FROM receipts WHERE task_id=?", (task["id"],)).fetchone()
                if previous:
                    if previous["trashed_at"]:
                        raise DomainError("回执已在回收站，请先恢复", "state_conflict", 409)
                    self._revision(previous, data)
                    return self._receipt_text(db, previous, data)
                if require_existing:
                    raise DomainError("请从发布队列核对平台接收结果，再登记回执", "verified_receipt_required", 409)
                snapshot = json.loads(task["snapshot"])
                attempted = db.execute("SELECT platform_publish_at FROM execution_attempts WHERE task_id=? AND submit_intent_at IS NOT NULL ORDER BY started_at DESC,rowid DESC LIMIT 1", (task["id"],)).fetchone()
                if not attempted:
                    snapshot = current_music_settings(snapshot)
                requested = snapshot.get("missed_schedule", snapshot)
                defaults = {"platform_id": task["platform_id"], "requested_publish_date": requested.get("publication", {}).get("date"),
                            "execution_method": snapshot.get("execution_method", snapshot.get("publication", {}).get("mode", "immediate")),
                            "local_due_at": requested.get("local_due_at")}
                if attempted and attempted["platform_publish_at"]:
                    defaults["platform_publish_at"] = attempted["platform_publish_at"]
                content = self._receipt_content(defaults, data)
                content.update(source="manual", snapshot=snapshot, account_id=task["account_id"], account_name=task["account_name"], screenshots=[])
                item_id = self._insert_receipt(db, task, content)
                self.checkpoints.consume(db, task["id"])
                db.execute("UPDATE tasks SET status='recorded',phase='submitted',snapshot=?,last_error=NULL,control_revision=control_revision+1 WHERE id=?",
                           (encode(snapshot), task["id"]))
                return {"id": item_id, "revision": 1, "attachments_revision": 1}
            if "idempotency_key" in data:
                return self._request(db, data["idempotency_key"], {"operation": "save_receipt", "data": data}, save)
            return save()

    def _receipt_content(self, previous, data):
        content = dict(previous)
        for key in ("url", "published_at", "submitted_at", "platform_publish_at", "status", "note"):
            if key in data:
                content[key] = data[key]
        url = content.get("url", "")
        if not isinstance(url, str) or len(url) > 2000:
            raise DomainError("作品链接格式有误或超过 2000 字符", field="url")
        url = url.strip()
        parsed = urlsplit(url)
        if url and (parsed.scheme != "https" or not parsed.hostname or parsed.username or parsed.password):
            raise DomainError("作品链接需要有效的 HTTPS 地址", field="url")
        content["url"] = url
        target_id = self._receipt_target_id(previous)
        if target_id:
            changed_id = "platform_post_id" in data and str(data["platform_post_id"] or "") != target_id
            changed_url = "url" in data and url != (previous.get("url") or "").strip()
            if changed_id or (changed_url and self._receipt_target_id({**content, "platform_post_id": ""}) != target_id):
                raise DomainError("回执已关联固定作品，不能更换或清除作品链接", "receipt_target_readonly", 409, field="url")
        legacy_id = str(content.get("platform_post_id") or "")
        if legacy_id:
            resolved_id = self._receipt_target_id(content)
            if resolved_id:
                content["platform_post_id"] = resolved_id
        # published_at is the prototype's historical submission-time alias.
        submitted = data.get("submitted_at", data.get("published_at", content.get("submitted_at", content.get("published_at"))))
        content["submitted_at"] = content["published_at"] = parse_time(submitted)
        if content.get("submitted_at_source") == "submit_intent_at" and content["submitted_at"] != previous.get("submitted_at"):
            content.pop("submitted_at_source")
        if content.get("platform_publish_at"):
            if not self.channels.require(content.get("platform_id", "douyin")).platform_scheduling:
                raise DomainError("当前渠道不支持登记平台预约时间", field="platform_publish_at")
            content["platform_publish_at"] = parse_time(content["platform_publish_at"])
            requested = content.get("requested_publish_date")
            if requested and datetime.fromisoformat(content["platform_publish_at"]).date().isoformat() != requested:
                raise DomainError("平台预约时间须与请求公开日期一致", field="platform_publish_at")
        if (content.get("platform_publish_at_source") == "submission_attempt"
                and content.get("platform_publish_at") != previous.get("platform_publish_at")):
            content.pop("platform_publish_at_source")
        content.setdefault("status", "submitted")
        if content["status"] not in {"submitted", "reviewing", "public", "rejected", "unavailable"}:
            raise DomainError("作品状态有误", field="status")
        content.setdefault("note", "")
        if not isinstance(content["note"], str) or len(content["note"]) > 2000:
            raise DomainError("备注最多 2000 字", field="note")
        return content

    def _receipt_target_id(self, content):
        return self.channels.require(content.get("platform_id", "douyin")).post_id(content)

    @staticmethod
    def _missing_receipt_target(content):
        url = content.get("url")
        return (url is None or isinstance(url, str) and not url.strip()) and not POST_ID.fullmatch(str(content.get("platform_post_id") or ""))

    def _receipt_text(self, db, row, data):
        old = json.loads(row["content"])
        content = self._receipt_content(old, data)
        return self._commit_receipt_update(db, row, old, content)

    def _commit_receipt_update(self, db, row, old, content, *, target_repaired=False):
        db.execute("INSERT INTO changes(entity,entity_id,content,created_at) VALUES ('receipt',?,?,?)", (row["id"], encode(old), now()))
        db.execute("UPDATE receipts SET content=?,revision=revision+1 WHERE id=?", (encode(content), row["id"]))
        self.captures.receipt_changed(db, row["id"], target_repaired=target_repaired)
        self.integration.receipt_changed(db, row["id"])
        return {"id": row["id"], "revision": row["revision"] + 1, "attachments_revision": row["attachments_revision"]}

    def supply_receipt_link(self, item_id, data):
        if set(data) != {"url", "expected_revision", "idempotency_key"}:
            raise DomainError("补充链接只接受作品链接、修订号和操作标识", field="url")
        url = data["url"]
        if not isinstance(url, str) or not url.strip():
            raise DomainError("请填写完整的抖音作品页链接", "capture_link_invalid", 409, field="url")

        with self.write() as db:
            def supply():
                row = receipt_rows(db, item_id).fetchone()
                if row is None or row["trashed_at"]:
                    raise DomainError("记录不存在或已在回收站", "not_found", 404)
                old = json.loads(row["content"])
                if (old.get("platform_id", "douyin") != "douyin" or not (row["accepted"] or row["review"])
                        or self.receipt_plan_cancelled(db, row["task_id"])):
                    raise DomainError("仅已接收且仍有效的抖音回执可以补充链接", "receipt_link_unavailable", 409)
                self._revision(row, data)
                if not self._missing_receipt_target(old):
                    raise DomainError("回执已关联固定作品，不能更换或清除作品链接", "receipt_target_readonly", 409, field="url")
                # Old receipts could store a malformed, unusable ID without a URL.
                try:
                    target = capture_target({**old, "url": url, "platform_post_id": ""})
                except DomainError as exc:
                    raise DomainError(str(exc), exc.code, exc.status, field="url") from None
                content = {**old, "url": target["url"]}
                repaired = bool(old.get("platform_post_id"))
                if repaired:
                    content["platform_post_id"] = target["platform_post_id"]
                return self._commit_receipt_update(db, row, old, content, target_repaired=repaired)

            return self._request(db, data["idempotency_key"], {"operation": "supply_receipt_link", "receipt_id": item_id, "data": data}, supply)

    def update_receipt(self, item_id, data):
        with self.write() as db:
            def update():
                row = self._row(db, "receipts", item_id)
                self.assert_receipt_plan_writable(db, row["task_id"])
                self._revision(row, data)
                return self._receipt_text(db, row, data)
            if "idempotency_key" in data:
                return self._request(db, data["idempotency_key"], {"operation": "update_receipt", "receipt_id": item_id, "data": data}, update)
            return update()

    def receipt_by_task(self, task_id):
        with self.connect() as db:
            row = db.execute("SELECT * FROM receipts WHERE task_id=? AND trashed_at IS NULL", (task_id,)).fetchone()
            if row is None:
                raise DomainError("请先登记作品链接和状态", "not_found", 404)
            return {**dict(row), "content": json.loads(row["content"])}

    def receipt_attachments(self, item_id, data, added=None):
        with self.write() as db:
            return self._receipt_attachments(db, item_id, data, added)

    def _receipt_attachments(self, db, item_id, data, added):
        row = self._row(db, "receipts", item_id)
        self.assert_receipt_plan_writable(db, row["task_id"])
        expected = data.get("expected_attachments_revision")
        if not isinstance(expected, int) or isinstance(expected, bool):
            raise DomainError("请携带有效的截图修订号", field="expected_attachments_revision")
        if expected != row["attachments_revision"]:
            raise DomainError("截图已更新，请刷新后核对", "attachments_conflict", 409)
        content = json.loads(row["content"])
        if added is not None:
            self._register_assets(db, added)
            screenshots = content.get("screenshots", []) + added
        else:
            screenshots = self._assets(db, data.get("asset_ids", []))
        if any(not asset.get("mime", "").startswith("image/") for asset in screenshots):
            raise DomainError("回执附件只能使用图片")
        content["screenshots"] = screenshots
        db.execute("UPDATE receipts SET content=?,attachments_revision=attachments_revision+1 WHERE id=?", (encode(content), item_id))
        return {"id": item_id, "attachments_revision": row["attachments_revision"] + 1, "revision": row["revision"]}

    @staticmethod
    def _attachment_key(item_id, key):
        if not isinstance(key, str) or not 1 <= len(key) <= 100 or not key.isascii() or not key.replace("-", "").replace("_", "").isalnum():
            raise DomainError("截图操作编号无效，请重新选择截图", field="idempotency_key")
        return f"attachments:{item_id}:{key}"

    def attachment_result(self, item_id, key):
        with self.connect() as db:
            row = db.execute("SELECT result FROM requests WHERE key=?", (self._attachment_key(item_id, key),)).fetchone()
            return {"found": bool(row), **(json.loads(row["result"]) if row else {})}

    def upload_receipt_attachments(self, item_id, expected, key, uploads, media):
        key = self._attachment_key(item_id, key)
        manifest = [(name, len(body), hashlib.sha256(body).hexdigest()) for name, body in uploads]
        payload = {"revision": expected, "files": manifest}
        with self.connect() as db:
            previous = self._cached_request(db, key, payload)
        if previous is not None:
            return previous
        with media.transaction() as discard_created:
            assets = [media.save(name, body) for name, body in uploads]
            with self.write() as db:
                previous = self._cached_request(db, key, payload)
                if previous is None:
                    return self._request(db, key, payload, lambda: self._receipt_attachments(
                        db, item_id, {"expected_attachments_revision": expected}, assets))
            # A concurrent retry committed while this thread was decoding its private copy.
            discard_created()
            return previous
