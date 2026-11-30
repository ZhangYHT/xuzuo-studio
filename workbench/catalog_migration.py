"""One-time catalog backfills and lossless isolation of unreadable legacy payloads."""

import json

from workbench.errors import DomainError
from workbench.import_conflicts import source_index_key
from workbench.organization import LibraryOrganization
from workbench.publication import current_music_settings


RECOVERY_MESSAGE = "历史记录内容异常，原始数据已保留，请核对修复后再操作"
BACKFILL = "catalog_assets_accounts_origins_v1"
PAYLOAD_COLUMNS = {"drafts": "content", "tasks": "snapshot", "receipts": "content"}


def _assets(content):
    if not isinstance(content, dict):
        raise ValueError("记录内容不是对象")
    result = []
    for key in ("assets", "screenshots"):
        values = content.get(key, [])
        if not isinstance(values, list):
            raise ValueError("素材列表格式异常")
        for asset in values:
            if not isinstance(asset, dict) or any(not isinstance(asset.get(k), str) or not asset[k]
                                                 for k in ("id", "file")):
                raise ValueError("素材编号或文件名缺失")
        result.extend(values)
    return result


def _validated_assets(table, content):
    assets = _assets(content)
    snapshot = content.get("snapshot", {}) if table == "receipts" else content
    if table == "receipts":
        assets.extend(_assets(snapshot))
    current_music_settings(snapshot)
    if not all(isinstance(snapshot.get(key, ""), str) for key in ("title", "platform_title", "body")):
        raise ValueError("标题或正文格式异常")
    if not all(isinstance(snapshot.get(key, {}), dict) for key in ("library_origin", "publication")):
        raise ValueError("分类或发布设置格式异常")
    if table == "drafts":
        source_index_key(content.get("assets", []))
    return assets


def prepare(db, store):
    # The workspace generation owns PRAGMA user_version. This in-generation
    # marker commits atomically with all data backfills.
    db.execute("CREATE TABLE IF NOT EXISTS catalog_migrations(name TEXT PRIMARY KEY)")
    db.execute("""CREATE TABLE IF NOT EXISTS catalog_recovery(
        source TEXT NOT NULL, record_id TEXT NOT NULL, original NOT NULL, reason TEXT NOT NULL,
        PRIMARY KEY(source, record_id))""")
    if db.execute("SELECT 1 FROM catalog_migrations WHERE name=?", (BACKFILL,)).fetchone():
        return False
    for table, column in PAYLOAD_COLUMNS.items():
        for row in db.execute(f"SELECT * FROM {table} ORDER BY rowid"):
            try:
                content = json.loads(row[column])
                assets = _validated_assets(table, content)
            except (ValueError, TypeError, AttributeError, DomainError, RecursionError):
                db.execute("INSERT INTO catalog_recovery VALUES(?,?,?,?)",
                           (table, row["id"], row[column], RECOVERY_MESSAGE))
                # JSON SQL queries can continue to project other records. Keep this row's
                # identity, relationships and submission fence; preserve its exact bytes above.
                placeholder = {"title": "历史记录待修复", "kind": "image", "assets": []}
                if table == "receipts":
                    placeholder = {"snapshot": placeholder, "screenshots": []}
                db.execute(f"UPDATE {table} SET {column}=? WHERE id=?",
                           (json.dumps(placeholder, ensure_ascii=False), row["id"]))
                if table == "tasks":
                    db.execute("UPDATE tasks SET execution_authorized=0 WHERE id=?", (row["id"],))
                continue
            store._register_assets(db, assets)
            if table == "receipts" and "account_name" not in content:
                account = db.execute("SELECT account_name FROM tasks WHERE id=?", (row["task_id"],)).fetchone()
                content.update(account_name=account[0] if account else "历史账号未记录",
                               account_name_source="migration_baseline")
                db.execute("UPDATE receipts SET content=? WHERE id=?", (json.dumps(content, ensure_ascii=False), row["id"]))
    return True


def finish(db, store):
    placements = LibraryOrganization(store).placements(db)
    for table, column in (("tasks", "snapshot"), ("receipts", "content")):
        for row in db.execute(f"SELECT * FROM {table} ORDER BY rowid"):
            content = json.loads(row[column])
            snapshot = content if table == "tasks" else content.setdefault("snapshot", {})
            if "library_origin" in snapshot:
                continue
            work_id = row["draft_id"] if table == "tasks" else row["work_id"]
            snapshot["library_origin"] = {**placements.get(work_id, {"folder_id": None, "category_path": []}),
                                          "category_source": "migration_baseline"}
            db.execute(f"UPDATE {table} SET {column}=? WHERE id=?",
                       (json.dumps(content, ensure_ascii=False, sort_keys=True), row["id"]))
    db.execute("INSERT INTO catalog_migrations VALUES(?)", (BACKFILL,))


def repair_record(store, table, record_id, corrected):
    """Apply an operator-verified correction to an isolated row, preserving the original."""
    if table not in PAYLOAD_COLUMNS:
        raise ValueError("请选择原稿、计划或回执记录")
    if table == "receipts" and (not isinstance(corrected, dict) or not isinstance(corrected.get("snapshot"), dict)):
        raise ValueError("请提供核对后的回执内容和计划快照")
    assets = _validated_assets(table, corrected)
    with store.write() as db:
        original = db.execute("SELECT original FROM catalog_recovery WHERE source=? AND record_id=?",
                              (table, record_id)).fetchone()
        if original is None:
            raise DomainError("找不到待修复的记录", "not_found", 404)
        store._register_assets(db, assets)
        revision = "control_revision" if table == "tasks" else "revision"
        update = {"receipts": ",attachments_revision=attachments_revision+1", "tasks": ",execution_authorized=0"}.get(table, "")
        if not db.execute(f"UPDATE {table} SET {PAYLOAD_COLUMNS[table]}=?,{revision}={revision}+1{update} WHERE id=?",
                          (json.dumps(corrected, ensure_ascii=False), record_id)).rowcount:
            raise DomainError("找不到原始记录", "not_found", 404)
        db.execute("""CREATE TABLE IF NOT EXISTS catalog_repairs(
            source TEXT NOT NULL, record_id TEXT NOT NULL, original NOT NULL, repaired_at TEXT NOT NULL)""")
        db.execute("INSERT INTO catalog_repairs VALUES(?,?,?,?)",
                   (table, record_id, original["original"], store.catalog_timestamp()))
        db.execute("DELETE FROM catalog_recovery WHERE source=? AND record_id=?", (table, record_id))
        if table == "tasks":
            store._migrate_local_schedules(db, task_id=record_id)
            if db.execute("SELECT 1 FROM catalog_recovery WHERE source='tasks' AND record_id=?", (record_id,)).fetchone():
                raise DomainError("请核对原计划日期后重新修复", "catalog_recovery_required", 409)
