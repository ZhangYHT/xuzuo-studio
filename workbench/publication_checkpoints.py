"""Keep an owned editor reusable independently from mutable publication copy."""

from datetime import datetime, timedelta, timezone
import json
import os
import re
from uuid import uuid4

from workbench.errors import DomainError
from workbench.process_owner import owns_process, process_started_us


OPAQUE_ID = re.compile(r"[A-Za-z0-9_.:-]{1,256}")
NONCE = re.compile(r"[a-f0-9]{32}")
ACTIVE_CHECKPOINT_SQL = """lease_id IS NOT NULL OR upload_pending=1
    OR (state IN ('invalid','consumed') AND page_closed=0) OR (retired=1 AND page_closed=0)"""
CLEANUP_CHECKPOINT_SQL = "page_closed=0 AND (upload_pending=1 OR state IN ('invalid','consumed') OR retired=1)"
# The worker polls once a second. Allow two quick checks for a browser already
# exiting, then space out further attempts and require an explicit retry.
CLEANUP_DELAYS = (0, 0, 5, 30)
CLEANUP_ATTENTION = "原编辑页多次无法确认已关闭。请关闭该账号的专用 Chrome，再在队列中继续该账号的稿件，或重启序作以复核。"
AWAITING_OPERATOR_SQL = f"page_closed=0 AND cleanup_failures>{len(CLEANUP_DELAYS)}"


def encoded(value):
    return json.dumps(value, ensure_ascii=False, sort_keys=True)


def timestamp():
    return datetime.now(timezone.utc).isoformat(timespec="microseconds")


class PublicationCheckpoints:
    """Own candidate generations, leases and submission fences within Store writes.

    Browser operations remain outside database transactions. An uploaded row is
    a candidate for fresh page verification, never permission to replay a click.
    """

    def __init__(self, store):
        self.store = store
        with store.write() as db:
            db.execute("""CREATE TABLE IF NOT EXISTS publication_checkpoints(
                work_id TEXT NOT NULL,account_id TEXT NOT NULL,
                checkpoint_id TEXT NOT NULL UNIQUE,task_id TEXT NOT NULL,
                source_task_id TEXT NOT NULL,source_attempt_id TEXT NOT NULL,
                state TEXT NOT NULL,lease_id TEXT,lease_attempt_id TEXT,
                owner_pid INTEGER,heartbeat_at TEXT,content TEXT NOT NULL,
                page_closed INTEGER NOT NULL DEFAULT 1,
                upload_pending INTEGER NOT NULL DEFAULT 0,
                retired INTEGER NOT NULL DEFAULT 0,error TEXT,updated_at TEXT NOT NULL,
                PRIMARY KEY(work_id,account_id))""")
            columns = {row[1] for row in db.execute("PRAGMA table_info(publication_checkpoints)")}
            for name, kind in (("owner_started_us", "INTEGER"), ("cleanup_failures", "INTEGER NOT NULL DEFAULT 0"),
                               ("cleanup_after", "TEXT"), ("cleanup_error_code", "TEXT")):
                if name not in columns:
                    db.execute(f"ALTER TABLE publication_checkpoints ADD COLUMN {name} {kind}")
            if "upload_pending" not in columns:
                db.execute("ALTER TABLE publication_checkpoints ADD COLUMN upload_pending INTEGER NOT NULL DEFAULT 0")
                db.execute("UPDATE publication_checkpoints SET upload_pending=1 WHERE state='uploading' AND page_closed=0")

    @staticmethod
    def media(snapshot):
        return {"kind": snapshot.get("kind", "image"),
                "asset_ids": [asset["id"] for asset in snapshot.get("assets", [])]}

    @staticmethod
    def has_active_operation(db, *, dispatch=False):
        """Include abandoned transfers until their exact owned page is settled."""
        condition = ACTIVE_CHECKPOINT_SQL
        if dispatch:
            # After escalation an already settled upload only fences its own
            # account. A possibly active transfer still fences every browser.
            condition = f"({condition}) AND (lease_id IS NOT NULL OR upload_pending=1 OR cleanup_failures<=?)"
        return bool(db.execute(f"""SELECT
            EXISTS(SELECT 1 FROM execution_attempts WHERE status='running') OR
            EXISTS(SELECT 1 FROM receipt_capture_jobs WHERE state='running') OR
            EXISTS(SELECT 1 FROM publication_checkpoints WHERE {condition})""",
                               (len(CLEANUP_DELAYS),) if dispatch else ()).fetchone()[0])

    @staticmethod
    def waiting_for_cleanup(db):
        """An earlier editor holds the global slot outside a running job."""
        return bool(db.execute(f"""SELECT
            EXISTS(SELECT 1 FROM publication_checkpoints WHERE {CLEANUP_CHECKPOINT_SQL}
                AND (upload_pending=1 OR lease_id IS NOT NULL OR cleanup_failures<=?))
            AND NOT EXISTS(SELECT 1 FROM execution_attempts WHERE status='running')
            AND NOT EXISTS(SELECT 1 FROM receipt_capture_jobs WHERE state='running')""", (len(CLEANUP_DELAYS),)).fetchone()[0])

    def _row(self, db, checkpoint_id):
        return db.execute("SELECT * FROM publication_checkpoints WHERE checkpoint_id=?",
                          (checkpoint_id,)).fetchone()

    def _descriptor(self, row, expected=None):
        content = json.loads(row["content"])
        media = {key: content[key] for key in ("kind", "asset_ids")}
        return {"id": row["checkpoint_id"], "work_id": row["work_id"],
                "account_id": row["account_id"], "task_id": row["task_id"],
                "source_attempt_id": row["source_attempt_id"],
                "lease_id": row["lease_id"], "state": row["state"],
                **media, "page": content["page"],
                "media_evidence": content["media_evidence"],
                "page_closed": bool(row["page_closed"]),
                "upload_pending": bool(row["upload_pending"]),
                "retired": bool(row["retired"]),
                "cleanup_failures": row["cleanup_failures"], "cleanup_after": row["cleanup_after"],
                "cleanup_error_code": row["cleanup_error_code"],
                "cleanup_needs_attention": row["cleanup_failures"] > len(CLEANUP_DELAYS),
                "media_matches": expected is None or media == expected}

    def _reserve(self, db, task, attempt_id):
        checkpoint_id, lease_id = uuid4().hex, uuid4().hex
        content = {"schema_version": 1, **self.media(json.loads(task["snapshot"])),
                   "page": {"target_id": "", "nonce": uuid4().hex},
                   "media_evidence": None}
        stamp = timestamp()
        db.execute("""INSERT INTO publication_checkpoints(
            work_id,account_id,checkpoint_id,task_id,source_task_id,source_attempt_id,
            state,lease_id,lease_attempt_id,owner_pid,owner_started_us,heartbeat_at,content,updated_at)
            VALUES(?,?,?,?,?,?,'reserved',?,?,?,?,?,?,?)
            ON CONFLICT(work_id,account_id) DO UPDATE SET
            checkpoint_id=excluded.checkpoint_id,task_id=excluded.task_id,
            source_task_id=excluded.source_task_id,source_attempt_id=excluded.source_attempt_id,
            state='reserved',lease_id=excluded.lease_id,lease_attempt_id=excluded.lease_attempt_id,
            owner_pid=excluded.owner_pid,owner_started_us=excluded.owner_started_us,heartbeat_at=excluded.heartbeat_at,
            cleanup_failures=0,cleanup_after=NULL,cleanup_error_code=NULL,
            content=excluded.content,page_closed=1,upload_pending=0,retired=0,error=NULL,updated_at=excluded.updated_at""",
                   (task["draft_id"], task["account_id"], checkpoint_id, task["id"],
                    task["id"], attempt_id, lease_id, attempt_id, os.getpid(), process_started_us(os.getpid()), stamp,
                    encoded(content), stamp))
        return self._descriptor(self._row(db, checkpoint_id))

    def claim(self, db, task, attempt_id):
        row = db.execute("SELECT * FROM publication_checkpoints WHERE work_id=? AND account_id=?",
                         (task["draft_id"], task["account_id"])).fetchone()
        expected = self.media(json.loads(task["snapshot"]))
        if row is not None and row["state"] == "fenced":
            raise DomainError("原投稿结果尚未核对，不能复用或替换编辑页", "checkpoint_unavailable", 409)
        if row is None or row["page_closed"]:
            return self._reserve(db, task, attempt_id)
        if row["lease_id"] or row["state"] in {"uploading", "fenced", "consumed"} or row["retired"]:
            raise DomainError("原编辑页尚需核对或收尾，不能开始新的上传", "checkpoint_unavailable", 409)
        lease_id, stamp = uuid4().hex, timestamp()
        db.execute("""UPDATE publication_checkpoints SET task_id=?,lease_id=?,lease_attempt_id=?,
            owner_pid=?,owner_started_us=?,heartbeat_at=?,updated_at=? WHERE checkpoint_id=?""",
                   (task["id"], lease_id, attempt_id, os.getpid(), process_started_us(os.getpid()), stamp, stamp, row["checkpoint_id"]))
        current = self._row(db, row["checkpoint_id"])
        descriptor = self._descriptor(current, expected)
        if not descriptor["media_matches"]:
            db.execute("UPDATE publication_checkpoints SET state='invalid',error=? WHERE checkpoint_id=?",
                       ("作品素材顺序已改变，原编辑页需要关闭后重新上传", row["checkpoint_id"]))
            descriptor = self._descriptor(self._row(db, row["checkpoint_id"]), expected)
        return descriptor

    def _owned(self, db, checkpoint_id, lease_id):
        row = self._row(db, checkpoint_id)
        if not row or not lease_id or row["lease_id"] != lease_id or row["owner_pid"] != os.getpid():
            raise DomainError("上传断点归属已改变，请保留当前页面等待核对", "checkpoint_stale", 409)
        if row["lease_attempt_id"]:
            attempt = db.execute("SELECT * FROM execution_attempts WHERE id=? AND task_id=? AND status='running'",
                                 (row["lease_attempt_id"], row["task_id"])).fetchone()
            if not attempt or attempt["owner_pid"] != os.getpid():
                raise DomainError("本次发布已结束，旧页面回调不能更新断点", "checkpoint_stale", 409)
        return row

    @staticmethod
    def _only(data, keys):
        if not isinstance(data, dict) or set(data) != set(keys):
            raise DomainError("上传断点观察字段有误", "checkpoint_invalid", 422)

    def _page(self, data, content, *, attached=False):
        self._only(data, {"page"})
        page = data["page"]
        self._only(page, {"target_id", "nonce"})
        if not isinstance(page["nonce"], str) or not NONCE.fullmatch(page["nonce"]):
            raise DomainError("编辑页归属标记有误", "checkpoint_invalid", 422)
        if not isinstance(page["target_id"], str) or not OPAQUE_ID.fullmatch(page["target_id"]):
            raise DomainError("编辑页标识有误", "checkpoint_invalid", 422)
        expected = content["page"]
        if page["nonce"] != expected["nonce"] or (not attached and page != expected):
            raise DomainError("编辑页归属已经改变", "checkpoint_stale", 409)
        return dict(page)

    def _evidence(self, data, content):
        self._only(data, {"media_evidence"})
        evidence = data["media_evidence"]
        self._only(evidence, {"kind", "media_ids", "observed_at"})
        media_ids = evidence["media_ids"]
        if (evidence["kind"] != content["kind"] or not isinstance(media_ids, list)
                or len(media_ids) != len(content["asset_ids"]) or not media_ids
                or any(not isinstance(item, str) or not OPAQUE_ID.fullmatch(item) for item in media_ids)):
            raise DomainError("上传完成证据与本条素材不一致", "checkpoint_invalid", 422)
        try:
            observed = datetime.fromisoformat(evidence["observed_at"])
            if observed.tzinfo is None:
                raise ValueError
        except (TypeError, ValueError):
            raise DomainError("上传完成观察时间须包含时区", "checkpoint_invalid", 422) from None
        return {"kind": evidence["kind"], "media_ids": list(media_ids),
                "observed_at": observed.astimezone(timezone.utc).isoformat(timespec="microseconds")}

    def update(self, db, checkpoint_id, lease_id, event, data):
        row = self._owned(db, checkpoint_id, lease_id)
        content = json.loads(row["content"])
        state, closed, error = row["state"], row["page_closed"], row["error"]
        upload_pending = row["upload_pending"]
        if event == "editor_attached":
            page = self._page(data, content, attached=True)
            if state == "uploading" and not error and content["page"] == page:
                return self._descriptor(row)
            if state != "reserved" or not row["lease_attempt_id"] or row["retired"]:
                raise DomainError("当前断点不能绑定新的编辑页", "checkpoint_state_conflict", 409)
            content["page"], state, closed = page, "uploading", 0
            upload_pending = 1
        elif event == "upload_complete":
            evidence = self._evidence(data, content)
            if state == "uploaded" and content["media_evidence"] == evidence:
                return self._descriptor(row)
            settling_fence = state in {"fenced", "consumed"} and upload_pending
            if (state not in {"uploading", "uploaded"} and not settling_fence) or closed or row["retired"] or error:
                raise DomainError("当前断点不能登记上传完成", "checkpoint_state_conflict", 409)
            previous = content["media_evidence"]
            if previous and previous["media_ids"] != evidence["media_ids"]:
                raise DomainError("编辑页中的素材标识已改变，请重新核对素材", "checkpoint_media_changed", 409)
            content["media_evidence"], upload_pending, error = evidence, 0, None
            if not settling_fence:
                state = "uploaded"
        elif event == "invalidated":
            self._only(data, {"reason"})
            reason = data["reason"]
            if not isinstance(reason, str) or not reason.strip() or len(reason) > 500:
                raise DomainError("请提供简短的断点失效原因", "checkpoint_invalid", 422)
            if state in {"fenced", "consumed"}:
                raise DomainError("已进入提交的断点须先核对结果", "checkpoint_state_conflict", 409)
            state = "invalid"
            error = reason.strip()
        elif event == "page_closed":
            self._page(data, content)
            closed, upload_pending = 1, 0
            if state not in {"fenced", "consumed"}:
                state = "invalid"
        else:
            raise DomainError("不支持的上传断点操作", "checkpoint_invalid", 422)
        stamp = timestamp()
        db.execute("""UPDATE publication_checkpoints SET state=?,content=?,page_closed=?,upload_pending=?,error=?,
            heartbeat_at=?,updated_at=? WHERE checkpoint_id=?""",
                   (state, encoded(content), closed, upload_pending, error, stamp, stamp, checkpoint_id))
        if event == "page_closed" and row["lease_attempt_id"] and state == "invalid" and not row["retired"]:
            task = self.store._row(db, "tasks", row["task_id"], True)
            account = db.execute("SELECT status,trashed_at FROM accounts WHERE id=?", (task["account_id"],)).fetchone()
            can_continue = (task["status"] == "running" and not task["cancel_requested"]
                            and not task["pause_requested"] and not task["trashed_at"]
                            and account and account["status"] == "active" and not account["trashed_at"])
            if can_continue:
                return self._reserve(db, task, row["lease_attempt_id"])
        if not row["lease_attempt_id"] and (closed or event == "upload_complete"):
            self._release(db, checkpoint_id)
        if closed or event == "upload_complete":
            db.execute("UPDATE publication_checkpoints SET cleanup_failures=0,cleanup_after=NULL,cleanup_error_code=NULL WHERE checkpoint_id=?", (checkpoint_id,))
        return self._descriptor(self._row(db, checkpoint_id))

    @staticmethod
    def _release(db, checkpoint_id):
        db.execute("""UPDATE publication_checkpoints SET lease_id=NULL,lease_attempt_id=NULL,
            owner_pid=NULL,owner_started_us=NULL,heartbeat_at=NULL WHERE checkpoint_id=?""", (checkpoint_id,))

    def fence(self, db, task_id, attempt_id):
        row = db.execute("SELECT * FROM publication_checkpoints WHERE task_id=? AND lease_attempt_id=?",
                         (task_id, attempt_id)).fetchone()
        if not row:
            return
        if row["retired"] or row["upload_pending"] or row["state"] not in {"reserved", "uploaded"}:
            raise DomainError("素材尚未确认上传完成，不能提交", "checkpoint_upload_unsettled", 409)
        db.execute("UPDATE publication_checkpoints SET state='fenced',updated_at=? WHERE checkpoint_id=?",
                   (timestamp(), row["checkpoint_id"]))

    def finish(self, db, task_id, attempt_id, *, uncertain=False):
        row = db.execute("SELECT * FROM publication_checkpoints WHERE task_id=? AND lease_attempt_id=?",
                         (task_id, attempt_id)).fetchone()
        if not row:
            return
        if row["upload_pending"]:
            raise DomainError("原编辑页仍在上传，请先等待完成或确认终止上传", "checkpoint_upload_unsettled", 409)
        if uncertain:
            db.execute("UPDATE publication_checkpoints SET state='fenced',updated_at=? WHERE checkpoint_id=?",
                       (timestamp(), row["checkpoint_id"]))
        self._release(db, row["checkpoint_id"])

    def consume(self, db, task_id):
        rows = db.execute("SELECT checkpoint_id FROM publication_checkpoints WHERE task_id=?", (task_id,)).fetchall()
        for row in rows:
            db.execute("UPDATE publication_checkpoints SET state='consumed',updated_at=? WHERE checkpoint_id=?",
                       (timestamp(), row["checkpoint_id"]))
            self._release(db, row["checkpoint_id"])

    def resolve_not_submitted(self, db, task_id):
        for row in db.execute("SELECT * FROM publication_checkpoints WHERE task_id=? AND state='fenced'", (task_id,)).fetchall():
            content = json.loads(row["content"])
            state = "uploaded" if content["media_evidence"] and not row["page_closed"] and not row["retired"] else "invalid"
            db.execute("UPDATE publication_checkpoints SET state=?,updated_at=? WHERE checkpoint_id=?",
                       (state, timestamp(), row["checkpoint_id"]))

    def recover(self, db, process_alive):
        for row in db.execute("SELECT * FROM publication_checkpoints WHERE lease_id IS NOT NULL").fetchall():
            attempt = (db.execute("SELECT status,submit_intent_at FROM execution_attempts WHERE id=?",
                                  (row["lease_attempt_id"],)).fetchone() if row["lease_attempt_id"] else None)
            if ((not row["lease_attempt_id"] or attempt and attempt["status"] == "running")
                    and owns_process(row["owner_pid"], row["owner_started_us"], row["heartbeat_at"], alive=process_alive)):
                continue
            if attempt and attempt["submit_intent_at"] and row["state"] != "consumed":
                db.execute("UPDATE publication_checkpoints SET state='fenced',updated_at=? WHERE checkpoint_id=?",
                           (timestamp(), row["checkpoint_id"]))
            self._release(db, row["checkpoint_id"])

    def claim_recovery(self, db):
        busy = db.execute("""SELECT
            EXISTS(SELECT 1 FROM execution_attempts WHERE status='running') OR
            EXISTS(SELECT 1 FROM receipt_capture_jobs WHERE state='running') OR
            EXISTS(SELECT 1 FROM publication_checkpoints WHERE lease_id IS NOT NULL)""").fetchone()[0]
        if busy:
            return None
        row = db.execute(f"""SELECT * FROM publication_checkpoints WHERE {CLEANUP_CHECKPOINT_SQL}
            AND cleanup_failures<=? AND (cleanup_after IS NULL OR julianday(cleanup_after)<=julianday(?))
            ORDER BY updated_at,checkpoint_id LIMIT 1""", (len(CLEANUP_DELAYS), timestamp())).fetchone()
        if not row:
            return None
        stamp, lease_id = timestamp(), uuid4().hex
        db.execute("""UPDATE publication_checkpoints SET lease_id=?,lease_attempt_id=NULL,
            owner_pid=?,owner_started_us=?,heartbeat_at=?,updated_at=? WHERE checkpoint_id=?""",
                   (lease_id, os.getpid(), process_started_us(os.getpid()), stamp, stamp, row["checkpoint_id"]))
        return self._descriptor(self._row(db, row["checkpoint_id"]))

    def heartbeat(self, db, attempt_id):
        db.execute("UPDATE publication_checkpoints SET heartbeat_at=? WHERE lease_attempt_id=?",
                   (timestamp(), attempt_id))

    def cleanup_failed(self, db, descriptor, code, *, uncertain=False):
        row = self._owned(db, descriptor["id"], descriptor["lease_id"])
        failures = row["cleanup_failures"] + 1
        attention = failures > len(CLEANUP_DELAYS)
        current = datetime.fromisoformat(timestamp())
        due = None if attention else (current + timedelta(seconds=CLEANUP_DELAYS[failures - 1])).isoformat()
        db.execute("""UPDATE publication_checkpoints SET cleanup_failures=?,cleanup_after=?,cleanup_error_code=?,updated_at=?
            WHERE checkpoint_id=?""", (failures, due, code, current.isoformat(), descriptor["id"]))
        if attention:
            # No page-close or upload-complete evidence was observed. Preserve
            # the target, document nonce and pending transfer across restarts.
            if uncertain:
                db.execute("""UPDATE publication_checkpoints SET state='fenced'
                    WHERE checkpoint_id=? AND state<>'consumed'""", (descriptor["id"],))
            self._release(db, descriptor["id"])
            db.execute("""UPDATE tasks SET last_error=?,last_error_code='checkpoint_cleanup_attention',
                control_revision=control_revision+1 WHERE id=? AND status IN ('paused','unknown','reconciling')""",
                       (CLEANUP_ATTENTION, row["task_id"]))
        return attention

    @staticmethod
    def attention(db):
        rows = db.execute(f"""SELECT c.account_id,COALESCE(a.name,t.account_name,c.account_id) AS account_name,
            c.task_id,c.checkpoint_id,c.upload_pending,c.cleanup_failures,c.cleanup_error_code
            FROM publication_checkpoints c LEFT JOIN accounts a ON a.id=c.account_id
            LEFT JOIN tasks t ON t.id=c.task_id WHERE {AWAITING_OPERATOR_SQL} ORDER BY c.updated_at,c.checkpoint_id""")
        return [dict(row) for row in rows]

    @staticmethod
    def retry_cleanup(db, account_id=None):
        db.execute(f"""UPDATE publication_checkpoints SET cleanup_failures=0,cleanup_after=NULL,cleanup_error_code=NULL
            WHERE {AWAITING_OPERATOR_SQL} AND (? IS NULL OR account_id=?)""", (account_id, account_id))

    def retire_resource(self, db, resource, item_id):
        """Retain exact page ownership for cleanup after its work/account is removed."""
        column = {"works": "work_id", "accounts": "account_id"}.get(resource)
        if column is None:
            return []
        rows = db.execute(f"SELECT * FROM publication_checkpoints WHERE {column}=?", (item_id,)).fetchall()
        for row in rows:
            state = row["state"] if row["state"] in {"fenced", "consumed", "uploading"} else "invalid"
            db.execute("UPDATE publication_checkpoints SET retired=1,state=?,updated_at=? WHERE checkpoint_id=?",
                       (state, timestamp(), row["checkpoint_id"]))
        return [self._descriptor(self._row(db, row["checkpoint_id"])) for row in rows]
