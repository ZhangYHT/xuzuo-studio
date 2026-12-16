"""Keep a confirmed desktop selection recoverable until its queue result is available."""

import json
import re

from workbench.errors import DomainError


def initialize(db):
    db.execute("""CREATE TABLE IF NOT EXISTS native_arrangements (
        id TEXT PRIMARY KEY, targets TEXT NOT NULL, acknowledged INTEGER NOT NULL DEFAULT 0)""")
    db.execute("""CREATE UNIQUE INDEX IF NOT EXISTS native_unacknowledged_arrangement
        ON native_arrangements(acknowledged) WHERE acknowledged=0""")


def pending(db):
    row = db.execute("SELECT id, targets FROM native_arrangements WHERE acknowledged=0").fetchone()
    return {"arrangement": {"operation_id": row["id"], "targets": json.loads(row["targets"])} if row else None}


def _valid_id(value):
    return isinstance(value, str) and re.fullmatch(r"[a-f0-9]{32}", value)


OVERRIDE_FIELDS = {"title", "tags"}
TARGET_FIELDS = {"work_id", "account_id", "expected_revision"}


def validate_overrides(overrides):
    """Check one target's temporary title/tags without rewriting the request.

    The exact payload is persisted for replay, so validation never normalizes
    it: the batch chunk must still compare equal to the remembered targets.
    """
    if overrides is None:
        return
    if not isinstance(overrides, dict):
        raise DomainError("本次投稿设置需要为对象", field="overrides")
    if set(overrides) - OVERRIDE_FIELDS:
        raise DomainError("本次投稿设置只能包含作品名称和标签", field="overrides")
    if "title" in overrides:
        title = overrides["title"]
        if not isinstance(title, str) or len(title) > 200:
            raise DomainError("作品名称需要为文本且最多 200 个字符", field="title")
    if "tags" in overrides:
        tags = overrides["tags"]
        if not isinstance(tags, list) or any(not isinstance(tag, str) for tag in tags):
            raise DomainError("标签需要为文本列表", field="tags")
        unique = list(dict.fromkeys(tags))
        if len(unique) > 30 or any(len(tag) > 50 for tag in unique):
            raise DomainError("标签最多 30 个，每个最多 50 字", field="tags")


def remember(db, data):
    operation = data.get("operation_id")
    targets = data.get("targets")
    if not _valid_id(operation) or not isinstance(targets, list) or not targets:
        raise DomainError("缺少本次投稿确认编号或目标", field="targets")
    seen = set()
    for item in targets:
        if (not isinstance(item, dict) or not TARGET_FIELDS <= set(item) or set(item) - TARGET_FIELDS - {"overrides"}
                or not _valid_id(item["work_id"]) or not _valid_id(item["account_id"])
                or type(item["expected_revision"]) is not int or item["expected_revision"] < 1):
            raise DomainError("本次确认含有无效的作品或账号", field="targets")
        if "overrides" in item:
            validate_overrides(item["overrides"])
        pair = (item["work_id"], item["account_id"])
        if pair in seen:
            raise DomainError("同一作品与账号不能在本次确认中重复出现", field="targets")
        seen.add(pair)
    encoded = json.dumps(targets, sort_keys=True, separators=(",", ":"))
    previous = db.execute("SELECT targets FROM native_arrangements WHERE id=?", (operation,)).fetchone()
    if previous:
        if previous["targets"] != encoded:
            raise DomainError("本次投稿确认的范围已变化", "batch_scope_conflict", 409)
    elif pending(db)["arrangement"] is not None:
        raise DomainError("请先核对上一次投稿确认", "native_arrangement_pending", 409)
    else:
        db.execute("INSERT INTO native_arrangements(id,targets) VALUES(?,?)", (operation, encoded))
    return {"ok": True}


def acknowledge(db, operation):
    row = db.execute("SELECT targets,acknowledged FROM native_arrangements WHERE id=?", (operation,)).fetchone()
    if row is None:
        raise DomainError("没有找到这次投稿确认", "not_found", 404)
    if not row["acknowledged"]:
        expected = {(item["work_id"], item["account_id"]) for item in json.loads(row["targets"])}
        received = [tuple(item) for item in db.execute("""SELECT work_id,account_id FROM publication_batch_selections
            WHERE batch_id=?""", (operation,))]
        if len(received) != len(expected) or set(received) != expected:
            raise DomainError("本次投稿范围尚未完整登记", "native_arrangement_incomplete", 409)
        db.execute("UPDATE native_arrangements SET acknowledged=1 WHERE id=?", (operation,))
    return {"ok": True}


def validate_chunk(db, operation, targets, offset, count, start):
    row = db.execute("SELECT targets FROM native_arrangements WHERE id=?", (operation,)).fetchone()
    if row is None:
        return
    selected = json.loads(row["targets"])
    if (type(offset) is not int or offset < 0 or count != len(selected) or start is not True
            or targets != selected[offset:offset + len(targets)]):
        raise DomainError("与本次投稿确认的作品和账号范围不一致", "batch_scope_conflict", 409)
