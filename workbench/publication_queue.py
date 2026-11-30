"""Manage queue entries independently from source works and submission history."""

import json
import re

from workbench.content_text import snapshot_title_label
from workbench.evidence_queue import aware_time, publisher_identity
from workbench.errors import DomainError
from workbench.batches import INCOMPLETE_ATOMIC_BATCH
from workbench.organization import normalize_category_path
from workbench.publication import current_music_settings
from workbench.publication_history import (
    ACCEPTED_ATTEMPT, ACCEPTED_ATTEMPT_AT, ACCEPTED_RECEIPT, ACCEPTED_TASK, RECEIPT_ACCEPTED_AT, UNRESOLVED_ATTEMPT, completion,
)


SECTIONS = ("processing", "completed")
PROCESSING_STATES = {"awaiting_start", "queued", "running", "paused", "expired", "verify_submission", "cancelled", "not_created"}
EDITABLE_STATES = {"ready", "paused"}
FINISHED_STATES = {"recorded", "cancelled"}
REMOVABLE_BEFORE_SUBMIT = EDITABLE_STATES | {"expired"}
COPY_FIELDS = ("title", "body", "tags", "music_category")
WORK_EDIT_FIELDS = {*COPY_FIELDS, "asset_order"}

ACTIVE_TASK = """((t.status NOT IN ('cancelled','recorded') AND t.trashed_at IS NULL) OR
    EXISTS(SELECT 1 FROM execution_attempts e WHERE e.task_id=t.id AND e.status='running'))"""

VERIFIED_UNSENT = """(t.status='cancelled' AND EXISTS(SELECT 1 FROM changes c
    WHERE c.entity='plan' AND c.entity_id=t.id AND json_extract(c.content,'$.action')='resolve-not-submitted'
    AND json_extract(c.content,'$.resolution.outcome')='not_submitted'))"""

CAN_REQUEUE_UNSENT = f"""({VERIFIED_UNSENT} AND t.queue_removed_at IS NULL AND t.trashed_at IS NULL
    AND EXISTS(SELECT 1 FROM drafts d WHERE d.id=t.draft_id AND d.trashed_at IS NULL)
    AND EXISTS(SELECT 1 FROM accounts a WHERE a.id=t.account_id AND a.trashed_at IS NULL AND a.status='active')
    AND NOT EXISTS(SELECT 1 FROM tasks other WHERE other.draft_id=t.draft_id AND other.account_id=t.account_id
        AND other.id<>t.id AND (other.rowid>t.rowid OR (other.trashed_at IS NULL AND other.status NOT IN ('cancelled','recorded'))))
    AND NOT EXISTS(SELECT 1 FROM execution_attempts e WHERE e.task_id=t.id AND (e.status='running' OR {ACCEPTED_ATTEMPT}))
    AND NOT EXISTS(SELECT 1 FROM receipts r WHERE r.task_id=t.id AND {ACCEPTED_RECEIPT}))"""

EXACT_UNRESOLVED_ATTEMPT = f"""SELECT e.id FROM execution_attempts e WHERE e.task_id=t.id
    AND e.account_id=t.account_id AND e.platform_id=t.platform_id AND e.submit_intent_at IS NOT NULL
    AND {UNRESOLVED_ATTEMPT} AND NOT EXISTS(SELECT 1 FROM execution_attempts different
        WHERE different.task_id=t.id AND different.submit_intent_at IS NOT NULL AND different.id<>e.id)"""

LEGACY_REVIEW_REQUIRED = f"""(t.status='recorded' AND t.trashed_at IS NULL AND t.platform_id='douyin'
    AND NOT COALESCE({ACCEPTED_TASK},0) AND EXISTS({EXACT_UNRESOLVED_ATTEMPT})
    AND EXISTS(SELECT 1 FROM accounts original JOIN account_links link ON link.account_id=original.id
        WHERE original.id=t.account_id AND original.trashed_at IS NULL AND original.platform_id=t.platform_id
        AND xuzuo_same_publisher(t.snapshot,link.content)))"""

LEGACY_REVIEW_ENTRIES = f"""SELECT t.id,t.draft_id,t.account_id FROM tasks t
    LEFT JOIN receipts r ON r.task_id=t.id WHERE {LEGACY_REVIEW_REQUIRED}"""


def arrangement_restrictions(db, work_ids):
    if (not 1 <= len(work_ids) <= 500 or len(set(work_ids)) != len(work_ids)
            or any(re.fullmatch(r"[a-f0-9]{32}", item) is None for item in work_ids)):
        raise DomainError("每次请选择 1 至 500 条不同作品", field="work_id")
    placeholders = ",".join("?" for _ in work_ids)
    restrictions = {}

    def add(row, status, view):
        pair = (row["draft_id"], row["account_id"])
        restrictions.setdefault(pair, {"work_id": pair[0], "account_id": pair[1], "task_id": row["id"],
                                       "status": status, "can_view_queue": view})

    for row in db.execute(LEGACY_REVIEW_ENTRIES + f" AND t.draft_id IN ({placeholders}) ORDER BY t.created_at,t.rowid", work_ids):
        add(row, "verification", True)
    for row in db.execute(f"""SELECT t.id,t.draft_id,t.account_id,t.status,t.queue_removed_at,t.trashed_at FROM tasks t
            WHERE t.draft_id IN ({placeholders}) AND {ACTIVE_TASK}
            ORDER BY CASE WHEN t.status IN ('unknown','reconciling') THEN 0 ELSE 1 END,t.created_at,t.rowid""", work_ids):
        finishing = row["status"] in FINISHED_STATES
        status = "verification" if row["status"] in {"unknown", "reconciling"} else "finishing" if finishing else "active"
        add(row, status, not finishing and not row["queue_removed_at"] and not row["trashed_at"])
    return {"items": list(restrictions.values())}

QUEUE = f"""WITH queue AS (
    SELECT t.id AS entry_id, t.id AS task_id, NULL AS selection_row, t.draft_id AS work_id,
           t.account_id, t.batch_id, t.created_at, t.rowid AS sort_order, t.status AS stored_status,
           CASE WHEN {ACCEPTED_TASK} THEN 'completed' ELSE 'processing' END AS section
    FROM tasks t
    LEFT JOIN receipts r ON t.status='recorded' AND r.task_id=t.id
    WHERE t.trashed_at IS NULL AND (:account IS NULL OR t.account_id=:account)
      AND (t.queue_removed_at IS NULL OR (:work IS NOT NULL AND {LEGACY_REVIEW_REQUIRED}))
      AND (:work IS NULL OR (t.draft_id=:work AND (t.status NOT IN ('cancelled','recorded') OR {LEGACY_REVIEW_REQUIRED} OR {VERIFIED_UNSENT})))
      AND (:batch IS NULL OR t.batch_id=:batch OR EXISTS(SELECT 1 FROM publication_batch_selections member
          WHERE member.batch_id=:batch AND member.task_id=t.id))

    UNION ALL

    SELECT 'failed:' || s.batch_id || ':' || s.selection_key, NULL, s.rowid, s.work_id, s.account_id, s.batch_id, b.created_at,
           s.rowid, 'not_created', 'processing'
    FROM publication_batch_selections s
    JOIN publication_batches b ON b.id=s.batch_id
    WHERE :work IS NULL AND s.task_id IS NULL AND s.queue_removed_at IS NULL AND json_extract(s.result,'$.ok')=0
      AND (:account IS NULL OR s.account_id=:account)
      AND (:batch IS NULL OR s.batch_id=:batch)
      AND (:batch IS NOT NULL OR (NOT EXISTS (SELECT 1 FROM publication_batch_selections newer
          WHERE newer.work_id=s.work_id AND newer.account_id=s.account_id AND newer.rowid>s.rowid)
        AND NOT EXISTS (SELECT 1 FROM tasks existing
          WHERE existing.draft_id=s.work_id AND existing.account_id=s.account_id
            AND ((existing.trashed_at IS NULL AND existing.status NOT IN ('recorded','cancelled'))
                 OR existing.created_at>b.created_at))))
)"""


def initialize(db):
    for table in ("tasks", "publication_batch_selections"):
        if "queue_removed_at" not in {row["name"] for row in db.execute(f"PRAGMA table_info({table})")}:
            db.execute(f"ALTER TABLE {table} ADD COLUMN queue_removed_at TEXT")
    db.execute("CREATE INDEX IF NOT EXISTS batch_selections_by_target ON publication_batch_selections(work_id, account_id)")
    db.execute("CREATE INDEX IF NOT EXISTS batch_selections_by_task ON publication_batch_selections(batch_id, task_id)")
    db.execute("CREATE INDEX IF NOT EXISTS task_history_by_target ON tasks(draft_id, account_id, created_at)")
    db.execute("CREATE INDEX IF NOT EXISTS receipt_history_by_work ON receipts(work_id)")


def parse_query(query):
    def value(name, default):
        values = query.get(name, [default])
        if len(values) != 1:
            raise DomainError("筛选条件重复", field=name)
        return values[0]

    section = value("section", "processing")
    if section not in SECTIONS:
        raise DomainError("请选择有效的发布队列分区", field="section")
    account = value("account_id", None)
    if account is not None and not re.fullmatch(r"[a-f0-9]{32}", account):
        raise DomainError("请选择有效的发布账号", field="account_id")
    batch = value("batch_id", None)
    if batch is not None and not re.fullmatch(r"[a-f0-9]{32}", batch):
        raise DomainError("请选择有效的发布批次", field="batch_id")
    work = value("work_id", None)
    if work is not None and not re.fullmatch(r"[a-f0-9]{32}", work):
        raise DomainError("请选择有效的关联作品", field="work_id")
    state = value("state", None)
    if state is not None and state not in PROCESSING_STATES:
        raise DomainError("请选择有效的处理状态", field="state")
    include_accounts = value("include_accounts", "0")
    if include_accounts not in {"0", "1"}:
        raise DomainError("账号筛选选项参数有误", field="include_accounts")
    folder_path = value("folder_path", None)
    if folder_path is not None:
        try:
            folder_path = normalize_category_path(json.loads(folder_path))
        except (ValueError, RecursionError):
            raise DomainError("目录筛选路径有误", field="folder_path") from None

    def flag(name, default):
        raw = value(name, default)
        if raw not in {"0", "1"}:
            raise DomainError("目录筛选选项参数有误", field=name)
        return raw == "1"

    def number(name, default, minimum, maximum):
        raw = value(name, default)
        if not re.fullmatch(r"[0-9]{1,9}", raw) or not minimum <= int(raw) <= maximum:
            raise DomainError("分页范围无效", field=name)
        return int(raw)

    folder_selection = flag("folder_selection", "0")
    selected_ids = query.get("selected_id")
    if selected_ids is not None and (not 1 <= len(selected_ids) <= 40 or
                                      any(not entry or len(entry) > 512 for entry in selected_ids)):
        raise DomainError("每次最多核对 40 条有效的队列记录", field="selected_id")
    max_page = 500 if folder_selection else 200
    group_batches = flag("group_batches", "0")
    expanded_group = value("expanded_group", None)
    if group_batches and (section != "completed" or batch is not None or work is not None or folder_selection):
        raise DomainError("只能在全部已完成任务中按批次查看", field="group_batches")
    if expanded_group is not None and (not group_batches or (expanded_group not in {"legacy", "none"}
                                        and not re.fullmatch(r"[a-f0-9]{32}", expanded_group))):
        raise DomainError("请选择有效的历史批次", field="expanded_group")
    return section, {"account_id": account, "batch_id": batch, "work_id": work,
                     "state": state, "selected_ids": selected_ids, "include_accounts": include_accounts == "1",
                     "folder_path": folder_path, "folder_descendants": flag("folder_descendants", "1"),
                     "include_folders": flag("include_folders", "0"),
                     "offset": number("offset", "0", 0, 999_999_999),
                     "limit": number("limit", "500" if folder_selection else "50", 1, max_page),
                     "group_batches": group_batches, "expanded_group": expanded_group,
                     "member_offset": number("member_offset", "0", 0, 999_999_999),
                     "member_limit": number("member_limit", "50", 1, 200)}


def _view_state(task):
    status = task["status"]
    if status == "ready":
        return "queued" if task["execution_authorized"] else "awaiting_start"
    if status in {"submitting", "cancelling"}:
        return "running"
    if status in {"unknown", "reconciling"}:
        return "verify_submission"
    if status == "recorded":
        return "completed" if task["section"] == "completed" else "verify_submission"
    return status


def _can_edit(task):
    return task["status"] in EDITABLE_STATES and task["work_available"] and _pre_submit(task)


def _pre_submit(task):
    return not any(task[key] for key in ("cancel_requested", "receipt_id", "execution_active",
                                         "submit_attempted", "editor_busy"))


def _can_remove(task):
    if task["execution_active"] or task["legacy_review_required"]:
        return False
    return task["status"] in FINISHED_STATES or (
        task["status"] in REMOVABLE_BEFORE_SUBMIT and _pre_submit(task))


EDIT_FENCES = """
    EXISTS(SELECT 1 FROM execution_attempts e WHERE e.task_id=t.id AND e.status='running') AS execution_active,
    EXISTS(SELECT 1 FROM execution_attempts e WHERE e.task_id=t.id AND
        (e.submit_intent_at IS NOT NULL OR e.status='uncertain')) AS submit_attempted,
    EXISTS(SELECT 1 FROM publication_checkpoints c WHERE c.work_id=t.draft_id AND c.account_id=t.account_id
        AND (c.lease_id IS NOT NULL OR c.upload_pending=1 OR
             (c.page_closed=0 AND (c.retired=1 OR c.state IN ('invalid','consumed','fenced'))))) AS editor_busy
"""

RECEIVED_ATTEMPT = f"""LEFT JOIN execution_attempts received_attempt ON received_attempt.id=({EXACT_UNRESOLVED_ATTEMPT})"""

RECEIVED_FIELDS = """received_attempt.id AS received_attempt_id,
    received_attempt.submit_intent_at AS received_attempt_at,
    received_attempt.platform_publish_at AS received_appointment,
    EXISTS(SELECT 1 FROM publication_checkpoints c WHERE c.task_id=t.id
        AND (c.lease_id IS NOT NULL OR c.upload_pending=1)) AS reconciliation_busy"""


def _same_publisher_identity(snapshot, account_identity):
    previous = publisher_identity(snapshot.get("publisher_identity"))
    current = publisher_identity(json.loads(account_identity) if account_identity else {})
    if previous.get("sec_uid"):
        return previous["sec_uid"] == current.get("sec_uid")
    return bool(previous.get("handle") and previous["handle"].casefold() == current.get("handle", "").casefold())


def same_publisher_identity_from_storage(snapshot, account_identity):
    return _same_publisher_identity(json.loads(snapshot), account_identity)


def _can_confirm_received(task):
    needs_review = task["legacy_review_required"] or (task["status"] in {"unknown", "reconciling"} and not task["receipt_id"])
    if (task["platform_id"] != "douyin" or not needs_review
            or not task["received_attempt_id"] or not task["work_available"]
            or task["execution_active"] or task["reconciliation_busy"]
            or task["account_platform_id"] != "douyin" or task["account_trashed_at"]):
        return False
    return _same_publisher_identity(task["snapshot"], task["account_identity"])


def _can_open_rejected(task):
    return (task["status"] == "recorded" and task["platform_id"] == task["account_platform_id"] == "douyin"
            and task["account_status"] == "active" and not task["account_trashed_at"]
            and _same_publisher_identity(task["snapshot"], task["current_account_identity"]))


def require_rejection_target(db, task_id, account_id):
    """Require a visible completed task whose frozen publisher owns this account."""
    row = db.execute(f"""SELECT t.status,t.platform_id,t.snapshot,a.status AS account_status,
        a.platform_id AS account_platform_id,a.trashed_at AS account_trashed_at,l.content AS current_account_identity
        FROM tasks t LEFT JOIN accounts a ON a.id=t.account_id LEFT JOIN account_links l ON l.account_id=t.account_id
        LEFT JOIN receipts r ON r.task_id=t.id
        WHERE t.id=? AND t.account_id=? AND t.trashed_at IS NULL AND t.queue_removed_at IS NULL AND {ACCEPTED_TASK}""",
                     (task_id, account_id)).fetchone()
    if row and _can_open_rejected({**dict(row), "snapshot": json.loads(row["snapshot"])}):
        return
    raise DomainError("无法确认该稿件与当前账号的绑定，请刷新发布队列后核对。", "queue_account_unavailable", 409)


def _state_scope(store, db, state, params, read_time):
    if state is None:
        return "1=1"
    direct = {"running": "q.stored_status IN ('running','submitting','cancelling')",
              "verify_submission": "q.stored_status IN ('unknown','reconciling','recorded')",
              "cancelled": "q.stored_status='cancelled'",
              "not_created": "q.stored_status='not_created'"}
    if state in direct:
        return f"(q.section='completed' OR {direct[state]})"
    candidates = db.execute(QUEUE + """SELECT t.id,t.status,t.control_revision,t.execution_authorized,
            t.execution_method,t.local_due_at,t.last_error_code,t.snapshot
        FROM queue q JOIN tasks t ON t.id=q.task_id
        WHERE q.section='processing' AND t.status IN ('ready','paused','expired')""", params)
    matched = []
    for row in candidates:
        task = dict(row)
        task["snapshot"] = json.loads(task["snapshot"])
        task["execution_method"] = task["execution_method"] or task["snapshot"].get("publication", {}).get("mode", "immediate")
        store._project_task_schedule(db, task, read_time)
        if _view_state(task) == state:
            matched.append(task["id"])
    params["state_ids"] = json.dumps(matched)
    return "(q.section='completed' OR q.task_id IN (SELECT value FROM json_each(:state_ids)))"


def _account_options(db, params):
    rows = db.execute(QUEUE + """SELECT q.account_id AS id,
        COALESCE(NULLIF(MAX(a.name),''),NULLIF(MAX(t.account_name),''),NULLIF(MAX(s.account_label),''),'账号不可用') AS label
        FROM queue q LEFT JOIN accounts a ON a.id=q.account_id
        LEFT JOIN tasks t ON t.id=q.task_id LEFT JOIN publication_batch_selections s ON s.rowid=q.selection_row
        WHERE q.account_id IS NOT NULL AND q.account_id<>''
        GROUP BY q.account_id ORDER BY label COLLATE NOCASE,q.account_id""", {**params, "account": None})
    return [dict(row) for row in rows]


def onboarding_sections(db):
    flags = db.execute(QUEUE + """SELECT
        EXISTS(SELECT 1 FROM queue WHERE section='processing' AND stored_status<>'cancelled') AS outstanding_queue,
        EXISTS(SELECT 1 FROM queue WHERE section='completed') AS completed_queue""",
                       {"account": None, "batch": None, "work": None}).fetchone()
    return {key: bool(flags[key]) for key in flags.keys()}


def _folder_scope(store, db, params, selected, include_descendants, include_folders):
    if selected is None and not include_folders:
        return "1", []
    # Keep stable directory options when changing filters. Apply the exact
    # account and state predicates again when the resolved IDs are queried.
    rows = db.execute(QUEUE + """SELECT q.task_id,q.selection_row,q.section,
            p.work_id AS placed_work,p.folder_id,
            json_extract(t.snapshot,'$.library_origin.folder_id') AS origin_id,
            CASE WHEN json_type(t.snapshot,'$.library_origin.category_path')='array'
                THEN json_extract(t.snapshot,'$.library_origin.category_path') END AS origin_path
        FROM queue q LEFT JOIN library_placement p ON p.work_id=q.work_id
        LEFT JOIN tasks t ON t.id=q.task_id""",
                      {**params, "account": None} if include_folders else params)
    folders = store.library.folder_locations(db, include_trash=True)
    paths, tasks, failures = set(), [], []
    for row in rows:
        folder_id = row["folder_id"] if row["placed_work"] else row["origin_id"]
        located = folders.get(folder_id)
        if located:
            path = located["category_path"]
        elif row["placed_work"]:
            path = []
        else:
            path = json.loads(row["origin_path"]) if row["origin_path"] else []
            if not isinstance(path, list) or not all(isinstance(part, str) for part in path):
                path = []
        if include_folders and row["section"] == params["section"] and path:
            paths.add(tuple(path))
        if selected is not None and (path == selected or selected and include_descendants and path[:len(selected)] == selected):
            if row["task_id"] is not None:
                tasks.append(row["task_id"])
            else:
                failures.append(row["selection_row"])
    if selected is None:
        return "1", sorted(paths)
    params.update(folder_tasks=json.dumps(tasks), folder_failures=json.dumps(failures))
    return """(q.task_id IN (SELECT value FROM json_each(:folder_tasks))
        OR q.selection_row IN (SELECT value FROM json_each(:folder_failures)))""", sorted(paths)


def read(store, db, section, *, account_id, batch_id, work_id, state, include_accounts, offset, limit,
         folder_path=None, folder_descendants=True, include_folders=False, group_batches=False, expanded_group=None,
         member_offset=0, member_limit=50, selected_ids=None):
    params = {"account": account_id, "batch": batch_id, "work": work_id, "section": section, "offset": offset, "limit": limit}
    read_time = store.clock()
    state_scope = _state_scope(store, db, state, params, read_time)
    folder_scope, folder_paths = _folder_scope(store, db, params, folder_path, folder_descendants, include_folders)
    scope = f"{state_scope} AND {folder_scope}"
    if selected_ids is not None:
        scope += " AND q.entry_id IN (SELECT value FROM json_each(:selected_ids))"
        params["selected_ids"] = json.dumps(selected_ids)
    counts = dict.fromkeys(SECTIONS, 0)
    counters = "COUNT(*) AS total"
    if group_batches:
        counters += ",COUNT(DISTINCT COALESCE(q.batch_id,'legacy')) AS groups"
    sections = {row["section"]: row for row in db.execute(
        QUEUE + f" SELECT section,{counters} FROM queue q WHERE {scope} GROUP BY section", params)}
    counts.update({key: row["total"] for key, row in sections.items()})
    grouping = {}
    if group_batches:
        # Group before page limits; each task belongs only to its original batch,
        # even when a later batch confirmation referenced that same task.
        groups = [dict(row) for row in db.execute(QUEUE + f"""
            SELECT COALESCE(q.batch_id,'legacy') AS id,
                   CASE WHEN q.batch_id IS NOT NULL THEN COALESCE(b.created_at,MIN(q.created_at)) END AS created_at,
                   COUNT(*) AS total
            FROM queue q LEFT JOIN publication_batches b ON b.id=q.batch_id
            WHERE q.section='completed' AND {scope}
            GROUP BY q.batch_id
            ORDER BY q.batch_id IS NULL,julianday(COALESCE(b.created_at,MIN(q.created_at))) DESC,b.rowid DESC,q.batch_id DESC
            LIMIT :limit OFFSET :offset
        """, params)]
        requested = expanded_group
        if requested is None and offset == 0 and groups and groups[0]["id"] != "legacy":
            requested = groups[0]["id"]
        opened = next((group for group in groups if group["id"] == requested), None)
        if opened is None:
            scope += " AND 0"
            member_offset = 0
        else:
            scope += " AND q.batch_id IS :member_batch"
            params["member_batch"] = None if opened["id"] == "legacy" else opened["id"]
            last_page = ((opened["total"] - 1) // member_limit) * member_limit
            member_offset = min(member_offset, last_page) if member_offset >= opened["total"] else member_offset
        params.update(offset=member_offset, limit=member_limit)
        grouping = {"groups": groups, "group_total": sections["completed"]["groups"] if "completed" in sections else 0,
                    "expanded_group": opened["id"] if opened else None,
                    "member_offset": member_offset, "member_limit": member_limit}
    rows = db.execute(QUEUE + f"""
        SELECT q.*, t.snapshot, t.status, t.phase, t.control_revision, t.last_error,
               t.last_error_code, t.local_due_at, t.planned_at, t.execution_method,
               t.execution_authorized, t.cancel_requested, t.trashed_at, t.account_name,
               COALESCE(t.platform_id,a.platform_id) AS platform_id,
               r.id AS receipt_id, {LEGACY_REVIEW_REQUIRED} AS legacy_review_required,
               CASE WHEN {ACCEPTED_RECEIPT} THEN r.content END AS receipt_content,
               CASE WHEN {ACCEPTED_RECEIPT} THEN {RECEIPT_ACCEPTED_AT} END AS receipt_accepted_at,
               al.content AS current_account_identity, COALESCE(al.content, ha.identity) AS account_identity,
               o.account_id AS collection_account_id, o.id AS collection_id,
               o.payload AS collection_payload, o.remote AS collection_remote,
               s.work_label, s.account_label, s.selection_key, s.result AS selection_result,
               a.name AS account_label_now, a.status AS account_status, a.trashed_at AS account_trashed_at,
               a.platform_id AS account_platform_id,
               EXISTS(SELECT 1 FROM drafts d WHERE d.id=q.work_id AND d.trashed_at IS NULL) AS work_available,
               {INCOMPLETE_ATOMIC_BATCH} AS batch_incomplete,
               {VERIFIED_UNSENT} AS verified_unsent, {CAN_REQUEUE_UNSENT} AS can_requeue_unsent, {EDIT_FENCES},
               {RECEIVED_FIELDS},
               {ACCEPTED_ATTEMPT_AT} AS last_submission_at, {UNRESOLVED_ATTEMPT} AS last_submission_manually_confirmed,
               e.platform_publish_at AS last_platform_publish_at
        FROM queue q
        LEFT JOIN tasks t ON q.task_id=t.id
        LEFT JOIN receipts r ON r.task_id=q.task_id
        LEFT JOIN publication_batch_selections s ON q.selection_row=s.rowid
        LEFT JOIN accounts a ON a.id=q.account_id
        {RECEIVED_ATTEMPT} AND q.section='processing' AND t.status IN ('unknown','reconciling','recorded')
        LEFT JOIN execution_attempts e ON e.id=(
            SELECT e.id FROM execution_attempts e WHERE q.section='completed' AND {ACCEPTED_ATTEMPT}
            ORDER BY e.started_at DESC,e.rowid DESC LIMIT 1)
        LEFT JOIN collection_outbox o ON o.receipt_id=r.id AND q.section='completed'
        LEFT JOIN account_links al ON al.account_id=q.account_id
            AND (q.section='completed' OR t.status IN ('unknown','reconciling','recorded'))
        LEFT JOIN historical_account_identities ha ON ha.account_id=q.account_id AND q.section='completed'
        WHERE q.section=:section AND {scope}
        ORDER BY CASE WHEN :section='processing' THEN q.created_at END ASC,
                 CASE WHEN :section='completed' THEN COALESCE(julianday(receipt_accepted_at),julianday(last_submission_at),julianday(q.created_at)) END DESC,
                 q.sort_order, q.task_id, q.selection_row
        LIMIT :limit OFFSET :offset
    """, params).fetchall()
    runnable = store.channels.runnable(store.browser_runtime_available())
    items = []
    for row in rows:
        account_name = row["account_label_now"] or row["account_name"] or row["account_label"] or "账号不可用"
        common = {"batch_id": row["batch_id"], "work_id": row["work_id"], "account_id": row["account_id"],
                  "account_name": account_name, "created_at": row["created_at"], "receipt_id": row["receipt_id"]}
        if row["task_id"] is None:
            selection = json.loads(row["selection_result"])
            items.append({**common, "id": f"failed:{row['batch_id']}:{row['selection_key']}",
                          "kind": "failed_target", "work_label": row["work_label"], "state": "not_created",
                          "platform_id": row["platform_id"] or selection.get("platform_id") or "douyin",
                          "phase": None, "error": selection.get("error") or "未建立发布任务",
                          "error_code": selection.get("code"), "completed_at": None,
                          "publication": selection.get("publication") or {},
                          "local_due_at": selection.get("local_due_at"), "execution_method": selection.get("execution_method"),
                          "execution_authorized": False, "control_revision": None,
                          "allowed_actions": ["view-work", "remove"] if row["work_available"] else ["remove"]})
            continue

        task = dict(row)
        task["id"] = task["task_id"]
        snapshot = json.loads(task["snapshot"])
        task["snapshot"] = snapshot
        task["execution_method"] = task["execution_method"] or snapshot.get("publication", {}).get("mode", "immediate")
        store._project_task_schedule(db, task, read_time)
        state = _view_state(task)
        accounts = [{"id": row["account_id"], "status": row["account_status"], "trashed_at": row["account_trashed_at"]}]
        actions = [action for action in store._task_actions(task, accounts, task["submit_attempted"], runnable)
                   if action != "trash"]
        if task["status"] == "recorded" and state == "verify_submission":
            actions = ["view", "receipt"] if task["receipt_id"] else ["view"]
            task["last_error"] = "旧记录缺少平台接收证据，请到对应账号的创作者后台核对。"
            task["last_error_code"] = "legacy_acceptance_unverified"
            task["execution_authorized"] = 0
        if task["batch_incomplete"]:
            actions = [action for action in actions if action not in {"start", "resume", "publish-now"}]
        if _can_edit(task):
            actions.append("edit")
        if _can_confirm_received(task):
            actions.append("confirm-received")
            if task["legacy_review_required"]:
                actions.append("resolve-not-submitted")
        if state == "completed" and _can_open_rejected(task):
            actions.append("open-rejected")
        if _can_remove(task):
            actions.append("remove")
        if task["verified_unsent"]:
            task.update(phase=None, last_error_code="verified_not_submitted",
                        last_error="已核实平台未收到这次投稿。")
            if task["can_requeue_unsent"] and not task["batch_incomplete"]:
                actions.append("requeue-unsent")
        completed = completion(row, snapshot)
        items.append({**common, "id": row["task_id"], "kind": "task", "work_label": snapshot_title_label(snapshot),
                      "platform_id": task["platform_id"], "state": state, "phase": task["phase"],
                      "error": task["last_error"] or ("本批正在登记，全部登记后才会开始" if task["batch_incomplete"]
                                                      and task["status"] == "ready" else None),
                      "error_code": task["last_error_code"],
                      "completed_at": completed["accepted_at"], **completed,
                      "publication": snapshot.get("publication") or {}, "local_due_at": task["local_due_at"],
                      "execution_method": task["execution_method"], "execution_authorized": bool(task["execution_authorized"]),
                      "control_revision": task["control_revision"],
                      "allowed_actions": actions})
    dispatch = db.execute("""SELECT json_extract(content,'$.enabled') AS enabled,
        json_extract(content,'$.next_start_at') AS next_start_at FROM execution_settings WHERE id=1""").fetchone()
    claiming_enabled = bool(dispatch["enabled"])
    claim_after = aware_time(dispatch["next_start_at"]) if claiming_enabled and section == "processing" else None
    result = {"section": section, "counts": counts, "offset": offset, "limit": limit, "items": items,
              "claiming_enabled": claiming_enabled,
              "next_claim_at": dispatch["next_start_at"] if claim_after and claim_after > read_time else None, **grouping}
    if section == "processing" and claiming_enabled and store.checkpoints.waiting_for_cleanup(db):
        result["waiting_for_editor_cleanup"] = store.has_due_execution(db)
    if include_accounts:
        result["account_options"] = _account_options(db, params)
    if include_folders:
        result["folder_paths"] = folder_paths
    return result


def _mutable_task(store, db, task_id, data):
    task = db.execute(f"""SELECT t.*, d.id AS work_available, d.content AS work_content,
        d.revision AS work_revision, r.id AS receipt_id, {LEGACY_REVIEW_REQUIRED} AS legacy_review_required, {EDIT_FENCES}
        FROM tasks t LEFT JOIN drafts d ON d.id=t.draft_id AND d.trashed_at IS NULL
        LEFT JOIN receipts r ON r.task_id=t.id
        WHERE t.id=? AND t.trashed_at IS NULL AND t.queue_removed_at IS NULL""", (task_id,)).fetchone()
    if task is None:
        raise DomainError("发布队列中没有这条计划", "not_found", 404)
    task = dict(task)
    task["snapshot"] = json.loads(task["snapshot"])
    task["execution_method"] = task["execution_method"] or task["snapshot"].get("publication", {}).get("mode", "immediate")
    store._project_task_schedule(db, task, store.clock())
    store._revision(task, data, "control_revision")
    return task


def _editor_context(task, control_revision, work_revision, content):
    return {"id": task["id"], "state": "paused", "control_revision": control_revision,
            "work_id": task["draft_id"], "work_revision": work_revision,
            "work": current_music_settings(content),
            "target": {"account_id": task["account_id"], "platform_id": task["platform_id"],
                       "publication": task["snapshot"].get("publication") or {},
                       "execution_method": task["execution_method"], "local_due_at": task["local_due_at"]}}


def _reconciliation_task(store, db, task_id, data):
    row = db.execute(f"""SELECT t.*, d.id AS work_available, r.id AS receipt_id,
        a.platform_id AS account_platform_id, a.trashed_at AS account_trashed_at, al.content AS account_identity,
        EXISTS(SELECT 1 FROM execution_attempts e WHERE e.task_id=t.id AND e.status='running') AS execution_active,
        {RECEIVED_FIELDS}, {LEGACY_REVIEW_REQUIRED} AS legacy_review_required
        FROM tasks t LEFT JOIN drafts d ON d.id=t.draft_id AND d.trashed_at IS NULL
        LEFT JOIN receipts r ON r.task_id=t.id
        LEFT JOIN accounts a ON a.id=t.account_id
        LEFT JOIN account_links al ON al.account_id=t.account_id
        {RECEIVED_ATTEMPT}
        WHERE t.id=? AND t.trashed_at IS NULL AND (t.queue_removed_at IS NULL OR {LEGACY_REVIEW_REQUIRED})""", (task_id,)).fetchone()
    if row is None:
        raise DomainError("发布队列中没有这条计划", "not_found", 404)
    store._revision(row, data, "control_revision")
    return {**dict(row), "snapshot": json.loads(row["snapshot"])}


def reconcilable_legacy_task(store, db, task_id, data):
    task = _reconciliation_task(store, db, task_id, data)
    if not task["legacy_review_required"]:
        return None
    if not _can_confirm_received(task):
        raise DomainError("请核对原投稿账号，并等原编辑页结束后再登记", "queue_reconciliation_unavailable", 409)
    return task


def confirm_received(store, db, task_id, data):
    """Keep the current task's lookup and operator confirmation in one transaction."""
    if set(data) != {"expected_revision", "account_id", "confirmed", "idempotency_key"} or data["confirmed"] is not True:
        raise DomainError("请确认已在对应抖音账号的创作者后台找到本次投稿", field="confirmed")
    task = _reconciliation_task(store, db, task_id, data)
    if data["account_id"] != task["account_id"]:
        raise DomainError("核对账号与本次投稿账号不一致", "identity_mismatch", 409, field="account_id")
    if not _can_confirm_received(task):
        raise DomainError("请核对原投稿账号，并等待本次提交操作结束后登记", "queue_reconciliation_unavailable", 409)
    return store._record_confirmed_receipt(db, task)


def _editor_work(task, work):
    snapshot = task["snapshot"]
    fields = ("kind", "assets", *COPY_FIELDS)
    content = {**work, **{field: snapshot[field] for field in fields if field in snapshot}}
    if "description_body" not in snapshot and "platform_title" in snapshot:
        content["title"] = snapshot["platform_title"]
    return content


def begin_edit(store, db, task_id, data):
    task = _mutable_task(store, db, task_id, data)
    if not _can_edit(task):
        raise DomainError("仅能编辑尚未开始提交、素材仍在作品库的计划", "queue_edit_unavailable", 409)
    revision = task["control_revision"] + 1
    db.execute("""UPDATE tasks SET status='paused',execution_authorized=0,pause_requested=0,
        control_revision=? WHERE id=?""", (revision, task_id))
    content = _editor_work(task, json.loads(task["work_content"]))
    return _editor_context(task, revision, task["work_revision"], content)


def save_edit(store, db, task_id, data):
    task = _mutable_task(store, db, task_id, data)
    if not _can_edit(task) or task["status"] != "paused" or task["execution_authorized"]:
        raise DomainError("请先暂停这条投稿，再打开编辑窗口", "queue_edit_unavailable", 409)
    store._revision(task, {"expected_revision": data.get("expected_work_revision")}, "work_revision")
    changes = data.get("changes")
    if not isinstance(changes, dict) or set(changes) - WORK_EDIT_FIELDS:
        raise DomainError("此处可编辑标题、正文、标签、音乐分类和素材顺序", field="changes")
    old = json.loads(task["work_content"])
    selected = _editor_work(task, old)
    edits = {**{field: selected[field] for field in COPY_FIELDS if field in selected}, **changes}
    approved_assets = [asset["id"] for asset in selected.get("assets", [])]
    work_assets = [asset["id"] for asset in old.get("assets", [])]
    shared_assets = set(approved_assets) == set(work_assets)
    if "asset_order" in changes and not shared_assets:
        raise DomainError("本条投稿保留了不同的原素材，无法与作品库共同调整顺序", "work_media_readonly", 409,
                          field="asset_order")
    if shared_assets and approved_assets != work_assets:
        edits.setdefault("asset_order", approved_assets)
    store._check_fixed_work_media(old, edits)
    content = store._content(db, old, edits)
    snapshot = current_music_settings(task["snapshot"])
    snapshot.update({field: content[field] for field in COPY_FIELDS})
    if shared_assets:
        snapshot["assets"] = content["assets"]
    store.channels.require(task["platform_id"]).freeze_content(snapshot)
    draft_revision = store._persist_draft_content(db, task["draft_id"], old, content, task["work_revision"])
    revision = task["control_revision"] + 1
    db.execute("""UPDATE tasks SET revision=?,snapshot=?,phase=NULL,last_error=NULL,last_error_code=NULL,
        control_revision=? WHERE id=?""",
               (draft_revision, json.dumps(snapshot, ensure_ascii=False, sort_keys=True), revision, task_id))
    task["snapshot"] = snapshot
    return _editor_context(task, revision, draft_revision, _editor_work(task, content))


def _failed_target_key(item):
    parts = item["id"].split(":", 2)
    if len(parts) != 3 or not parts[1] or not parts[2] or item.get("expected_revision") is not None:
        raise DomainError("请选择有效的未建单记录", field="items")
    return parts[1:]


def cancel(store, db, item):
    """Cancel a visible task without removing it or modifying ended tasks."""
    identifier = item["id"]
    if identifier.startswith("failed:"):
        if not db.execute("""SELECT 1 FROM publication_batch_selections WHERE batch_id=? AND selection_key=?
                AND task_id IS NULL AND queue_removed_at IS NULL AND json_extract(result,'$.ok')=0""",
                          _failed_target_key(item)).fetchone():
            raise DomainError("未找到此未建单记录", "not_found", 404)
        return {"id": identifier, "ok": False, "skipped": True, "status": "not_created",
                "code": "not_created", "message": "未建立发布任务，已跳过"}

    task = db.execute("""SELECT t.status,t.control_revision,t.cancel_requested,r.id AS receipt_id
        FROM tasks t LEFT JOIN receipts r ON r.task_id=t.id
        WHERE t.id=? AND t.trashed_at IS NULL AND t.queue_removed_at IS NULL""", (identifier,)).fetchone()
    if task is None:
        raise DomainError("发布队列中没有这条计划", "not_found", 404)
    status = "recorded" if task["receipt_id"] else task["status"]
    if status in FINISHED_STATES:
        return {"id": identifier, "ok": False, "skipped": True, "status": status,
                "control_revision": task["control_revision"], "code": "already_finished", "message": "计划已结束，已跳过"}
    if task["cancel_requested"] and status in {"cancelling", "reconciling"}:
        return {"id": identifier, "ok": False, "skipped": True, "status": status,
                "control_revision": task["control_revision"], "code": "already_cancelling", "message": "已请求取消，已跳过"}
    return {**store._task_action(db, identifier, "cancel", item), "ok": True}


def remove(store, db, item, at):
    """Hide one queue entry while keeping its source, history and receipt delivery."""
    identifier = item["id"]
    if identifier.startswith("failed:"):
        removed = db.execute("""UPDATE publication_batch_selections SET queue_removed_at=?
            WHERE batch_id=? AND selection_key=? AND task_id IS NULL
            AND queue_removed_at IS NULL AND json_extract(result,'$.ok')=0""", (at, *_failed_target_key(item)))
        if not removed.rowcount:
            raise DomainError("未找到此未建单记录", "not_found", 404)
        return {"id": identifier, "control_revision": None}

    task = _mutable_task(store, db, identifier, item)
    if not _can_remove(task):
        raise DomainError("此条正在处理，请等执行结束并核对提交结果后再移除", "queue_entry_active", 409)
    cancelled = task["status"] not in FINISHED_STATES
    status = "cancelled" if cancelled else task["status"]
    revision = task["control_revision"] + 1
    db.execute("""UPDATE tasks SET queue_removed_at=?,control_revision=?,status=?,
        cancel_requested=?,execution_authorized=0,pause_requested=0 WHERE id=?""",
               (at, revision, status, 1 if cancelled else task["cancel_requested"], identifier))
    if cancelled:
        db.execute("INSERT INTO changes(entity,entity_id,content,created_at) VALUES ('plan',?,?,?)",
                   (identifier, json.dumps({"action": "remove", "before_status": task["status"], "status": status}), at))
    return {"id": identifier, "control_revision": revision, "cancelled": cancelled}
