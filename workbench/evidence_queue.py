"""Persist screenshot work independently from successful publication receipts."""

from datetime import datetime, timedelta, timezone
import json
import os
import re
from urllib.parse import urlsplit
import uuid

from workbench.errors import DomainError
from workbench.process_owner import owns_process, process_started_us
from workbench.publication_checkpoints import AWAITING_OPERATOR_SQL


RETRY_SECONDS = (30, 120, 600)
POST_ID = re.compile(r"[0-9]{18,20}")
RECEIPT_SOURCE_JOINS = """LEFT JOIN tasks t ON t.id=r.task_id
    LEFT JOIN drafts d ON d.id=COALESCE(r.work_id,t.draft_id)"""
SOURCE_RECYCLED_MESSAGE = "关联作品或计划在回收站，恢复后将继续截图"


def encoded(value):
    return json.dumps(value, ensure_ascii=False, sort_keys=True)


def aware_time(value):
    try:
        parsed = datetime.fromisoformat(value)
    except (TypeError, ValueError):
        return None
    return parsed.astimezone(timezone.utc) if parsed.tzinfo is not None else None


def publisher_identity(value):
    if not isinstance(value, dict):
        return {}
    return {key: value[key].strip() for key in ("handle", "sec_uid")
            if isinstance(value.get(key), str) and value[key].strip()}


def capture_target(content):
    """Return a bounded public Douyin URL and its known publication identifier."""
    kind = content.get("snapshot", {}).get("kind", content.get("kind"))
    if kind not in {"image", "video"}:
        raise DomainError("回执缺少有效的作品类型", "capture_target_invalid", 409)
    identifier = str(content.get("platform_post_id") or "")
    if identifier and not POST_ID.fullmatch(identifier):
        raise DomainError("回执的投稿ID格式有误", "capture_target_invalid", 409)
    url = content.get("url") or ""
    if not isinstance(url, str) or len(url) > 2000:
        raise DomainError("截图作品链接格式有误", "capture_link_invalid", 409)
    url = url.strip()
    if not url:
        if identifier:
            page = "video" if kind == "video" else "note"
            url = f"https://www.douyin.com/{page}/{identifier}"
        return {"url": url, "platform_post_id": identifier, "kind": kind}
    try:
        parsed = urlsplit(url)
        valid = (parsed.scheme == "https" and parsed.netloc == "www.douyin.com"
                 and not parsed.query and not parsed.fragment and not any(character.isspace() for character in url))
    except ValueError:
        valid = False
    if not valid:
        raise DomainError("请补充完整作品页链接，格式为 https://www.douyin.com/video/投稿ID 或 /note/投稿ID", "capture_link_invalid", 409)
    match = re.fullmatch(r"/(video|note)/([0-9]{18,20})", parsed.path)
    page = "video" if kind == "video" else "note"
    if not match:
        raise DomainError("请补充包含18至20位投稿ID的完整作品页链接", "capture_link_invalid", 409)
    if match[1] != page or identifier and identifier != match[2]:
        raise DomainError("截图链接与作品类型或投稿ID不一致", "capture_target_invalid", 409)
    identifier = match[2]
    return {"url": url, "platform_post_id": identifier, "kind": kind}


class ReceiptCaptures:
    def __init__(self, store, *, clock=None, process_alive=None):
        self.store = store
        self.clock = clock or (lambda: datetime.now(timezone.utc))
        self.process_alive = process_alive
        with store.write() as db:
            db.execute("""CREATE TABLE IF NOT EXISTS receipt_capture_jobs(
                receipt_id TEXT PRIMARY KEY,account_id TEXT NOT NULL,state TEXT NOT NULL,
                attempts INTEGER NOT NULL DEFAULT 0,next_attempt_at TEXT,error TEXT,
                owner_pid INTEGER,started_at TEXT,updated_at TEXT NOT NULL,
                lease_id TEXT,frozen TEXT,heartbeat_at TEXT,error_code TEXT)""")
            columns = {row[1] for row in db.execute("PRAGMA table_info(receipt_capture_jobs)")}
            if "owner_started_us" not in columns:
                db.execute("ALTER TABLE receipt_capture_jobs ADD COLUMN owner_started_us INTEGER")
            if "error_code" not in columns:
                db.execute("ALTER TABLE receipt_capture_jobs ADD COLUMN error_code TEXT")
            for column in ("completed_lease_id", "completed_asset_id"):
                if column not in columns:
                    db.execute(f"ALTER TABLE receipt_capture_jobs ADD COLUMN {column} TEXT")
            db.execute("CREATE UNIQUE INDEX IF NOT EXISTS one_running_capture_per_account ON receipt_capture_jobs(account_id) WHERE state='running'")
            db.execute("""CREATE INDEX IF NOT EXISTS capture_due ON receipt_capture_jobs(next_attempt_at)
                WHERE state IN ('queued','retry')""")

    def _now(self):
        return self.clock().astimezone(timezone.utc)

    def _timestamp(self):
        return self._now().isoformat(timespec="microseconds")

    def _publication_at(self, content):
        value = content.get("platform_publish_at")
        if not value:
            return None
        publication = aware_time(value)
        if publication is None:
            raise DomainError("回执的平台公开时间需要有效日期、时间和时区，请核对后重试截图", "capture_time_invalid", 409)
        return publication

    def _prepare_pending(self, db, row, content):
        publication = self._publication_at(content)
        if publication is None and row["state"] != "queued":
            return False
        current = self._now()
        started = aware_time(row["started_at"])
        # Older versions tried scheduled work before its public minute. Only a
        # persisted early start proves that their retry budget can be restored.
        premature = bool(publication and row["attempts"] and started and started < publication)
        attempts = 0 if premature else row["attempts"]
        if premature or row["state"] == "queued":
            due = max(current, publication or current)
        else:
            due = max(aware_time(row["next_attempt_at"]) or current, publication)
        due_text = due.isoformat(timespec="microseconds")
        if premature or row["next_attempt_at"] != due_text:
            db.execute("""UPDATE receipt_capture_jobs SET attempts=?,next_attempt_at=?,
                started_at=CASE WHEN ? THEN NULL ELSE started_at END,updated_at=? WHERE receipt_id=?""",
                       (attempts, due_text, premature, current.isoformat(timespec="microseconds"), row["receipt_id"]))
        return due > current

    def _identity(self, db, content, account_id):
        snapshot = content.get("snapshot", {})
        identity = publisher_identity(snapshot.get("publisher_identity"))
        if not identity:
            identity = publisher_identity(self.store.integration.identity(db, account_id))
        return identity

    def _job(self, db, receipt_id):
        row = db.execute("SELECT * FROM receipt_capture_jobs WHERE receipt_id=?", (receipt_id,)).fetchone()
        return dict(row) if row else None

    def state(self, db):
        return [dict(row) for row in db.execute("SELECT * FROM receipt_capture_jobs ORDER BY updated_at,receipt_id")]

    def record_submission(self, db, task, content, receipt_id):
        if (not self.store.channels.require(content.get("platform_id", "douyin")).capture
                or content.get("source") != "platform" or content.get("snapshot", {}).get("kind") != "video"):
            return None
        return self._schedule(db, receipt_id, task["account_id"], content, automatic=True)

    def _schedule(self, db, receipt_id, account_id, content, *, automatic=False):
        old = self._job(db, receipt_id)
        if old and (automatic or old["state"] == "running"):
            return old
        state, error, error_code, publication = "queued", None, None, None
        try:
            target = capture_target(content)
            publication = self._publication_at(content)
            if not target["url"]:
                state, error, error_code = "waiting_link", "等待补充作品链接或投稿ID后截图", "capture_link_missing"
        except DomainError as exc:
            state, error, error_code = "needs_attention", str(exc), exc.code
        current = self._now()
        stamp, due = current.isoformat(timespec="microseconds"), None
        if state == "queued":
            due = max(current, publication or current).isoformat(timespec="microseconds")
        db.execute("""INSERT INTO receipt_capture_jobs(receipt_id,account_id,state,attempts,next_attempt_at,error,updated_at,error_code)
            VALUES(?,?,?,0,?,?,?,?) ON CONFLICT(receipt_id) DO UPDATE SET
            account_id=excluded.account_id,state=excluded.state,attempts=0,next_attempt_at=excluded.next_attempt_at,
            error=excluded.error,error_code=excluded.error_code,owner_pid=NULL,owner_started_us=NULL,started_at=NULL,updated_at=excluded.updated_at,
            lease_id=NULL,frozen=NULL,heartbeat_at=NULL,completed_lease_id=NULL,completed_asset_id=NULL""", (receipt_id, account_id, state, due, error, stamp, error_code))
        return self._job(db, receipt_id)

    def schedule(self, receipt_id):
        with self.store.write() as db:
            row = self.store._row(db, "receipts", receipt_id)
            self.store.assert_receipt_plan_writable(db, row["task_id"])
            content = json.loads(row["content"])
            if not self.store.channels.require(content.get("platform_id", "douyin")).capture:
                raise DomainError("此渠道暂未接入作品截图", "channel_action_unavailable", 409)
            account_id = content.get("account_id")
            if not account_id:
                task = self.store._row(db, "tasks", row["task_id"], True)
                account_id = task["account_id"]
            self.store._account(db, account_id)
            return self._schedule(db, receipt_id, account_id, content)

    def receipt_changed(self, db, receipt_id, *, target_repaired=False):
        job = self._job(db, receipt_id)
        repairable_errors = {"capture_link_invalid", "capture_time_invalid"}
        if target_repaired:
            repairable_errors.add("capture_target_invalid")
        if not job or not (job["state"] in {"queued", "retry", "waiting_link"} or
                           job["state"] == "needs_attention" and job["error_code"] in repairable_errors):
            return job
        receipt = db.execute("SELECT * FROM receipts WHERE id=? AND trashed_at IS NULL", (receipt_id,)).fetchone()
        if not receipt:
            return job
        content = json.loads(receipt["content"])
        if job["state"] in {"queued", "retry"}:
            try:
                self._prepare_pending(db, job, content)
            except DomainError as exc:
                self._attention(db, receipt_id, str(exc), exc.code)
            return self._job(db, receipt_id)
        return self._schedule(db, receipt_id, job["account_id"], content)

    def _attention(self, db, receipt_id, message, code="capture_attention"):
        db.execute("""UPDATE receipt_capture_jobs SET state='needs_attention',error=?,error_code=?,next_attempt_at=NULL,
            owner_pid=NULL,owner_started_us=NULL,lease_id=NULL,heartbeat_at=NULL,updated_at=? WHERE receipt_id=?""",
                   (message, code, self._timestamp(), receipt_id))

    def _defer_recycled_source(self, db, receipt_id):
        recycled = db.execute(f"""SELECT 1 FROM receipts r {RECEIPT_SOURCE_JOINS}
            WHERE r.id=? AND (t.trashed_at IS NOT NULL OR d.trashed_at IS NOT NULL)""", (receipt_id,)).fetchone()
        if not recycled:
            return False
        db.execute("""UPDATE receipt_capture_jobs SET state='queued',attempts=MAX(0,attempts-1),next_attempt_at=NULL,
            owner_pid=NULL,owner_started_us=NULL,lease_id=NULL,frozen=NULL,heartbeat_at=NULL,started_at=NULL,updated_at=?,
            error=?,error_code='capture_source_recycled' WHERE receipt_id=?""",
                   (self._timestamp(), SOURCE_RECYCLED_MESSAGE, receipt_id))
        return True

    def claim(self):
        with self.store.connect() as db:
            if not db.execute("""SELECT 1 FROM receipt_capture_jobs WHERE state IN ('queued','retry')
                    AND (next_attempt_at IS NULL OR next_attempt_at<=?) LIMIT 1""", (self._timestamp(),)).fetchone():
                return None
        with self.store.write() as db:
            if self.store.checkpoints.has_active_operation(db, dispatch=True):
                return None
            rows = db.execute(f"""SELECT j.*,r.content,r.revision,r.task_id FROM receipt_capture_jobs j
                JOIN receipts r ON r.id=j.receipt_id JOIN accounts a ON a.id=j.account_id
                {RECEIPT_SOURCE_JOINS}
                WHERE j.state IN ('queued','retry') AND (j.next_attempt_at<=? OR j.next_attempt_at IS NULL)
                AND r.trashed_at IS NULL AND a.trashed_at IS NULL AND a.status='active'
                AND t.trashed_at IS NULL AND d.trashed_at IS NULL
                AND NOT EXISTS(SELECT 1 FROM publication_checkpoints c
                    WHERE c.account_id=j.account_id AND {AWAITING_OPERATOR_SQL})
                ORDER BY j.next_attempt_at,j.updated_at,j.receipt_id""", (self._timestamp(),)).fetchall()
            if not rows:
                return None
            config = json.loads(db.execute("SELECT content FROM execution_settings WHERE id=1").fetchone()[0])
            if config["enabled"] and self.store.has_due_execution(db):
                return None
            for row in rows:
                content = json.loads(row["content"])
                try:
                    self.store.assert_receipt_plan_writable(db, row["task_id"])
                    if self._prepare_pending(db, row, content):
                        continue
                    target = capture_target(content)
                except DomainError as exc:
                    self._attention(db, row["receipt_id"], str(exc), exc.code)
                    continue
                if not target["url"]:
                    db.execute("UPDATE receipt_capture_jobs SET state='waiting_link',next_attempt_at=NULL,error=?,error_code='capture_link_missing',updated_at=? WHERE receipt_id=?",
                               ("等待补充作品链接或投稿ID后截图", self._timestamp(), row["receipt_id"]))
                    continue
                identity = self._identity(db, content, row["account_id"])
                if not identity:
                    self._attention(db, row["receipt_id"], "回执缺少可核对的发布账号身份，请先绑定账号再重试截图", "capture_identity_missing")
                    continue
                stamp, lease = self._timestamp(), uuid.uuid4().hex
                frozen = {**target, "expected_identity": identity, "receipt_revision": row["revision"],
                          "receipt_url": content.get("url") or "", "channel": config.get("channel", "msedge")}
                db.execute("""UPDATE receipt_capture_jobs SET state='running',attempts=attempts+1,
                    next_attempt_at=NULL,error=NULL,error_code=NULL,owner_pid=?,owner_started_us=?,started_at=?,updated_at=?,lease_id=?,frozen=?,heartbeat_at=?
                    WHERE receipt_id=?""", (os.getpid(), process_started_us(os.getpid()), stamp, stamp, lease, encoded(frozen), stamp, row["receipt_id"]))
                return {**self._job(db, row["receipt_id"]), **frozen}
        return None

    def _owned(self, db, job):
        row = self._job(db, job.get("receipt_id"))
        if not row or row["state"] != "running" or row["lease_id"] != job.get("lease_id") or row["owner_pid"] != os.getpid():
            raise DomainError("截图任务归属已经改变，请保留当前回执状态", "capture_stale", 409)
        return row

    def heartbeat(self, job):
        with self.store.write() as db:
            self._owned(db, job)
            stamp = self._timestamp()
            db.execute("UPDATE receipt_capture_jobs SET heartbeat_at=?,updated_at=? WHERE receipt_id=?", (stamp, stamp, job["receipt_id"]))

    def complete(self, job, asset, observed_at):
        if not isinstance(asset, dict) or not isinstance(asset.get("mime"), str) or not asset["mime"].startswith("image/"):
            raise DomainError("回执截图只能使用图片素材", "capture_asset_invalid", 422)
        try:
            observed = datetime.fromisoformat(observed_at)
            if observed.tzinfo is None:
                raise ValueError
        except (TypeError, ValueError):
            raise DomainError("截图观察时间需要包含时区", "capture_time_invalid", 422) from None
        conflict = None
        with self.store.write() as db:
            previous = self._job(db, job.get("receipt_id"))
            if (previous and previous["state"] == "done" and job.get("lease_id")
                    and previous["completed_lease_id"] == job["lease_id"]
                    and previous["completed_asset_id"] == asset.get("id")):
                receipt = self.store._row(db, "receipts", job["receipt_id"], True)
                return {"id": receipt["id"], "revision": receipt["revision"],
                        "attachments_revision": receipt["attachments_revision"], "state": "done"}
            owned = self._owned(db, job)
            receipt = self.store._row(db, "receipts", job["receipt_id"], True)
            content = json.loads(receipt["content"])
            frozen = json.loads(owned["frozen"])
            try:
                target = capture_target(content)
                identity = self._identity(db, content, owned["account_id"])
                exact_url = (content.get("url") or "") == frozen["receipt_url"]
                filled_same_id = (not frozen["receipt_url"] and target["platform_post_id"]
                                  and target["platform_post_id"] == frozen["platform_post_id"]
                                  and urlsplit(target["url"]).hostname == "www.douyin.com")
                valid = (not receipt["trashed_at"] and content.get("account_id", owned["account_id"]) == owned["account_id"]
                         and identity == frozen["expected_identity"]
                         and target["kind"] == frozen["kind"] and target["platform_post_id"] == frozen["platform_post_id"]
                         and (exact_url or filled_same_id))
            except DomainError:
                valid = False
            if self.store.receipt_plan_cancelled(db, receipt["task_id"]):
                conflict = DomainError("计划已取消，回执历史只读", "state_conflict", 409)
            elif not valid:
                conflict = DomainError("截图期间作品链接、作品身份或回执状态已改变，请核对后重试", "capture_target_changed", 409)
            if conflict:
                self._attention(db, job["receipt_id"], str(conflict), conflict.code)
            elif self._defer_recycled_source(db, job["receipt_id"]):
                conflict = DomainError(SOURCE_RECYCLED_MESSAGE, "capture_source_recycled", 409)
            else:
                screenshot = {**asset, "capture_observed_at": observed.astimezone(timezone.utc).isoformat(timespec="seconds"),
                              "capture_url": frozen["url"], "capture_identity": frozen["expected_identity"]}
                self.store._register_assets(db, [screenshot])
                screenshots = list(content.get("screenshots", []))
                if not any(item.get("id") == screenshot["id"] for item in screenshots):
                    screenshots.append(screenshot)
                content["screenshots"] = screenshots
                db.execute("UPDATE receipts SET content=?,attachments_revision=attachments_revision+1 WHERE id=?", (encoded(content), receipt["id"]))
                db.execute("""UPDATE receipt_capture_jobs SET state='done',error=NULL,error_code=NULL,next_attempt_at=NULL,
                    owner_pid=NULL,owner_started_us=NULL,lease_id=NULL,heartbeat_at=NULL,completed_lease_id=?,completed_asset_id=?,updated_at=? WHERE receipt_id=?""",
                           (job["lease_id"], asset["id"], self._timestamp(), receipt["id"]))
                result = {"id": receipt["id"], "revision": receipt["revision"], "attachments_revision": receipt["attachments_revision"] + 1, "state": "done"}
        if conflict:
            raise conflict
        return result

    def _failed(self, db, row, message, terminal):
        publication, premature = None, False
        receipt = db.execute("SELECT content,task_id FROM receipts WHERE id=?", (row["receipt_id"],)).fetchone()
        if receipt and self.store.receipt_plan_cancelled(db, receipt["task_id"]):
            self._attention(db, row["receipt_id"], "计划已取消，回执历史只读", "state_conflict")
            return
        if self._defer_recycled_source(db, row["receipt_id"]):
            return
        if not terminal:
            if receipt:
                try:
                    publication = self._publication_at(json.loads(receipt["content"]))
                except DomainError as exc:
                    self._attention(db, row["receipt_id"], str(exc), exc.code)
                    return
                started = aware_time(row["started_at"])
                premature = bool(publication and started and started < publication)
        attempts = 0 if premature else row["attempts"]
        ended = terminal or attempts > len(RETRY_SECONDS)
        due = None
        if not ended:
            current = self._now()
            retry_at = current if premature else current + timedelta(seconds=RETRY_SECONDS[max(0, attempts - 1)])
            due = max(retry_at, publication or retry_at).isoformat(timespec="microseconds")
        db.execute("""UPDATE receipt_capture_jobs SET state=?,attempts=?,error=?,error_code='capture_failed',next_attempt_at=?,owner_pid=NULL,owner_started_us=NULL,
            started_at=CASE WHEN ? THEN NULL ELSE started_at END,
            lease_id=NULL,heartbeat_at=NULL,updated_at=? WHERE receipt_id=?""",
                   ("needs_attention" if ended else "retry", attempts, str(message)[:2000], due, premature, self._timestamp(), row["receipt_id"]))

    def fail(self, job, message, terminal=False):
        with self.store.write() as db:
            row = self._owned(db, job)
            self._failed(db, row, message, terminal)
            return self._job(db, row["receipt_id"])

    def recover(self):
        with self.store.connect() as db:
            if not db.execute("SELECT 1 FROM receipt_capture_jobs WHERE state='running' LIMIT 1").fetchone():
                return []
        with self.store.write() as db:
            return self.recover_interrupted(db)

    def recover_interrupted(self, db):
        """Release capture jobs only after their recorded owner has exited."""
        from workbench.store import process_alive
        alive = self.process_alive or process_alive
        recovered = []
        for row in db.execute("SELECT * FROM receipt_capture_jobs WHERE state='running'").fetchall():
            if owns_process(row["owner_pid"], row["owner_started_us"], row["heartbeat_at"] or row["started_at"], alive=alive):
                continue
            self._failed(db, row, "上次截图执行中断，将独立重试截图", False)
            recovered.append(row["receipt_id"])
        return recovered
