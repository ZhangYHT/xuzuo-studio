"""Publish a verified SQLite generation with one atomic replace of the legacy entry.

The 0.4 launcher opens workbench.sqlite3 unconditionally. A non-SQLite pointer at
that exact path also protects the active generation from an old installation.
"""

from contextlib import closing, contextmanager
import hashlib
import json
from pathlib import Path
import re
import shutil
import sqlite3
import tempfile
from uuid import uuid4

from workbench.runtime import DataDirectoryError, _read_json, _write_json
from workbench.purge import FILE_NAME, media_files


SCHEMA = 8
FIRST_GENERATION_SCHEMA = 7
ENTRY = "workbench.sqlite3"
SNAPSHOT = "snapshot.sqlite3"
GENERATIONS = "generations"
ID = re.compile(r"[a-f0-9]{32}")


def failure(code, path, reason):
    return DataDirectoryError(code, f"{reason}\n数据位置：{path}\n请接回原磁盘，或使用 --recover-workspace 指定已移动的原工作区。")


def readonly(path):
    return sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True, timeout=10)


def checked_path(path, root):
    if path.is_symlink() or path.is_junction() or path.resolve() != root.resolve() / path.relative_to(root):
        raise failure("workspace_path_invalid", root, "工作区中的数据文件位置异常。")
    return path


def inspect_workspace(directory):
    """Read-only preflight. Absence, a known legacy catalog and a pointer are distinct."""
    directory = Path(directory)
    entry = checked_path(directory / ENTRY, directory)
    anchor = checked_path(directory / GENERATIONS / "workspace-id", directory)
    if not entry.exists():
        if anchor.exists():
            raise failure("workspace_missing", directory, "工作区的启动索引已丢失。")
        return None
    try:
        with entry.open("rb") as source:
            header = source.read(16)
            if header == b"SQLite format 3\0":
                info = {"id": None, "path": entry}
            else:
                raw = header + source.read(513)
                if len(raw) > 512:
                    raise ValueError
                pointer = json.loads(raw.decode("utf-8"))
                if (not isinstance(pointer, dict) or pointer.get("format") != "xuzuo-generation-1"
                        or not all(isinstance(pointer.get(k), str) and ID.fullmatch(pointer[k]) for k in ("id", "generation"))):
                    raise ValueError
                info = {"id": pointer["id"], "path": checked_path(directory / GENERATIONS / pointer["generation"] / ENTRY, directory)}
        if anchor.exists() and _read_json(anchor) != {"id": info["id"]}:
            raise failure("workspace_identity_mismatch", directory, "工作区索引与原目录身份不一致。")
        with closing(readonly(info["path"])) as db:
            version = db.execute("PRAGMA user_version").fetchone()[0]
            if version > SCHEMA:
                raise failure("workspace_too_new", directory, f"数据版本 {version} 高于本程序支持的版本 {SCHEMA}，请使用对应新版序作。")
            if info["id"]:
                identity = db.execute("SELECT id FROM workspace_identity").fetchone()
                if identity != (info["id"],):
                    raise failure("workspace_identity_mismatch", directory, "数据库身份与工作区索引不一致。")
            elif version >= SCHEMA or not db.execute(
                    "SELECT 1 FROM sqlite_master WHERE type='table' AND name IN ('accounts','drafts','tasks')").fetchone():
                raise ValueError
        return {**info, "version": version}
    except (OSError, ValueError, sqlite3.Error) as exc:
        raise failure("workspace_unreadable", directory, "无法核对原数据文件，请检查数据盘和工作区索引。") from exc


def _backup(source, destination):
    with closing(readonly(source)) as previous, closing(sqlite3.connect(destination)) as target:
        previous.backup(target)
        if target.execute("PRAGMA integrity_check").fetchall() != [("ok",)]:
            raise failure("backup_invalid", source, "升级前备份未通过完整性检查。")


def _digest(path):
    with path.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def _archive_media(directory, previous):
    references = set()
    unreadable = False
    with closing(readonly(previous / SNAPSHOT)) as db:
        tables = {row[0] for row in db.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        for table, column in (("drafts", "content"), ("tasks", "snapshot"), ("receipts", "content"), ("changes", "content"),
                              ("batch_previews", "content"), ("media_assets", "content"),
                              ("catalog_recovery", "original"), ("catalog_repairs", "original")):
            if table in tables:
                for (content,) in db.execute(f"SELECT {column} FROM {table}"):
                    try:
                        references.update(media_files(json.loads(content)))
                    except (TypeError, ValueError, RecursionError):
                        unreadable = True
    if unreadable:
        # Unparseable legacy JSON may still refer to a file. Preserve the whole
        # managed media set in this generation's rollback snapshot.
        media = checked_path(directory / "media", directory)
        if media.is_dir():
            references.update(path.name for path in media.iterdir() if FILE_NAME.fullmatch(path.name))
    (previous / "media").mkdir()
    entries = []
    for name in sorted(references):
        path = checked_path(directory / "media" / name, directory)
        record = {"file": name, "present": path.is_file()}
        if record["present"]:
            # A private copy also survives later purges and external edits of the original.
            target = previous / "media" / name
            shutil.copyfile(path, target)
            record.update(size=target.stat().st_size, sha256=_digest(target))
        entries.append(record)
    _write_json(previous / "manifest.json", {"database_sha256": _digest(previous / SNAPSHOT), "media": entries})


def _verify_generation(path, previous, identity, *, upgrading):
    with closing(sqlite3.connect(path)) as db, db:
        db.execute("CREATE TABLE IF NOT EXISTS workspace_identity(id TEXT PRIMARY KEY)")
        db.execute("INSERT OR IGNORE INTO workspace_identity VALUES(?)", (identity,))
        if db.execute("SELECT id FROM workspace_identity").fetchall() != [(identity,)]:
            raise failure("workspace_identity_mismatch", path.parent, "升级生成的数据库身份异常。")
        if upgrading:
            db.execute("ATTACH DATABASE ? AS old", (str(previous / SNAPSHOT),))
            old_tables = {row[0] for row in db.execute("SELECT name FROM old.sqlite_master WHERE type='table'")}
            facts = {"accounts": "id,name", "drafts": "id", "tasks": "id,draft_id,account_id", "receipts": "id,task_id",
                     "library_folders": "id,parent_id,name", "library_placement": "work_id,folder_id,position",
                     "account_links": "account_id,content", "collection_outbox": "id,receipt_id,account_id",
                     "execution_attempts": "id,task_id,account_id", "receipt_capture_jobs": "receipt_id,account_id"}
            for table, columns in facts.items():
                if table in old_tables and db.execute(
                        f"SELECT {columns} FROM old.{table} EXCEPT SELECT {columns} FROM main.{table} LIMIT 1").fetchone():
                    raise failure("migration_mismatch", path.parent, f"升级核对未通过（{table}）。")
            if db.execute("PRAGMA old.user_version").fetchone()[0] >= 6:
                for table, column in (("tasks", "snapshot"), ("receipts", "content"), ("collection_outbox", "payload")):
                    if table not in old_tables:
                        continue
                    # Preserve every legacy JSON leaf, including the order of original media.
                    # An unreadable row has an exact original in catalog_recovery.
                    # Check that equality before traversing JSON in the original.
                    source = f"""CASE WHEN EXISTS(SELECT 1 FROM catalog_recovery q WHERE
                        q.source='{table}' AND q.record_id=o.id AND q.original=o.{column})
                        THEN '{{}}' ELSE o.{column} END"""
                    changed = db.execute(f"""SELECT 1 FROM old.{table} o JOIN main.{table} n ON n.id=o.id,
                        json_tree({source}) j WHERE j.type NOT IN ('object','array')
                        AND (json_type(n.{column},j.fullkey) IS NOT j.type OR
                             json_extract(n.{column},j.fullkey) IS NOT j.atom) LIMIT 1""").fetchone()
                    if changed:
                        raise failure("migration_mismatch", path.parent, f"历史内容核对未通过（{table}）。")
            # Previously granted permissions must never start a submission as a side effect of upgrading.
            db.execute("UPDATE execution_settings SET content=json_set(content,'$.enabled',json('false')) WHERE id=1")
            db.execute("UPDATE tasks SET execution_authorized=0 WHERE execution_authorized<>0")
            db.execute("CREATE TABLE IF NOT EXISTS rollback_activity(id INTEGER PRIMARY KEY, changes INTEGER NOT NULL)")
            db.execute("INSERT INTO rollback_activity VALUES(1,0) ON CONFLICT(id) DO UPDATE SET changes=0")
            for table in ("receipts", "execution_attempts", "collection_outbox"):
                for event in ("INSERT", "UPDATE", "DELETE"):
                    db.execute(f"""CREATE TRIGGER IF NOT EXISTS rollback_{table}_{event} AFTER {event} ON {table}
                        BEGIN UPDATE rollback_activity SET changes=changes+1 WHERE id=1; END""")
        db.execute(f"PRAGMA user_version={SCHEMA}")
        if db.execute("PRAGMA integrity_check").fetchall() != [("ok",)]:
            raise failure("migration_invalid", path.parent, "升级生成的数据库未通过完整性检查。")


@contextmanager
def _upgrade_lock(directory):
    runtime = directory / ".runtime"
    runtime.mkdir(parents=True, exist_ok=True)
    # SQLite holds a cross-process lock and releases it even after power loss.
    with closing(sqlite3.connect(runtime / "workspace-upgrade.lock", timeout=60)) as lock:
        lock.execute("BEGIN EXCLUSIVE")
        yield


def open_generation(directory, initialize, *, before_publish=None):
    info = inspect_workspace(directory)
    if info and info["version"] == SCHEMA:
        initialize(info["path"])
        if info["id"]:
            _prune_generations(checked_path(directory / GENERATIONS, directory), info["path"].parent.name)
        return info["id"]
    with _upgrade_lock(directory):
        info = inspect_workspace(directory)
        if info and info["version"] == SCHEMA:
            initialize(info["path"])
            if info["id"]:
                _prune_generations(checked_path(directory / GENERATIONS, directory), info["path"].parent.name)
            return info["id"]
        identity = (info or {}).get("id") or uuid4().hex
        generations = checked_path(directory / GENERATIONS, directory)
        generations.mkdir(exist_ok=True)
        generation = generations / uuid4().hex
        generation.mkdir()
        database = generation / ENTRY
        previous = generation / "previous"
        published = False
        observer = None
        try:
            if info:
                observer = readonly(info["path"])
                epoch = observer.execute("PRAGMA data_version").fetchone()
                previous.mkdir()
                _backup(info["path"], previous / SNAPSHOT)
                _archive_media(directory, previous)
                _backup(previous / SNAPSHOT, database)
            else:
                database.touch(exist_ok=False)
            initialize(database)
            if before_publish is not None:
                before_publish()
            _verify_generation(database, previous, identity, upgrading=bool(info))
            if observer:
                if observer.execute("PRAGMA data_version").fetchone() != epoch:
                    raise failure("workspace_busy", directory, "准备升级期间原数据库被其他程序修改，请关闭旧程序后重试。")
                observer.close()
                observer = None
            _write_json(directory / ENTRY, {"format": "xuzuo-generation-1", "generation": generation.name, "id": identity})
            published = True
            _write_json(generations / "workspace-id", {"id": identity})
            _prune_generations(generations, generation.name)
            return identity
        finally:
            if observer:
                observer.close()
            if not published:
                shutil.rmtree(generation)


def _prune_generations(generations, current, keep=2):
    """Retain the active generation and one rollback generation."""
    candidates = []
    try:
        for path in generations.iterdir():
            if path.is_dir() and not path.is_symlink() and ID.fullmatch(path.name):
                candidates.append(path)
    except OSError:
        return
    candidates.sort(key=lambda path: path.stat().st_mtime_ns, reverse=True)
    retained = {current, *(path.name for path in candidates[:keep])}
    for path in candidates:
        if path.name in retained:
            continue
        try:
            shutil.rmtree(path)
        except OSError:
            pass


def rollback_report(directory):
    info = inspect_workspace(directory)
    if not info or not info["id"]:
        raise failure("workspace_missing", directory, "此处没有已升级的工作区。")
    previous = info["path"].parent / "previous"
    if not (previous / SNAPSHOT).is_file():
        return {"workspace_id": info["id"], "previous_generation": False}
    manifest = json.loads((previous / "manifest.json").read_text(encoding="utf-8"))
    if _digest(previous / SNAPSHOT) != manifest["database_sha256"]:
        raise failure("backup_invalid", previous, "升级前数据库备份校验失败。")
    with closing(readonly(info["path"])) as db:
        db.execute("ATTACH DATABASE ? AS old", ((previous / SNAPSHOT).resolve().as_uri() + "?mode=ro",))
        old_tables = {row[0] for row in db.execute("SELECT name FROM old.sqlite_master WHERE type='table'")}
        counts = {"post_upgrade_activity": db.execute("SELECT changes FROM rollback_activity WHERE id=1").fetchone()[0]}
        for table in ("receipts", "execution_attempts", "collection_outbox"):
            query = f"SELECT id FROM main.{table}"
            if table in old_tables:
                query += f" EXCEPT SELECT id FROM old.{table}"
            counts["new_" + table] = db.execute(f"SELECT COUNT(*) FROM ({query})").fetchone()[0]
    return {"workspace_id": info["id"], "previous_generation": True, "previous_snapshot": str(previous),
            "missing_media": sum(not item["present"] for item in manifest["media"]), **counts,
            "guidance": "旧代只包含升级前记录。请保留当前工作区，核对并导出升级后的投稿尝试、回执和采集事件后决定回退范围。"}


def restore_previous(directory, destination):
    """Build a separate paused legacy workspace, never rewind the live database."""
    report = rollback_report(directory)
    if not report["previous_generation"]:
        raise DataDirectoryError("rollback_unavailable", "此工作区从当前版本新建，没有升级前的旧代。")
    if any(report[k] for k in ("new_receipts", "new_execution_attempts", "new_collection_outbox", "post_upgrade_activity")):
        raise DataDirectoryError("rollback_needs_review", "升级后已有投稿尝试、回执或采集事件。请保留当前工作区，先导出回执并核对平台受理结果。")
    previous = Path(report["previous_snapshot"])
    destination = destination.resolve()
    if destination.exists() or destination.is_relative_to(directory.resolve()) or not destination.parent.is_dir():
        raise DataDirectoryError("rollback_destination_invalid", "请指定原工作区以外、父目录已存在的全新目录。")
    with tempfile.TemporaryDirectory(dir=destination.parent, prefix=".xuzuo-rollback-") as stage:
        target = Path(stage) / "workspace"
        (target / "media").mkdir(parents=True)
        manifest = json.loads((previous / "manifest.json").read_text(encoding="utf-8"))
        for item in manifest["media"]:
            name = item["file"]
            if not re.fullmatch(r"[a-f0-9]{32}\.[a-z0-9]+", name):
                raise failure("backup_invalid", previous, "旧代素材清单异常。")
            if item["present"]:
                source = checked_path(previous / "media" / name, directory)
                copied = target / "media" / name
                shutil.copyfile(source, copied)
                if _digest(copied) != item["sha256"]:
                    raise failure("backup_invalid", previous, "旧代素材备份校验失败。")
        snapshot = previous / SNAPSHOT
        with closing(readonly(snapshot)) as db:
            version = db.execute("PRAGMA user_version").fetchone()[0]
        restored_id, generation_id = None, None
        database = target / ENTRY
        if version >= FIRST_GENERATION_SCHEMA:
            restored_id, generation_id = uuid4().hex, uuid4().hex
            database = target / GENERATIONS / generation_id / ENTRY
            database.parent.mkdir(parents=True)
        _backup(snapshot, database)
        with closing(sqlite3.connect(database)) as db, db:
            if restored_id:
                db.execute("UPDATE workspace_identity SET id=?", (restored_id,))
            tables = {row[0] for row in db.execute("SELECT name FROM sqlite_master WHERE type='table'")}
            for table in ("execution_settings", "collection_config"):
                if table in tables:
                    db.execute(f"UPDATE {table} SET content=json_set(content,'$.enabled',json('false')) WHERE id=1")
            if "tasks" in tables and "execution_authorized" in {r[1] for r in db.execute("PRAGMA table_info(tasks)")}:
                db.execute("UPDATE tasks SET execution_authorized=0")
            if "receipt_capture_jobs" in tables:
                db.execute("""UPDATE receipt_capture_jobs SET state='needs_attention',next_attempt_at=NULL,
                    error='回退副本已暂停自动截图，请先核对账号与投稿记录' WHERE state IN ('running','queued','retry')""")
        if restored_id:
            _write_json(target / ENTRY, {"format": "xuzuo-generation-1", "generation": generation_id, "id": restored_id})
            _write_json(target / GENERATIONS / "workspace-id", {"id": restored_id})
        target.rename(destination)
    return {"destination": str(destination), "workspace_id": report["workspace_id"],
            "restored_workspace_id": restored_id, "missing_media": report["missing_media"]}
