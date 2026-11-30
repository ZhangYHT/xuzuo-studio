"""Persist what was selected, including targets that never produced a plan."""

import json
import re
import sqlite3

from workbench.content_text import snapshot_title_label, work_label
from workbench.errors import DomainError


def init_batches(db):
    db.execute("""CREATE TABLE IF NOT EXISTS publication_batch_selections(
        batch_id TEXT NOT NULL, selection_key TEXT NOT NULL, work_id TEXT NOT NULL, account_id TEXT NOT NULL,
        task_id TEXT, work_label TEXT NOT NULL, account_label TEXT NOT NULL, result TEXT NOT NULL,
        PRIMARY KEY(batch_id,selection_key))""")
    db.execute("CREATE INDEX IF NOT EXISTS batch_task_members ON tasks(batch_id)")
    db.execute("""CREATE TABLE IF NOT EXISTS publication_batch_intents(
        id TEXT PRIMARY KEY, expected INTEGER NOT NULL, start INTEGER NOT NULL,
        atomic_start INTEGER NOT NULL DEFAULT 0, registration_complete INTEGER NOT NULL DEFAULT 0)""")
    columns = {row["name"] for row in db.execute("PRAGMA table_info(publication_batch_intents)")}
    for column in ("atomic_start", "registration_complete"):
        if column not in columns:
            db.execute(f"ALTER TABLE publication_batch_intents ADD COLUMN {column} INTEGER NOT NULL DEFAULT 0")
    if "atomic_start" in columns and "registration_complete" not in columns:
        db.execute("""UPDATE publication_batch_intents AS i SET registration_complete=1 WHERE atomic_start=1
            AND expected=(SELECT COUNT(*) FROM publication_batch_selections s WHERE s.batch_id=i.id)""")


def batch_identifier(data, generate):
    if "operation_id" not in data:
        return generate()
    value = data["operation_id"]
    if not isinstance(value, str) or not re.fullmatch(r"[a-f0-9]{32}", value):
        raise DomainError("本批操作编号无效，请重新打开发布安排", field="operation_id")
    return value


INCOMPLETE_ATOMIC_BATCH = """EXISTS(SELECT 1 FROM publication_batch_intents intent
    WHERE intent.id=t.batch_id AND intent.atomic_start=1 AND intent.registration_complete=0)"""


def require_batch_registered(db, task_id):
    if db.execute(f"SELECT 1 FROM tasks t WHERE t.id=? AND {INCOMPLETE_ATOMIC_BATCH}", (task_id,)).fetchone():
        raise DomainError("本批还未登记完整，请先完成刚才的发布确认", "batch_incomplete", 409)


def declare_intent(db, batch_id, data, start, chunk_size, *, atomic_start=False):
    """Register a bounded prefix. Return completeness for atomic confirmations."""
    previous = db.execute("SELECT expected,start,atomic_start FROM publication_batch_intents WHERE id=?",
                          (batch_id,)).fetchone()
    conflict = DomainError("这次确认的范围已经变化，请查看已登记部分", "batch_scope_conflict", 409)
    if "expected_targets" not in data:
        if "chunk_offset" in data or (previous and previous["atomic_start"]):
            raise conflict
        if atomic_start and db.execute("SELECT 1 FROM publication_batches WHERE id=?", (batch_id,)).fetchone():
            raise conflict
        return None
    count = data["expected_targets"]
    if type(count) is not int or not chunk_size <= count < 2**63:
        raise DomainError("本批份数与所选项目不符", field="expected_targets")
    if atomic_start and count > chunk_size and "operation_id" not in data:
        raise DomainError("分段确认请携带本批操作编号", field="operation_id")
    received = db.execute("SELECT COUNT(*) FROM publication_batch_selections WHERE batch_id=?", (batch_id,)).fetchone()[0]
    scope = (count, int(start), int(atomic_start))
    if (previous and tuple(previous) != scope) or received + chunk_size > count:
        raise conflict
    if previous is None and atomic_start and db.execute("SELECT 1 FROM publication_batches WHERE id=?", (batch_id,)).fetchone():
        raise conflict
    offset = data.get("chunk_offset", received)
    if type(offset) is not int or offset != received:
        raise conflict
    if previous is None:
        db.execute("INSERT INTO publication_batch_intents(id,expected,start,atomic_start) VALUES(?,?,?,?)",
                   (batch_id, *scope))
    return received + chunk_size == count if atomic_start else None


def summaries(db):
    return [dict(row) for row in db.execute("""WITH recent AS (
        SELECT id,created_at,rowid AS position FROM publication_batches ORDER BY created_at DESC,rowid DESC LIMIT 100),
        members AS (SELECT s.batch_id,s.task_id,json_extract(s.result,'$.ok') AS accepted
            FROM publication_batch_selections s JOIN recent b ON b.id=s.batch_id
            UNION ALL SELECT t.batch_id,t.id,1 FROM tasks t JOIN recent b ON b.id=t.batch_id
                WHERE NOT EXISTS (SELECT 1 FROM publication_batch_selections s
                    WHERE s.batch_id=t.batch_id AND s.task_id=t.id))
        SELECT b.id,b.created_at,COUNT(m.batch_id) AS selected,COALESCE(SUM(m.accepted),0) AS total,
            COUNT(CASE WHEN m.accepted AND t.status='recorded' THEN 1 END) AS submitted,
            COUNT(CASE WHEN m.accepted AND t.status='paused' THEN 1 END) AS paused,
            COUNT(CASE WHEN m.accepted AND t.status IN ('unknown','reconciling') THEN 1 END) AS uncertain
        FROM recent b LEFT JOIN members m ON m.batch_id=b.id LEFT JOIN tasks t ON t.id=m.task_id
        GROUP BY b.id ORDER BY b.created_at DESC,b.position DESC""")]


def remember_targets(db, batch_id, items):
    works = tuple({item.get("work_id") or item["id"] for item in items})
    accounts = {row["id"]: row for row in db.execute("SELECT id,name,platform_id FROM accounts")}
    placeholders = ",".join("?" for _ in works)
    contents = {row["id"]: json.loads(row["content"]) for row in db.execute(
        f"SELECT id,content FROM drafts WHERE id IN ({placeholders})", works)}
    for item in items:
        work_id = item.get("work_id") or item["id"]
        account = item.get("account_id") or ""
        if not account and item.get("task_id"):
            existing = db.execute("SELECT account_id FROM tasks WHERE id=?", (item["task_id"],)).fetchone()
            account = existing["account_id"] if existing else ""
        content = contents.get(work_id, {})
        target = accounts.get(account)
        recorded = {**item, "platform_id": item.get("platform_id") or (target["platform_id"] if target else ""),
                    "publication": item.get("publication", content.get("publication", {}))}
        try:
            selection_key = item.get("selection_key") or json.dumps((work_id, account))
            db.execute("""INSERT INTO publication_batch_selections
                (batch_id,selection_key,work_id,account_id,task_id,work_label,account_label,result)
                VALUES(?,?,?,?,?,?,?,?)""",
                       (batch_id, selection_key, work_id, account, item.get("task_id"), work_label(content) if content else "作品不存在",
                        target["name"] if target else "账号不可用", json.dumps(recorded, ensure_ascii=False)))
        except sqlite3.IntegrityError:
            raise DomainError("本次确认中已经包含这个作品与账号，请刷新本批进度", "batch_target_duplicate", 409) from None


def progress(db, batch_id):
    batch = db.execute("SELECT * FROM publication_batches WHERE id=?", (batch_id,)).fetchone()
    if not batch:
        raise DomainError("未找到这批发布安排", "not_found", 404)
    rows = []
    selected = db.execute("""SELECT s.*,t.status,t.phase,t.last_error,t.execution_authorized,t.snapshot
        FROM publication_batch_selections s LEFT JOIN tasks t ON t.id=s.task_id
        WHERE s.batch_id=? ORDER BY s.rowid""", (batch_id,))
    for row in selected:
        item = json.loads(row["result"])
        snapshot = json.loads(row["snapshot"]) if row["snapshot"] else {}
        rows.append({**item, "work_label": row["work_label"], "account_label": row["account_label"],
                     "account_id": row["account_id"], "platform_id": snapshot.get("platform_id", item.get("platform_id", "douyin")),
                     "status": (row["status"] or "archived") if item["ok"] else "not_created",
                     "phase": row["phase"], "error": row["last_error"] or item.get("error", ""),
                     "execution_authorized": bool(row["execution_authorized"]),
                     "publication": snapshot.get("publication", item.get("publication") or {}),
                     "execution_method": snapshot.get("execution_method") or item.get("execution_method", ""),
                     "local_due_at": snapshot.get("local_due_at") or item.get("local_due_at")})
    # Previously released versions recorded only the successful plans.
    for row in db.execute("""SELECT t.* FROM tasks t WHERE t.batch_id=? AND NOT EXISTS(
            SELECT 1 FROM publication_batch_selections s WHERE s.batch_id=t.batch_id AND s.task_id=t.id)
            ORDER BY t.created_at,t.rowid""", (batch_id,)):
        snapshot = json.loads(row["snapshot"])
        rows.append({"id": row["draft_id"], "work_id": row["draft_id"], "work_label": snapshot_title_label(snapshot),
                     "task_id": row["id"], "account_id": row["account_id"], "account_label": row["account_name"],
                     "platform_id": snapshot.get("platform_id", "douyin"), "status": row["status"],
                     "phase": row["phase"], "error": row["last_error"] or "", "ok": True,
                     "execution_authorized": bool(row["execution_authorized"]), "publication": snapshot.get("publication", {}),
                     "execution_method": snapshot.get("execution_method", ""), "local_due_at": snapshot.get("local_due_at")})
    if any(item.get("local_due_at") and item["status"] == "ready" for item in rows):
        positions = local_queue_positions(db)
        for item in rows:
            if item.get("task_id") in positions:
                item["queue_ahead"] = positions[item["task_id"]]
    intent = db.execute("SELECT expected FROM publication_batch_intents WHERE id=?", (batch_id,)).fetchone()
    return {"batch_id": batch_id, "created_at": batch["created_at"], "items": rows,
            "expected_targets": intent["expected"] if intent else len(rows)}


def local_queue_positions(db):
    running = db.execute("SELECT count(*) FROM execution_attempts WHERE status='running'").fetchone()[0]
    order = db.execute("""SELECT t.id FROM tasks t JOIN accounts a ON a.id=t.account_id
        JOIN drafts d ON d.id=t.draft_id WHERE t.status='ready' AND t.local_due_at IS NOT NULL
        AND t.execution_authorized=1 AND t.trashed_at IS NULL AND a.trashed_at IS NULL AND d.trashed_at IS NULL
        AND a.status='active' AND NOT EXISTS (SELECT 1 FROM receipts r WHERE r.task_id=t.id)
        AND NOT EXISTS (SELECT 1 FROM execution_attempts e WHERE e.task_id=t.id
            AND (e.submit_intent_at IS NOT NULL OR e.status='uncertain'))
        ORDER BY t.local_due_at,t.created_at,t.rowid""")
    return {row[0]: index for index, row in enumerate(order, running)}
