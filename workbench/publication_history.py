"""Project accepted submissions and work-specific moderation evidence."""

import json

from workbench.errors import DomainError
from workbench.evidence_queue import aware_time, capture_target, publisher_identity


RECEIPT_MATCHES_TASK = """(
    (r.work_id IS NULL OR r.work_id=t.draft_id)
    AND (COALESCE(json_extract(r.content,'$.account_id'),'')='' OR json_extract(r.content,'$.account_id')=t.account_id)
    AND (COALESCE(json_extract(r.content,'$.platform_id'),'')='' OR json_extract(r.content,'$.platform_id')=t.platform_id)
)"""

ACCEPTED_RECEIPT = f"""(
    r.plan_cancelled=0 AND json_extract(r.content,'$.status') IN ('submitted','reviewing','public','rejected','unavailable')
    AND (t.id IS NULL OR {RECEIPT_MATCHES_TASK})
)"""

RECEIPT_ACCEPTED_AT = """COALESCE(
    CASE WHEN json_extract(r.content,'$.source')='platform'
              AND COALESCE(json_extract(r.content,'$.submission_evidence.kind'),'')<>'creator_center_user_confirmation'
              AND julianday(json_extract(r.content,'$.submission_evidence.observed_at')) IS NOT NULL
         THEN json_extract(r.content,'$.submission_evidence.observed_at') END,
    CASE WHEN julianday(json_extract(r.content,'$.submitted_at')) IS NOT NULL
         THEN json_extract(r.content,'$.submitted_at') END,
    CASE WHEN julianday(json_extract(r.content,'$.published_at')) IS NOT NULL
         THEN json_extract(r.content,'$.published_at') END
)"""


PLATFORM_ACCEPTED_ATTEMPT = "(e.status='submitted' AND COALESCE(e.error,'')='')"
UNRESOLVED_ATTEMPT = "(e.status IN ('uncertain','interrupted') OR (e.status='submitted' AND COALESCE(e.error,'')<>''))"

ATTRIBUTABLE_INTENT = """(
    e.task_id=t.id AND e.account_id=t.account_id AND e.platform_id=t.platform_id
    AND e.submit_intent_at IS NOT NULL
)"""

CREATOR_CONFIRMATION = """(
    c.entity='plan' AND c.entity_id=t.id
    AND json_extract(c.content,'$.action')='confirm-received'
    AND json_extract(c.content,'$.evidence.kind')='creator_center_user_confirmation'
    AND json_extract(c.content,'$.evidence.attempt_id')=e.id
    AND julianday(json_extract(c.content,'$.evidence.submit_intent_at'))=julianday(e.submit_intent_at)
)"""

ACCEPTED_ATTEMPT = f"""(
    {ATTRIBUTABLE_INTENT} AND (
        {PLATFORM_ACCEPTED_ATTEMPT} OR ({UNRESOLVED_ATTEMPT} AND EXISTS(
            SELECT 1 FROM changes c WHERE {CREATOR_CONFIRMATION}
        ))
    )
)"""

ACCEPTED_ATTEMPT_AT = f"CASE WHEN {PLATFORM_ACCEPTED_ATTEMPT} THEN e.finished_at ELSE e.submit_intent_at END"

ACCEPTED_TASK = f"""(
    t.status='recorded' AND ({ACCEPTED_RECEIPT} OR
        EXISTS(SELECT 1 FROM execution_attempts e WHERE {ACCEPTED_ATTEMPT}))
)"""

ACCEPTED_TASK_AT = f"""COALESCE(
    CASE WHEN {ACCEPTED_RECEIPT} THEN {RECEIPT_ACCEPTED_AT} END,
    (SELECT {ACCEPTED_ATTEMPT_AT} FROM execution_attempts e WHERE {ACCEPTED_ATTEMPT}
     ORDER BY e.started_at DESC,e.rowid DESC LIMIT 1)
)"""

RECEIPT_REVIEW = f"""CASE WHEN t.status='recorded' AND r.plan_cancelled=0 AND {RECEIPT_MATCHES_TASK}
    AND NOT COALESCE({ACCEPTED_RECEIPT},0) THEN (
        SELECT json_object('evidence',json_extract(c.content,'$.evidence'),'platform_publish_at',e.platform_publish_at)
        FROM execution_attempts e JOIN changes c ON {CREATOR_CONFIRMATION}
        WHERE {ATTRIBUTABLE_INTENT} AND {UNRESOLVED_ATTEMPT}
        ORDER BY c.rowid DESC LIMIT 1
    ) END"""


def accepted_during(db, start, end):
    return db.execute(f"""
        WITH accepted(at) AS (
            SELECT {ACCEPTED_TASK_AT}
            FROM tasks t LEFT JOIN receipts r ON r.task_id=t.id
            WHERE {ACCEPTED_TASK}

            UNION ALL

            SELECT {RECEIPT_ACCEPTED_AT}
            FROM receipts r LEFT JOIN tasks t ON t.id=r.task_id
            WHERE t.id IS NULL AND {ACCEPTED_RECEIPT}
        )
        SELECT COUNT(*) FROM accepted WHERE julianday(at)>=julianday(?) AND julianday(at)<julianday(?)
    """, (start.isoformat(), end.isoformat())).fetchone()[0]


def receipt_rows(db, item_id=None):
    condition = "WHERE r.id=?" if item_id else ""
    return db.execute(f"""SELECT r.*, {ACCEPTED_RECEIPT} AS accepted,
        CASE WHEN {ACCEPTED_RECEIPT} THEN {RECEIPT_ACCEPTED_AT} END AS accepted_at,
        {RECEIPT_REVIEW} AS review
        FROM receipts r LEFT JOIN tasks t ON t.id=r.task_id
        {condition} ORDER BY r.created_at DESC,r.id""", (item_id,) if item_id else ())


def work_stats(db, work_ids):
    if not work_ids:
        return {}
    rows = db.execute(f"""WITH selected(id) AS (SELECT value FROM json_each(?))
        SELECT t.draft_id AS work_id, t.account_id,
            COALESCE(NULLIF(t.account_name,''),json_extract(r.content,'$.account_name')) AS account_name,
            {ACCEPTED_TASK_AT} AS accepted_at
        FROM selected s JOIN tasks t ON t.draft_id=s.id
        LEFT JOIN receipts r ON r.task_id=t.id
        WHERE {ACCEPTED_TASK}

        UNION ALL

        SELECT r.work_id, json_extract(r.content,'$.account_id'), json_extract(r.content,'$.account_name'), {RECEIPT_ACCEPTED_AT}
        FROM selected s JOIN receipts r ON r.work_id=s.id
        LEFT JOIN tasks t ON t.id=r.task_id
        WHERE t.id IS NULL AND {ACCEPTED_RECEIPT}
    """, (json.dumps(work_ids),))
    stats = {}
    for row in rows:
        item = stats.setdefault(row["work_id"], {"accounts": set(), "account_names": set(), "count": 0, "latest": None,
                                                  "accepted_at": None, "latest_account_name": None})
        item["count"] += 1
        if row["account_id"]:
            item["accounts"].add(row["account_id"])
        if isinstance(account_name := row["account_name"], str) and account_name.strip():
            item["account_names"].add(account_name.strip())
        stamp = aware_time(row["accepted_at"])
        if stamp and (item["latest"] is None or stamp > item["latest"]):
            item["latest"], item["accepted_at"], item["latest_account_name"] = stamp, row["accepted_at"], row["account_name"]
    return {work_id: {"latest_accepted_at": item["accepted_at"], "accepted_account_count": len(item["accounts"]),
                      "accepted_submission_count": item["count"], "latest_accepted_account_name": item["latest_account_name"],
                      "accepted_account_names": sorted(item["account_names"])}
            for work_id, item in stats.items()}


EMPTY_WORK_STATS = {"latest_accepted_at": None, "accepted_account_count": 0, "accepted_submission_count": 0,
                    "latest_accepted_account_name": None, "accepted_account_names": []}


def _collection_approval(row, target, identity):
    if (row["collection_account_id"] != row["account_id"] or not row["collection_payload"]
            or not row["collection_remote"]):
        return None
    uid = identity.get("sec_uid")
    handle = identity.get("handle")
    if not uid and handle and row["account_identity"]:
        current = publisher_identity(json.loads(row["account_identity"]))
        if handle.casefold() == current.get("handle", "").casefold():
            uid = current.get("sec_uid")
    if not uid:
        return None
    try:
        payload = json.loads(row["collection_payload"])
        remote = json.loads(row["collection_remote"])
    except json.JSONDecodeError:
        return None
    if not isinstance(payload, dict) or not isinstance(remote, dict):
        return None
    accepted_count = payload.get("accepted_count")
    # The collection service's synced result matches each explicit post ID and author.
    # An account scan, owner-profile screenshot or manually edited receipt
    # does not establish the platform's moderation outcome.
    if (payload.get("account_sec_uid") == uid and type(accepted_count) is int and accepted_count == 1
            and payload.get("event_id") == remote.get("event_id") == row["collection_id"]
            and remote.get("status") == "synced" and remote.get("publication_ids") == [target["platform_post_id"]]
            and aware_time(remote.get("checked_at"))):
        return remote["checked_at"]
    return None


def completion(row, snapshot):
    status = {"accepted_at": None, "estimated_public_at": None,
              "acceptance_source": None,
              "moderation_status": "unknown", "moderation_observed_at": None,
              "moderation_source": None, "moderation_details_available": False}
    if row["section"] != "completed":
        return status
    content = json.loads(row["receipt_content"]) if row["receipt_content"] else {}
    evidence = content.get("submission_evidence")
    if not isinstance(evidence, dict):
        evidence = {}
    if evidence.get("kind") == "creator_center_user_confirmation":
        status["acceptance_source"] = "manual_creator_center"
    elif content.get("source"):
        status["acceptance_source"] = content["source"]
    elif row["last_submission_manually_confirmed"]:
        status["acceptance_source"] = "manual_creator_center"
    status["accepted_at"] = next((stamp for stamp in (row["receipt_accepted_at"], row["last_submission_at"])
                                  if aware_time(stamp)), None)
    method = content.get("execution_method") or row["execution_method"] or snapshot.get("publication", {}).get("mode")
    if snapshot.get("publication", {}).get("mode") == "platform_scheduled":
        if method == "platform_scheduled":
            dates = (content.get("platform_publish_at", row["last_platform_publish_at"]),)
        elif method == "local_scheduled":
            dates = (content.get("local_due_at"), row["local_due_at"])
        else:
            dates = ()
        status["estimated_public_at"] = next((stamp for stamp in dates if aware_time(stamp)), None)
    if row["platform_id"] != "douyin" or not content:
        return status
    try:
        target = capture_target(content)
    except DomainError:
        return status
    if not target["platform_post_id"]:
        return status
    identity = publisher_identity(content.get("snapshot", {}).get("publisher_identity"))
    observed_at = _collection_approval(row, target, identity)
    if observed_at:
        status.update(moderation_status="approved", moderation_source="collection", moderation_observed_at=observed_at)
    return status
