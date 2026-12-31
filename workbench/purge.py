"""Permanent removal of recycled management objects and unshared owned files."""

from contextlib import closing, nullcontext
from datetime import datetime, timedelta, timezone
import hashlib
import json
import os
from pathlib import Path
import re
import sqlite3
import threading
import time
from uuid import uuid4
import zlib

from workbench.content_text import snapshot_title_label, work_label
from workbench.errors import DomainError
from workbench import retention


RESOURCES = {"accounts": "accounts", "works": "drafts", "publication-plans": "tasks", "receipts": "receipts",
             "library-folders": "library_folders"}
FILE_NAME = re.compile(r"[a-f0-9]{32}\.[a-z0-9]+")
TERMINAL = {"cancelled", "recorded"}


def recycled_selection(data):
    items = data.get("items")
    if not isinstance(items, list) or not items:
        raise DomainError("请先勾选回收站记录")
    seen = set()
    for item in items:
        if (not isinstance(item, dict) or not isinstance(item.get("resource"), str)
                or item["resource"] not in RESOURCES or not isinstance(item.get("id"), str)
                or not re.fullmatch(r"[a-f0-9]{32}", item["id"])
                or type(item.get("expected_revision")) is not int):
            raise DomainError("回收站选择缺少有效的对象或版本")
        key = item["resource"], item["id"]
        if key in seen:
            raise DomainError("同一条记录不能重复勾选")
        seen.add(key)
    return items


def encoded(value):
    return json.dumps(value, ensure_ascii=False, sort_keys=True)


def timestamp():
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def media_files(value):
    result = set()
    if isinstance(value, dict):
        filename = value.get("file")
        if isinstance(filename, str) and FILE_NAME.fullmatch(filename):
            result.add(filename)
        for key, child in value.items():
            if key in {"snapshot", "content"} and isinstance(child, str):
                try:
                    child = json.loads(child)
                except ValueError:
                    continue
            result.update(media_files(child))
    elif isinstance(value, list):
        for child in value:
            result.update(media_files(child))
    return result


def initialize_references(db):
    if db.execute("SELECT 1 FROM sqlite_master WHERE name='media_references'").fetchone():
        # Older versions counted historical JSON copies as additional file owners.
        if db.execute("SELECT 1 FROM sqlite_master WHERE name='ref_changes_INSERT'").fetchone():
            for event in ("INSERT", "UPDATE", "DELETE"):
                db.execute(f"DROP TRIGGER IF EXISTS ref_changes_{event}")
            db.execute("DELETE FROM media_references WHERE source='changes'")
        return
    db.execute("""CREATE TABLE media_references(source TEXT,source_id TEXT,owner TEXT,owner_id TEXT,file TEXT,
                PRIMARY KEY(source,source_id,file)) WITHOUT ROWID""")
    db.execute("CREATE INDEX references_by_file ON media_references(file)")
    owners = (("drafts", "content"), ("tasks", "snapshot"), ("receipts", "content"), ("batch_previews", "content"))
    for table, field in owners:
        def values(row):
            return f"'{table}', {row}.id, '{table}', {row}.id, files.value"
        db.execute(f"INSERT INTO media_references SELECT {values('r')} FROM {table} r,json_each(xuzuo_media_files(r.{field})) files")
        insert = f"INSERT INTO media_references SELECT {values('NEW')} FROM json_each(xuzuo_media_files(NEW.{field})) files;"
        remove = f"DELETE FROM media_references WHERE source='{table}' AND source_id=OLD.id;"
        for event, action in (("INSERT", insert), ("UPDATE", remove + insert), ("DELETE", remove)):
            when = f"UPDATE OF {field}" if event == "UPDATE" else event
            db.execute(f"CREATE TRIGGER ref_{table}_{event} AFTER {when} ON {table} BEGIN {action} END")
    # Compare the independent old and indexed readers once, before switching.
    expected = set()
    for table, field in owners:
        for (content,) in db.execute(f"SELECT {field} FROM {table}"):
            expected.update(media_files(json.loads(content)))
    if expected != {r[0] for r in db.execute("SELECT DISTINCT file FROM media_references")}:
        raise DomainError("升级时媒体引用核对失败，请保留原数据后重试", "migration_mismatch", 409)


class PermanentDeletions:
    def __init__(self, store):
        self.store = store
        self.cleanup_lock = threading.Lock()
        self.last_error = None
        self.stopped = threading.Event()
        self.thread = None
        self.browsers = None
        with store.write() as db:
            initialize_references(db)
            db.execute("""CREATE TABLE IF NOT EXISTS purge_previews(
                id TEXT PRIMARY KEY,resource TEXT NOT NULL,entity_id TEXT NOT NULL,
                fingerprint TEXT NOT NULL,created_at TEXT NOT NULL)""")
            db.execute("""CREATE TABLE IF NOT EXISTS trash_batch_previews(
                token TEXT PRIMARY KEY,selection TEXT NOT NULL,created_at TEXT NOT NULL)""")
            db.execute("""CREATE TABLE IF NOT EXISTS deletion_cleanup(
                id TEXT PRIMARY KEY,resource TEXT NOT NULL,entity_id TEXT NOT NULL,
                title TEXT NOT NULL,items TEXT NOT NULL,state TEXT NOT NULL,
                created_at TEXT NOT NULL,updated_at TEXT NOT NULL)""")
            db.execute("""CREATE INDEX IF NOT EXISTS pending_deletions ON deletion_cleanup(created_at)
                          WHERE state='pending'""")
            db.execute("""CREATE INDEX IF NOT EXISTS completed_deletion_age ON deletion_cleanup(julianday(updated_at))
                          WHERE state='done'""")
            db.execute("""CREATE TABLE IF NOT EXISTS deletion_history(
                id TEXT PRIMARY KEY, completed_at TEXT NOT NULL, record_zlib BLOB NOT NULL)""")
            db.execute("CREATE INDEX IF NOT EXISTS cleanup_archive_age ON deletion_history(julianday(completed_at))")
            db.execute("""CREATE TABLE IF NOT EXISTS unattached_uploads (
                asset_id TEXT PRIMARY KEY, file TEXT NOT NULL UNIQUE, uploaded_at TEXT NOT NULL)""")
            db.execute("CREATE INDEX IF NOT EXISTS unattached_upload_age ON unattached_uploads(uploaded_at)")
            db.execute("""CREATE TRIGGER IF NOT EXISTS upload_attached AFTER INSERT ON media_references
                          WHEN NEW.owner IN ('drafts','tasks','receipts')
                          BEGIN DELETE FROM unattached_uploads WHERE file=NEW.file; END""")
            db.execute("""CREATE TRIGGER IF NOT EXISTS upload_removed AFTER DELETE ON media_assets
                          BEGIN DELETE FROM unattached_uploads WHERE asset_id=OLD.id; END""")
            if "cleanup_id" not in {column["name"] for column in db.execute("PRAGMA table_info(unattached_uploads)")}:
                db.execute("ALTER TABLE unattached_uploads ADD COLUMN cleanup_id TEXT")
            retention.initialize(db)

    def retention_settings(self):
        with self.store.connect() as db:
            return retention.settings(db)

    def update_retention_settings(self, data):
        with self.store.write() as db:
            return retention.update(db, data)

    def start(self, browsers):
        self.browsers = browsers
        if self.thread is None:
            self.thread = threading.Thread(target=self._run, name="deleted-file-cleanup", daemon=True)
            self.thread.start()

    def stop(self):
        self.stopped.set()
        if self.thread is not None:
            self.thread.join(timeout=3)

    def _run(self):
        maintenance_at = 0
        while not self.stopped.is_set():
            maintenance_error = None
            try:
                if time.monotonic() >= maintenance_at:
                    maintenance_at = time.monotonic() + 3600
                    try:
                        self.maintain()
                    except Exception:
                        maintenance_error = "本机文件清理遇到异常，将在下一轮重试"
                self.retry(browsers=self.browsers)
                self.last_error = maintenance_error
            except Exception:
                self.last_error = "本机文件清理遇到异常，将在下一轮重试"
            self.stopped.wait(5)

    def maintain(self):
        with self.store.connect() as db:
            completed = db.execute("""SELECT * FROM deletion_cleanup WHERE state='done'
                AND julianday(updated_at)<julianday('now','-30 days') ORDER BY julianday(updated_at) LIMIT 100""").fetchall()
        archive = [(job["id"], job["updated_at"], zlib.compress(encoded(dict(job)).encode("utf-8")))
                   for job in completed]
        with self.store.write() as db:
            policy = retention.settings(db)
            for table in ("purge_previews", "trash_batch_previews"):
                db.execute(f"DELETE FROM {table} WHERE julianday(created_at)<julianday('now','-10 minutes')")
            # Operation caches and finished login sessions are disposable. The
            # audit tables (changes/publication history) are deliberately not
            # truncated here because rollback safety counts them.
            db.execute("""DELETE FROM requests WHERE created_at IS NOT NULL
                AND julianday(created_at)<julianday('now','-30 days')""")
            db.execute("""DELETE FROM batch_previews
                WHERE julianday(created_at)<julianday('now','-30 days')""")
            db.execute("""DELETE FROM batch_results WHERE NOT EXISTS(
                SELECT 1 FROM batch_previews p WHERE p.id=batch_results.preview_id)""")
            db.execute("""DELETE FROM account_login_sessions
                WHERE state NOT IN ('opening','waiting_login','verifying')
                AND julianday(updated_at)<julianday('now','-30 days')
                AND NOT EXISTS(SELECT 1 FROM accounts a WHERE a.id=account_login_sessions.id)""")
            db.executemany("""INSERT OR IGNORE INTO deletion_history SELECT id,updated_at,? FROM deletion_cleanup
                           WHERE id=? AND updated_at=? AND state='done'""",
                           ((payload, identifier, stamp) for identifier, stamp, payload in archive))
            db.executemany("DELETE FROM deletion_cleanup WHERE id=? AND state='done' AND updated_at=?",
                           ((identifier, stamp) for identifier, stamp, _ in archive))
            if policy["cleanup_history_enabled"]:
                cutoff = self.store.clock() - timedelta(days=policy["cleanup_history_days"])
                db.execute("DELETE FROM deletion_history WHERE julianday(completed_at)<julianday(?)", (cutoff.isoformat(),))
                db.execute("""DELETE FROM deletion_cleanup WHERE state='done'
                           AND julianday(updated_at)<julianday(?)""", (cutoff.isoformat(),))
            # Old workspaces have no record of which uploads an editor abandoned.
            # Queue only files registered as new uploads and never attached since.
            if policy["orphan_uploads_enabled"] and not db.execute("SELECT 1 FROM catalog_recovery LIMIT 1").fetchone():
                cutoff = self.store.clock().astimezone(timezone.utc) - timedelta(days=policy["orphan_uploads_days"])
                files = [row[0] for row in db.execute("""SELECT u.file FROM unattached_uploads u
                    JOIN media_assets m ON m.id=u.asset_id AND json_extract(m.content,'$.file')=u.file
                    WHERE u.uploaded_at < ? AND u.cleanup_id IS NULL
                    AND NOT EXISTS(SELECT 1 FROM media_references r WHERE r.file=u.file)
                    ORDER BY u.uploaded_at LIMIT 500""", (cutoff.isoformat(timespec="seconds"),))]
                if files:
                    job = self._queue_cleanup(db, "media", uuid4().hex, "未挂接的上传素材",
                                              [{"kind": "media", "target": name} for name in files])
                    db.executemany("UPDATE unattached_uploads SET cleanup_id=? WHERE file=?", ((job, name) for name in files))
        for mode in ("completed_history", "recycled_history"):
            retention.maintain_history(self, mode)
        self.backup_database()

    def backup_database(self):
        """Keep one consistent database snapshot per day for fourteen days."""
        directory = self.store.directory / "backups"
        directory.mkdir(parents=True, exist_ok=True)
        day = self.store.clock().strftime("%Y%m%d")
        target = directory / f"workbench-{day}.sqlite3"
        existing = sorted(path for path in directory.glob("workbench-*.sqlite3") if re.fullmatch(r"workbench-\d{8}\.sqlite3", path.name))
        for obsolete in existing[:-14]:
            obsolete.unlink(missing_ok=True)
        if target.exists():
            return
        temporary = directory / f".workbench-{day}-{uuid4().hex}.tmp"
        try:
            with closing(sqlite3.connect(self.store.path.resolve().as_uri() + "?mode=ro", uri=True)) as source, \
                    closing(sqlite3.connect(temporary)) as destination:
                source.backup(destination)
                if destination.execute("PRAGMA integrity_check").fetchall() != [("ok",)]:
                    raise ValueError("backup integrity check failed")
            os.replace(temporary, target)
        finally:
            temporary.unlink(missing_ok=True)

    def _browser_running(self, browsers, account_id):
        if browsers is None:
            return (self.store.directory / "profiles" / account_id).exists()
        return browsers.is_running(account_id)

    def _references(self, db, skip_table="", skip_id="", *, excluding_works=(), candidates=None):
        query = """SELECT DISTINCT file FROM media_references WHERE NOT(owner=? AND owner_id=?)
            AND NOT(owner='drafts' AND owner_id IN (SELECT value FROM json_each(?)))"""
        values = [skip_table, skip_id, json.dumps(list(excluding_works))]
        if candidates is not None:
            query += " AND file IN (SELECT value FROM json_each(?))"
            values.append(json.dumps(list(candidates)))
        return {row[0] for row in db.execute(query, values)}

    def _media_path(self, filename):
        workspace = self.store.directory.resolve()
        root = self.store.directory / "media"
        path = root / filename
        if (not FILE_NAME.fullmatch(filename) or root.is_symlink() or root.is_junction()
                or root.resolve().parent != workspace or root.resolve().name != "media"
                or path.is_symlink() or path.is_junction() or path.resolve().parent != root.resolve()):
            raise ValueError("素材位置异常，请核对后重试")
        return path

    def _file_size(self, filename):
        try:
            return self._media_path(filename).stat().st_size
        except (OSError, ValueError, RuntimeError):
            return 0

    def _collection_blocker(self, item_id):
        return {"code": "collection_running", "message": "采集联动正在处理，请稍后刷新删除预览",
                "target_resource": "receipts", "target_id": item_id}

    def _folder_scope(self, db, root_id):
        root = self.store._row(db, "library_folders", root_id, True)
        if not root["trashed_at"]:
            raise DomainError("请先将文件夹移入回收站", "not_recycled", 409)
        if root["trash_root_id"] != root_id:
            raise DomainError("请从本次回收的根文件夹查看删除范围", "folder_member", 409)
        folders = [dict(row) for row in db.execute(
            "SELECT * FROM library_folders WHERE trash_root_id=? ORDER BY id", (root_id,))]
        folder_ids = {folder["id"] for folder in folders}
        members = [dict(row) for row in db.execute("""SELECT m.work_id,p.folder_id,p.position,d.trashed_at
            FROM library_folder_trash_works m LEFT JOIN drafts d ON d.id=m.work_id
            LEFT JOIN library_placement p ON p.work_id=m.work_id WHERE m.root_id=? ORDER BY m.work_id""", (root_id,))]
        # Only the records recycled in this group may be deleted. Other recycled
        # items under it keep their identities and move to the nearest surviving parent.
        kept_works = [dict(row) for row in db.execute("""SELECT p.work_id,p.folder_id,p.position,d.trashed_at,m.root_id
            FROM library_placement p JOIN library_folders f ON f.id=p.folder_id JOIN drafts d ON d.id=p.work_id
            LEFT JOIN library_folder_trash_works m ON m.work_id=p.work_id
            WHERE f.trash_root_id=? AND (m.root_id IS NULL OR m.root_id<>?) ORDER BY p.folder_id,p.position,p.work_id""",
            (root_id, root_id))]
        kept_folders = [dict(row) for row in db.execute("""SELECT child.* FROM library_folders child
            JOIN library_folders parent ON child.parent_id=parent.id
            WHERE parent.trash_root_id=? AND child.trash_root_id IS NOT ? ORDER BY child.parent_id,child.position,child.id""",
            (root_id, root_id))]
        if (root["parent_id"] in folder_ids
                or any(not f["trashed_at"] or (f["id"] != root_id and f["parent_id"] not in folder_ids) for f in folders)
                or any(not w["trashed_at"] or w["folder_id"] not in folder_ids for w in members)
                or any(not w["trashed_at"] or w["root_id"] is not None for w in kept_works)
                or any(not f["trashed_at"] or f["trash_root_id"] != f["id"] for f in kept_folders)):
            raise DomainError("文件夹的回收成员关系异常，请先核对", "library_invalid", 409)
        return root, folders, members, kept_works, kept_folders

    def _folder_plan(self, db, item_id, browsers):
        root, folders, members, kept_works, kept_folders = self._folder_scope(db, item_id)
        location = self.store.library.folder_locations(db, include_trash=True)[item_id]
        member_ids = {work["work_id"] for work in members}
        references = self._references(db, excluding_works=member_ids) if members else set()
        blockers, member_fingerprints = [], []
        removable, retained_files = {}, set()
        plans = receipts = 0
        for work in members:
            work_id = work["work_id"]
            public, fingerprint, owned = self._plan(db, "works", work_id, browsers, folder_root=item_id, references=references)
            blockers.extend(public["blockers"])
            member_fingerprints.append(fingerprint)
            removable.update((item["target"], item) for item in owned)
            plans += public["effects"]["retained_plans"]
            receipts += public["effects"]["retained_receipts"]
            content = self.store._row(db, "drafts", work_id, True)["content"]
            retained_files.update(media_files(json.loads(content)) & references)
        files = [removable[name] for name in sorted(removable)]
        effects = {"delete_records": len(folders) + len(members), "delete_folders": len(folders), "delete_works": len(members),
                   "retained_recycled_works": len(kept_works), "retained_recycled_folders": len(kept_folders),
                   "retained_plans": plans, "retained_receipts": receipts, "retained_files": len(retained_files),
                   "remove_files": len(files), "remove_bytes": sum(entry["size"] for entry in files)}
        retained = ["历史发布计划和回执中的确认快照"]
        if kept_works or kept_folders:
            retained.append("此前独立回收的作品与文件夹保留在回收站，恢复位置移至上一级文件夹")
        public = {"resource": "library-folders", "id": item_id, "title": root["name"],
                  "category_path": location["category_path"], "can_delete": not blockers, "blockers": blockers,
                  "effects": effects, "retained": retained, "expected_revision": root["revision"]}
        fingerprint = hashlib.sha256(encoded([public, folders, members, member_fingerprints, kept_works, kept_folders, files]).encode("utf-8")).hexdigest()
        return public, fingerprint, files

    def _delete_folder(self, db, item_id):
        root, _, members, kept_works, kept_folders = self._folder_scope(db, item_id)
        parent = root["parent_id"]
        for work in members:
            self._delete_record(db, "works", work["work_id"])
        db.execute("DELETE FROM library_folder_trash_works WHERE root_id=?", (item_id,))
        for index, work in enumerate(kept_works, start=self.store.library._next(db, "library_placement", "folder_id", parent)):
            db.execute("UPDATE library_placement SET folder_id=?,position=? WHERE work_id=?", (parent, index, work["work_id"]))
        for index, folder in enumerate(kept_folders, start=self.store.library._next(db, "library_folders", "parent_id", parent)):
            db.execute("UPDATE library_folders SET parent_id=?,position=?,revision=revision+1 WHERE id=?", (parent, index, folder["id"]))
        db.execute("DELETE FROM library_folders WHERE trash_root_id=?", (item_id,))
        self.store.library._touch(db)

    def _plan(self, db, resource, item_id, browsers, *, folder_root=None, references=None):
        if resource == "library-folders":
            return self._folder_plan(db, item_id, browsers)
        table = RESOURCES.get(resource)
        if table is None:
            raise DomainError("对象类型有误")
        row = self.store._row(db, table, item_id, True)
        if not row["trashed_at"]:
            raise DomainError("请先将记录移入回收站，再彻底删除", "not_recycled", 409)
        revision_key = "control_revision" if table == "tasks" else "revision"
        content = json.loads(row["snapshot" if table == "tasks" else "content"]) if table != "accounts" else {}
        if table == "accounts":
            title = row["name"]
        elif table == "drafts":
            title = work_label(content)
        else:
            title = snapshot_title_label(content if table == "tasks" else content.get("snapshot", {}))
        blockers = []
        if table == "drafts":
            owner = db.execute("SELECT root_id FROM library_folder_trash_works WHERE work_id=?", (item_id,)).fetchone()
            if owner and owner["root_id"] != folder_root:
                blockers.append({"code": "folder_member", "message": "这项作品随文件夹回收，请从该文件夹查看删除范围",
                                 "target_resource": "library-folders", "target_id": owner["root_id"]})
        related = []
        if table == "drafts":
            placement = db.execute("SELECT folder_id,position FROM library_placement WHERE work_id=?", (item_id,)).fetchone()
            if placement:
                related.append(["placement", placement["folder_id"], placement["position"]])
        retained = []
        effects = {"delete_records": 1, "cancel_plans": 0, "detach_works": 0, "retained_plans": 0, "retained_receipts": 0}
        if table == "accounts":
            tasks = db.execute("SELECT id,status,control_revision FROM tasks WHERE account_id=?", (item_id,)).fetchall()
        elif table == "drafts":
            tasks = db.execute("SELECT id,status,control_revision FROM tasks WHERE draft_id=?", (item_id,)).fetchall()
        elif table == "tasks":
            tasks = [row]
        else:
            tasks = db.execute("SELECT id,status,control_revision FROM tasks WHERE id=?", (row["task_id"],)).fetchall()
        for task in tasks:
            related.append(["task", task["id"], task["status"], task["control_revision"]])
            execution = db.execute("SELECT 1 FROM execution_attempts WHERE task_id=? AND status='running'", (task["id"],)).fetchone()
            if execution or task["status"] in {"running", "submitting", "unknown", "reconciling", "cancelling"}:
                blockers.append({"code": "publication_unfinished", "message": "关联发布尚未结束或提交结果待核对，请先处理发布计划",
                                 "target_resource": "publication-plans", "target_id": task["id"]})
            elif task["status"] not in TERMINAL:
                if table == "accounts":
                    effects["cancel_plans"] += 1
                else:
                    blockers.append({"code": "plan_unfinished", "message": "请先取消关联发布计划，再彻底删除",
                                     "target_resource": "publication-plans", "target_id": task["id"]})
        if table == "accounts":
            captures = db.execute("SELECT receipt_id,state,updated_at FROM receipt_capture_jobs WHERE account_id=?", (item_id,))
        elif table == "receipts":
            captures = db.execute("SELECT receipt_id,state,updated_at FROM receipt_capture_jobs WHERE receipt_id=?", (item_id,))
        else:
            column = "task_id" if table == "tasks" else "work_id"
            captures = db.execute(f"""SELECT c.receipt_id,c.state,c.updated_at FROM receipt_capture_jobs c
                JOIN receipts r ON r.id=c.receipt_id WHERE r.{column}=?""", (item_id,))
        for job in captures:
            related.append(["capture", job["receipt_id"], job["state"], job["updated_at"]])
            if job["state"] == "running":
                blockers.append({"code": "capture_running", "message": "关联页面正在截图，请等待截图结束",
                                 "target_resource": "receipts", "target_id": job["receipt_id"]})
        collection_key = {"accounts": "account_id", "works": "work_id", "publication-plans": "task_id", "receipts": "receipt_id"}[resource]
        for event in self.store.integration.active_collections(db):
            if event[collection_key] == item_id:
                blockers.append(self._collection_blocker(event["receipt_id"]))
        if table == "accounts":
            if self._browser_running(browsers, item_id):
                blockers.append({"code": "browser_open", "message": "账号登录浏览器仍在运行，请先关闭该浏览器",
                                 "target_resource": "accounts", "target_id": item_id})
            for draft in db.execute("SELECT id,revision,content FROM drafts"):
                if json.loads(draft["content"]).get("account_id") == item_id:
                    effects["detach_works"] += 1
                    related.append(["draft", draft["id"], draft["revision"]])
            effects["retained_plans"] = len(tasks)
            effects["retained_receipts"] = sum(json.loads(receipt[0]).get("account_id") == item_id for receipt in db.execute("SELECT content FROM receipts"))
            retained.append("已有发布记录和回执，以及历史中的账号名称和公开身份")
            retained.append("草稿素材保留，关联草稿改为未选择账号")
            retained.append("未完成的截图改为手工补图，已保存附件继续可查看")
        elif table == "drafts":
            effects["retained_plans"] = len(tasks)
            effects["retained_receipts"] = db.execute("SELECT COUNT(*) FROM receipts WHERE work_id=?", (item_id,)).fetchone()[0]
            retained.append("历史发布计划和回执中的确认快照")
        elif table == "tasks":
            effects["retained_receipts"] = db.execute("SELECT COUNT(*) FROM receipts WHERE task_id=?", (item_id,)).fetchone()[0]
            retained.append("原作品及已有回执的内容和附件")
        else:
            retained.append("原作品和发布计划")
        candidates = media_files(content)
        audit_entity = {"tasks": "plan", "receipts": "receipt"}.get(table)
        if audit_entity:
            for change in db.execute("SELECT content FROM changes WHERE entity=? AND entity_id=?", (audit_entity, item_id)):
                candidates.update(media_files(json.loads(change[0])))
        if references is None:
            references = self._references(db, table, item_id, candidates=candidates)
        if candidates and db.execute("SELECT 1 FROM catalog_recovery LIMIT 1").fetchone():
            references = references | candidates
            retained.append("存在待修复的历史记录，相关素材保留至完成核对")
        removable = sorted(candidates-references)
        files = [{"kind": "media", "target": name, "size": self._file_size(name)} for name in removable]
        profile = self.store.directory / "profiles" / item_id
        if table == "accounts" and profile.exists():
            files.append({"kind": "profile", "target": item_id, "size": 0})
        effects.update(remove_files=len(files), remove_bytes=sum(item["size"] for item in files), retained_files=len(candidates & references),
                       remove_login_environment=table == "accounts")
        public = {"resource": resource, "id": item_id, "title": title, "can_delete": not blockers,
                  "blockers": blockers, "effects": effects, "retained": retained, "expected_revision": row[revision_key]}
        if table == "accounts":
            identity = self.store.integration.identity(db, item_id)
            public["title"] = identity.get("nickname") or title
            public["account_handle"] = identity.get("handle") or ""
        elif table in {"tasks", "receipts"}:
            snapshot = content if table == "tasks" else content.get("snapshot", {})
            identity = snapshot.get("publisher_identity") or {}
            public["account_name"] = (row["account_name"] if table == "tasks" else content.get("account_name")) or identity.get("nickname") or ""
            public["account_handle"] = identity.get("handle") or ""
            public["category_path"] = snapshot.get("library_origin", {}).get("category_path", [])
        fingerprint = hashlib.sha256(encoded({"record": dict(row), "public": public, "related": related, "files": files}).encode("utf-8")).hexdigest()
        return public, fingerprint, files

    def preview(self, resource, item_id, *, browsers=None):
        guard = browsers.lock if browsers is not None else nullcontext()
        with guard, self.store.write() as db:
            public, fingerprint, files = self._plan(db, resource, item_id, browsers)
            token = uuid4().hex
            db.execute("INSERT INTO purge_previews VALUES(?,?,?,?,?)", (token, resource, item_id, fingerprint, timestamp()))
        return {**public, "preview_token": token}

    def _delete_record(self, db, resource, item_id, *, preserve_execution=False):
        if resource == "library-folders":
            self._delete_folder(db, item_id)
            return
        table = RESOURCES[resource]
        self.store.checkpoints.retire_resource(db, resource, item_id)
        if table == "accounts":
            account = self.store._row(db, "accounts", item_id, True)
            identity = self.store.integration.identity(db, item_id)
            db.execute("INSERT OR REPLACE INTO historical_account_identities VALUES(?,?,?,?)",
                       (item_id, encoded(identity), account["name"], timestamp()))
            for draft in db.execute("SELECT id,content FROM drafts").fetchall():
                content = json.loads(draft["content"])
                if content.get("account_id") == item_id:
                    content["account_id"] = None
                    db.execute("UPDATE drafts SET content=?,revision=revision+1,updated_at=? WHERE id=?",
                               (encoded(content), self.store.catalog_timestamp(), draft["id"]))
            db.execute("UPDATE tasks SET status='cancelled',cancel_requested=1,control_revision=control_revision+1 WHERE account_id=? AND status NOT IN ('recorded','cancelled')", (item_id,))
            db.execute("""UPDATE receipt_capture_jobs SET state='needs_attention',next_attempt_at=NULL,
                error='账号已彻底删除，请手工补充截图',error_code='account_removed',updated_at=?
                WHERE account_id=? AND state<>'done'""", (timestamp(), item_id))
            db.execute("UPDATE account_login_sessions SET state='removed',identity=NULL,result=?,updated_at=? WHERE id=?",
                       (encoded({"message": "账号已彻底删除"}), timestamp(), item_id))
            db.execute("DELETE FROM account_links WHERE account_id=?", (item_id,))
        elif table == "receipts":
            db.execute("DELETE FROM receipt_capture_jobs WHERE receipt_id=?", (item_id,))
            db.execute("DELETE FROM collection_outbox WHERE receipt_id=?", (item_id,))
            db.execute("DELETE FROM changes WHERE entity='receipt' AND entity_id=?", (item_id,))
        elif table == "tasks":
            task = self.store._row(db, "tasks", item_id, True)
            db.execute("""UPDATE receipts SET content=json_set(content,'$.account_id',?)
                WHERE task_id=? AND COALESCE(json_extract(content,'$.account_id'),'')=''""",
                       (task["account_id"], item_id))
            db.execute("""UPDATE receipts SET work_id=COALESCE(work_id,?),plan_cancelled=?
                WHERE task_id=?""", (task["draft_id"], task["status"] == "cancelled", item_id))
            if preserve_execution:
                # Acceptance and explicit reconciliation remain attributable to the
                # permanent submission attempts even after opted-in history expiry.
                db.execute("""DELETE FROM changes WHERE entity='plan' AND entity_id=?
                    AND COALESCE(json_extract(content,'$.action'),'') NOT IN
                    ('observe-accepted-submission','confirm-received','resolve-not-submitted')""", (item_id,))
            else:
                db.execute("DELETE FROM execution_attempts WHERE task_id=?", (item_id,))
                db.execute("DELETE FROM changes WHERE entity='plan' AND entity_id=?", (item_id,))
        elif table == "drafts":
            self.store.library.remove_work(db, item_id)
        db.execute(f"DELETE FROM {table} WHERE id=?", (item_id,))

    def purge(self, resource, item_id, data, *, browsers=None):
        if data.get("confirmed") is not True:
            raise DomainError("请明确确认彻底删除", field="confirmed")
        guard = browsers.lock if browsers is not None else nullcontext()
        with guard, self.store.write() as db:
            def remove():
                public, fingerprint, files = self._plan(db, resource, item_id, browsers)
                if not public["can_delete"]:
                    raise DomainError("请先处理阻碍事项，再彻底删除", "purge_blocked", 409, details={"blockers": public["blockers"]})
                expected = data.get("expected_revision")
                if not isinstance(expected, int) or isinstance(expected, bool) or expected != public["expected_revision"]:
                    raise DomainError("记录已改变，请刷新删除预览", "revision_conflict", 409)
                preview_token = data.get("preview_token")
                if not isinstance(preview_token, str) or not re.fullmatch(r"[a-f0-9]{32}", preview_token):
                    raise DomainError("请刷新删除预览后确认", "purge_preview_changed", 409)
                preview = db.execute("SELECT * FROM purge_previews WHERE id=?", (preview_token,)).fetchone()
                if (preview is None or preview["resource"] != resource or preview["entity_id"] != item_id or
                        preview["fingerprint"] != fingerprint or
                        datetime.fromisoformat(preview["created_at"]) < datetime.now(timezone.utc)-timedelta(minutes=10)):
                    raise DomainError("删除影响已经改变，请刷新预览后确认", "purge_preview_changed", 409)
                return self._remove_with_cleanup(db, public, files)
            result = self.store._request(db, data.get("idempotency_key"), {"operation": "purge", "resource": resource, "id": item_id, "data": data}, remove)
        self.retry(result["deletion_id"], browsers=browsers)
        with self.store.connect() as db:
            job = db.execute("SELECT items FROM deletion_cleanup WHERE id=?", (result["deletion_id"],)).fetchone()
        pending = sum(item["state"] == "pending" for item in json.loads(job[0])) if job else 0
        return {**result, "cleanup_pending": pending}

    def _remove_with_cleanup(self, db, public, files, *, preserve_execution=False):
        resource, item_id = public["resource"], public["id"]
        self._delete_record(db, resource, item_id, preserve_execution=preserve_execution)
        deletion_id = self._queue_cleanup(db, resource, item_id, public["title"], files)
        return {"id": item_id, "resource": resource, "purged": True, "deletion_id": deletion_id,
                "cleanup_pending": len(files), "retained": public["retained"]}

    def replaced_media(self, db, import_id, filenames):
        if db.execute("SELECT 1 FROM catalog_recovery LIMIT 1").fetchone():
            return
        unreferenced = {name for name in filenames if not db.execute(
            "SELECT 1 FROM media_references WHERE file=? LIMIT 1", (name,)).fetchone()}
        if unreferenced:
            self._queue_cleanup(db, "works", import_id, "替换导入的旧素材",
                                [{"kind": "media", "target": name} for name in sorted(unreferenced)])

    def _queue_cleanup(self, db, resource, item_id, title, files):
        removable = {entry["target"] for entry in files if entry["kind"] == "media"}
        if removable and resource != "media":
            db.execute("DELETE FROM media_assets WHERE json_extract(content,'$.file') IN (SELECT value FROM json_each(?))",
                       (json.dumps(sorted(removable)),))
        deletion_id = uuid4().hex
        items = [{**entry, "state": "pending", "error": None} for entry in files]
        db.execute("INSERT INTO deletion_cleanup VALUES(?,?,?,?,?,?,?,?)",
                   (deletion_id, resource, item_id, title, encoded(items),
                    "pending" if files else "done", timestamp(), timestamp()))
        return deletion_id

    def preview_selection(self, data, *, browsers=None):
        # Apply the prospective database changes under a savepoint so shared files
        # and retained history are counted as they will be after earlier rows.
        order = {"receipts": 0, "publication-plans": 1, "works": 2, "library-folders": 3, "accounts": 4}
        items = sorted(recycled_selection(data), key=lambda item: order[item["resource"]])
        rows, selection = [], []
        guard = browsers.lock if browsers is not None else nullcontext()
        with guard, self.store.write() as db:
            db.execute("SAVEPOINT trash_preview")
            try:
                for item in items:
                    resource, identifier = item["resource"], item["id"]
                    try:
                        public, fingerprint, _files = self._plan(db, resource, identifier, browsers)
                    except DomainError as exc:
                        rows.append({"resource": resource, "id": identifier, "can_delete": False,
                                     "blockers": [{"code": exc.code, "message": str(exc)}]})
                        continue
                    rows.append(public)
                    if public["can_delete"]:
                        selection.append({"resource": resource, "id": identifier, "fingerprint": fingerprint})
                        self._delete_record(db, resource, identifier)
            finally:
                db.execute("ROLLBACK TO trash_preview")
                db.execute("RELEASE trash_preview")
            token = uuid4().hex
            db.execute("DELETE FROM trash_batch_previews WHERE julianday(created_at)<julianday('now','-10 minutes')")
            db.execute("INSERT INTO trash_batch_previews VALUES(?,?,?)", (token, encoded(selection), timestamp()))
        return {"items": rows, "preview_token": token}

    def purge_selection(self, data, *, browsers=None):
        if data.get("confirmed") is not True or not isinstance(data.get("preview_token"), str):
            raise DomainError("请核对本批删除范围后确认")
        guard = browsers.lock if browsers is not None else nullcontext()
        with guard, self.store.write() as db:
            def remove():
                preview = db.execute("SELECT * FROM trash_batch_previews WHERE token=?", (data["preview_token"],)).fetchone()
                if not preview or datetime.fromisoformat(preview["created_at"]) < datetime.now(timezone.utc)-timedelta(minutes=10):
                    raise DomainError("删除预览已过期，请重新检查", "purge_preview_changed", 409)
                selection = json.loads(preview["selection"])
                if not selection:
                    raise DomainError("本批没有可以彻底删除的记录", "purge_blocked", 409)
                results = []
                for item in selection:
                    try:
                        public, fingerprint, files = self._plan(db, item["resource"], item["id"], browsers)
                    except DomainError as exc:
                        raise DomainError("回收站记录已改变，请重新检查删除范围", "purge_preview_changed", 409) from exc
                    if not public["can_delete"] or fingerprint != item["fingerprint"]:
                        raise DomainError("本批删除范围已改变，请重新检查后确认", "purge_preview_changed", 409)
                    results.append(self._remove_with_cleanup(db, public, files))
                db.execute("DELETE FROM trash_batch_previews WHERE token=?", (data["preview_token"],))
                return {"items": results}
            result = self.store._request(db, data.get("idempotency_key"), {"operation": "purge_selection", "data": data}, remove)
        for row in result["items"]:
            if row["cleanup_pending"]:
                self.retry(row["deletion_id"], browsers=browsers)
        with self.store.connect() as db:
            pending = {job["id"]: job["pending_files"] for job in self.state(db)}
        return {"items": [{**row, "cleanup_pending": pending.get(row["deletion_id"], 0)} for row in result["items"]]}

    def state(self, db):
        result = []
        for row in db.execute("SELECT * FROM deletion_cleanup WHERE state='pending' ORDER BY created_at"):
            items = json.loads(row["items"])
            pending = [item for item in items if item["state"] == "pending"]
            result.append({"id": row["id"], "resource": row["resource"], "entity_id": row["entity_id"], "title": row["title"],
                           "pending_files": len(pending), "error": next((item["error"] for item in pending if item.get("error")), None),
                           "updated_at": row["updated_at"]})
        return result

    def retry(self, deletion_id=None, *, browsers=None):
        if deletion_id is not None and (not isinstance(deletion_id, str) or not re.fullmatch(r"[a-f0-9]{32}", deletion_id)):
            raise DomainError("请选择有效的文件清理记录", field="deletion_id")
        if not self.cleanup_lock.acquire(blocking=False):
            return {"running": True}
        try:
            with self.store.connect() as db:
                jobs = [dict(row) for row in db.execute("SELECT * FROM deletion_cleanup WHERE state='pending' AND (? IS NULL OR id=?) ORDER BY created_at", (deletion_id, deletion_id))]
            guard = browsers.lock if browsers is not None else nullcontext()
            for job in jobs:
                with guard, self.store.write() as db:
                    current = db.execute("SELECT * FROM deletion_cleanup WHERE id=? AND state='pending'", (job["id"],)).fetchone()
                    if current is None:
                        continue
                    items = json.loads(current["items"])
                    references = self._references(db, candidates=[item["target"] for item in items if item["kind"] == "media"])
                    policy = retention.settings(db) if job["resource"] == "media" else None
                    for item in items:
                        if item["state"] != "pending":
                            continue
                        try:
                            if item["kind"] == "media":
                                if policy is not None:
                                    cutoff = self.store.clock().astimezone(timezone.utc) - timedelta(days=policy["orphan_uploads_days"])
                                    still_abandoned = db.execute("""SELECT u.asset_id FROM unattached_uploads u
                                        JOIN media_assets m ON m.id=u.asset_id AND json_extract(m.content,'$.file')=u.file
                                        WHERE u.file=? AND u.cleanup_id=? AND u.uploaded_at<?""",
                                        (item["target"], job["id"], cutoff.isoformat(timespec="seconds"))).fetchone()
                                    if not policy["orphan_uploads_enabled"] or not still_abandoned:
                                        db.execute("UPDATE unattached_uploads SET cleanup_id=NULL WHERE file=? AND cleanup_id=?",
                                                   (item["target"], job["id"]))
                                        item.update(state="retained", error=None)
                                        continue
                                if db.execute("SELECT 1 FROM catalog_recovery LIMIT 1").fetchone():
                                    item["error"] = "存在待修复的历史记录，已保留素材"
                                    continue
                                if item["target"] in references:
                                    if policy is not None:
                                        db.execute("UPDATE unattached_uploads SET cleanup_id=NULL WHERE file=? AND cleanup_id=?",
                                                   (item["target"], job["id"]))
                                    item["state"] = "retained"
                                    continue
                                self._media_path(item["target"]).unlink(missing_ok=True)
                                if policy is not None:
                                    db.execute("DELETE FROM media_assets WHERE id=?", (still_abandoned["asset_id"],))
                            elif item["kind"] == "profile":
                                if browsers is None:
                                    raise ValueError("请重新打开程序后清理账号登录环境")
                                browsers.discard_profile(item["target"])
                            item["state"], item["error"] = "done", None
                        except Exception:
                            item["error"] = "文件尚未清理完成，请关闭占用程序后重试"
                    state = "pending" if any(item["state"] == "pending" for item in items) else "done"
                    db.execute("UPDATE deletion_cleanup SET items=?,state=?,updated_at=? WHERE id=?", (encoded(items), state, timestamp(), job["id"]))
            return {"running": False, "checked": len(jobs)}
        finally:
            self.cleanup_lock.release()

    def close_browser(self, item_id, browsers):
        with browsers.lock, self.store.write() as db:
            public, fingerprint, files = self._plan(db, "accounts", item_id, browsers)
            blockers = [item for item in public["blockers"] if item["code"] != "browser_open"]
            if blockers:
                raise DomainError("请先处理发布或截图，再关闭账号浏览器", "purge_blocked", 409, details={"blockers": blockers})
        browsers.close(item_id)
        closed = not browsers.is_running(item_id)
        return {"closed": closed, "message": "账号浏览器已关闭" if closed else "浏览器仍在退出，请稍后刷新预览"}
