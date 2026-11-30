"""Workspace retention choices and eligibility of closed publication history."""

from datetime import timedelta
import json

from workbench.errors import DomainError
from workbench.publication_history import ACCEPTED_ATTEMPT, ACCEPTED_RECEIPT, ACCEPTED_TASK, ACCEPTED_TASK_AT, RECEIPT_ACCEPTED_AT


DEFAULTS = {
    "orphan_uploads_enabled": True, "orphan_uploads_days": 30,
    "completed_history_enabled": False, "completed_history_days": 180,
    "recycled_history_enabled": False, "recycled_history_days": 180,
    "cleanup_history_enabled": False, "cleanup_history_days": 365,
}


def initialize(db):
    db.execute("CREATE TABLE IF NOT EXISTS retention_settings(id INTEGER PRIMARY KEY CHECK(id=1),content TEXT NOT NULL)")
    db.execute("INSERT OR IGNORE INTO retention_settings VALUES(1,?)", (json.dumps(DEFAULTS),))
    db.execute("""CREATE TABLE IF NOT EXISTS retained_history(
        source TEXT NOT NULL,record_id TEXT NOT NULL,PRIMARY KEY(source,record_id)) WITHOUT ROWID""")
    db.execute("""CREATE TABLE IF NOT EXISTS history_activity(
        source TEXT NOT NULL,record_id TEXT NOT NULL,updated_at TEXT NOT NULL,
        PRIMARY KEY(source,record_id)) WITHOUT ROWID""")
    for table, columns in (("receipts", "content,attachments_revision"), ("tasks", "snapshot,status")):
        db.execute(f"""CREATE TRIGGER IF NOT EXISTS activity_{table} AFTER UPDATE OF {columns} ON {table}
            BEGIN INSERT INTO history_activity VALUES('{table}',NEW.id,strftime('%Y-%m-%dT%H:%M:%fZ','now'))
            ON CONFLICT(source,record_id) DO UPDATE SET updated_at=excluded.updated_at; END""")
        db.execute(f"""CREATE TRIGGER IF NOT EXISTS forget_retention_{table} AFTER DELETE ON {table}
            BEGIN DELETE FROM retained_history WHERE source='{table}' AND record_id=OLD.id;
            DELETE FROM history_activity WHERE source='{table}' AND record_id=OLD.id; END""")


def settings(db):
    return {**DEFAULTS, **json.loads(db.execute("SELECT content FROM retention_settings WHERE id=1").fetchone()[0])}


def update(db, data):
    if not isinstance(data, dict) or not data or set(data) - DEFAULTS.keys():
        raise DomainError("请选择有效的存储保留设置")
    for key, value in data.items():
        if key.endswith("_days"):
            if type(value) is not int or not 1 <= value <= 3650:
                raise DomainError("保留天数须为 1 至 3650 的整数", field=key)
        elif type(value) is not bool:
            raise DomainError("请使用有效的开关值", field=key)
    current = {**settings(db), **data}
    db.execute("UPDATE retention_settings SET content=? WHERE id=1", (json.dumps(current),))
    return current


# Treat a plan and its receipt as a pair. A still-visible or recently recycled
# sibling can rely on the other's acceptance evidence. Wait until both qualify.
PAIRS = f"""WITH history AS (
    SELECT t.id AS task_id,t.id AS plan_id,r.id AS receipt_id,t.trashed_at AS plan_trash,r.trashed_at AS receipt_trash,
        {ACCEPTED_TASK} AS accepted,t.status='cancelled' AS cancelled,
        MAX(COALESCE(julianday(t.created_at),0),COALESCE(julianday(r.created_at),0),
            COALESCE(julianday({ACCEPTED_TASK_AT}),0),
            COALESCE(julianday(json_extract(r.content,'$.platform_publish_at')),0)) AS last_publication
    FROM tasks t LEFT JOIN receipts r ON r.task_id=t.id WHERE t.status IN ('recorded','cancelled')
    UNION ALL
    SELECT r.task_id,NULL,r.id,NULL,r.trashed_at,{ACCEPTED_RECEIPT},r.plan_cancelled,
        MAX(COALESCE(julianday(r.created_at),0),COALESCE(julianday({RECEIPT_ACCEPTED_AT}),0),
            COALESCE(julianday(json_extract(r.content,'$.platform_publish_at')),0))
    FROM receipts r LEFT JOIN tasks t ON t.id=r.task_id WHERE t.id IS NULL
) SELECT * FROM history h WHERE (h.accepted OR h.cancelled)
    AND NOT EXISTS(SELECT 1 FROM execution_attempts e WHERE e.task_id=h.task_id AND
        (e.status='running' OR (h.cancelled AND (e.status='uncertain' OR e.submit_intent_at IS NOT NULL))))
    AND NOT EXISTS(SELECT 1 FROM execution_attempts e LEFT JOIN tasks t ON t.id=e.task_id
        WHERE e.task_id=h.task_id AND (e.status='uncertain' OR e.submit_intent_at IS NOT NULL)
        AND NOT COALESCE({ACCEPTED_ATTEMPT},0))
    AND NOT EXISTS(SELECT 1 FROM publication_checkpoints c WHERE (c.task_id=h.task_id OR c.source_task_id=h.task_id)
        AND (c.lease_id IS NOT NULL OR c.upload_pending=1 OR c.page_closed=0 OR c.state='fenced'))
    AND NOT EXISTS(SELECT 1 FROM receipt_capture_jobs j WHERE j.receipt_id=h.receipt_id AND j.state<>'done')
    AND NOT EXISTS(SELECT 1 FROM collection_outbox o WHERE o.receipt_id=h.receipt_id
        AND (o.sending_pid IS NOT NULL OR o.state NOT IN ('synced','checked')))"""

VISIBLE = """ AND h.accepted AND ((h.plan_id IS NOT NULL AND h.plan_trash IS NULL)
                                  OR (h.receipt_id IS NOT NULL AND h.receipt_trash IS NULL))
    AND h.last_publication>0 AND h.last_publication<julianday(:cutoff)
    AND NOT EXISTS(SELECT 1 FROM retained_history k WHERE (k.source='tasks' AND k.record_id=h.plan_id)
                    OR (k.source='receipts' AND k.record_id=h.receipt_id))
    AND NOT EXISTS(SELECT 1 FROM history_activity a WHERE ((a.source='tasks' AND a.record_id=h.plan_id)
                    OR (a.source='receipts' AND a.record_id=h.receipt_id)) AND julianday(a.updated_at)>=julianday(:cutoff))
    AND NOT EXISTS(SELECT 1 FROM changes c WHERE ((c.entity='plan' AND c.entity_id=h.plan_id)
                    OR (c.entity='receipt' AND c.entity_id=h.receipt_id)) AND julianday(c.created_at)>=julianday(:cutoff))"""

RECYCLED = """ AND (h.plan_id IS NULL OR julianday(h.plan_trash)<julianday(:cutoff))
               AND (h.receipt_id IS NULL OR julianday(h.receipt_trash)<julianday(:cutoff))"""


def _pairs(db, mode, now, policy, task=None):
    cutoff = now - timedelta(days=policy[mode + "_days"])
    scope = VISIBLE if mode == "completed_history" else RECYCLED
    single = " AND h.task_id=:task" if task is not None else ""
    return db.execute(PAIRS + single + scope + " ORDER BY h.task_id",
                      {"cutoff": cutoff.isoformat(), "task": task})


def maintain_history(deletions, mode):
    store = deletions.store
    with store.connect() as db:
        policy = settings(db)
        if not policy[mode + "_enabled"] or db.execute("SELECT 1 FROM catalog_recovery LIMIT 1").fetchone():
            return
        candidates = [row["task_id"] for row in _pairs(db, mode, store.clock(), policy)]
    for task_id in candidates:
        if deletions.stopped.is_set():
            return
        # One short transaction per family. A concurrent change of policy,
        # restoration, new job or edit takes effect before another family is touched.
        with store.write() as db:
            policy = settings(db)
            if not policy[mode + "_enabled"] or db.execute("SELECT 1 FROM catalog_recovery LIMIT 1").fetchone():
                return
            pair = _pairs(db, mode, store.clock(), policy, task_id).fetchone()
            if pair is None:
                continue
            members = [("receipts", "receipts", pair["receipt_id"], pair["receipt_trash"]),
                       ("tasks", "publication-plans", pair["plan_id"], pair["plan_trash"])]
            blockers = store._trash_blockers(db)
            if any((table, item_id) in blockers for table, _, item_id, _ in members):
                continue
            for table, resource, item_id, trashed in members:
                if not item_id:
                    continue
                if mode == "completed_history":
                    if trashed is None:
                        store._recycle(db, table, store._row(db, table, item_id), False, blockers=blockers)
                else:
                    public, _, files = deletions._plan(db, resource, item_id, None)
                    if not public["can_delete"]:
                        db.rollback()
                        break
                    deletions._remove_with_cleanup(db, public, files, preserve_execution=True)
