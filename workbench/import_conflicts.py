"""Resolve repeated imports using the submitted source paths and original works."""

import json
import ntpath

from workbench.errors import DomainError


def source_key(asset):
    full = (asset.get("local_source_path") or "").replace("\\", "/")
    member = asset.get("archive_member") or asset.get("source_relative_path", "")
    if full:
        prefix = full.removesuffix("/" + member) if member else full
        reference = asset.get("source_reference", "")
        # 0.4.28 recorded the actual container name before its member path,
        # including containers detected from their bytes under another suffix.
        legacy_archive = ("source" not in asset and asset.get("source_label") not in (None, "", "本机文件")
                          and reference != member
                          and ("/" + reference).endswith("/" + ntpath.basename(prefix) + "/" + member))
        if prefix != full and (asset.get("archive_member") or asset.get("source", -1) >= 0 or legacy_archive):
            return ("archive", ntpath.normcase(ntpath.normpath(prefix)), member)
        return ("file", ntpath.normcase(ntpath.normpath(full)))
    # A file chooser in a web browser withholds the actual parent directory.
    # Never equate a bare upload name with a known local file.
    relative = asset.get("source_reference")
    if not relative or "/" not in relative:
        return None
    if asset.get("archive_member") or asset.get("source", -1) >= 0:
        archive = relative.removesuffix("/" + member)
        if "/" not in archive:
            return None
    return ("relative", relative)


def group_key(assets):
    paths = [source_key(asset) for asset in assets]
    return tuple(sorted(paths)) if paths and all(paths) else None


def source_index_key(assets):
    key = group_key(assets)
    return json.dumps(key, ensure_ascii=False, separators=(",", ":")) if key else None


def initialize_sources(db):
    if db.execute("SELECT 1 FROM sqlite_master WHERE name='import_origins'").fetchone():
        return
    db.execute("CREATE TABLE import_origins(work_id TEXT PRIMARY KEY, source_key TEXT)")
    db.execute("CREATE INDEX imported_source_keys ON import_origins(source_key)")
    # The 0.4 request ledger is needed only once, to identify original imports.
    db.execute("""INSERT INTO import_origins SELECT id,xuzuo_source_key(content) FROM drafts WHERE id IN
        (SELECT j.value FROM requests r,json_each(r.result,'$.ids') j WHERE r.key GLOB 'import:*')""")
    db.execute("""CREATE TRIGGER update_import_origin AFTER UPDATE OF content ON drafts
        WHEN EXISTS (SELECT 1 FROM import_origins WHERE work_id=NEW.id)
        BEGIN UPDATE import_origins SET source_key=xuzuo_source_key(NEW.content) WHERE work_id=NEW.id; END""")
    db.execute("""CREATE TRIGGER delete_import_origin AFTER DELETE ON drafts
        BEGIN DELETE FROM import_origins WHERE work_id=OLD.id; END""")


def resolve_import(store, db, manifest, groups, choices):
    files = {item["id"]: item for item in manifest["files"]}
    groups = manifest["groups"] if groups is None else groups
    if not isinstance(groups, list) or not 1 <= len(groups) <= 500 or not all(isinstance(g, dict) for g in groups):
        raise DomainError("至少保留一组作品，最多 500 组")
    if not isinstance(choices, dict):
        raise DomainError("请重新选择需要替换或跳过的素材")
    selected, actions, conflicts, seen_sources = set(), [], {}, set()
    for index, group in enumerate(groups):
        ids = group.get("file_ids")
        if not isinstance(ids, list) or not ids or not all(isinstance(i, str) and i in files for i in ids):
            raise DomainError("作品分组含有缺失素材")
        if len(set(ids)) != len(ids) or selected.intersection(ids):
            raise DomainError("分组中有重复素材")
        selected.update(ids)
        assets = [files[i] for i in ids]
        key = source_index_key(assets)
        candidates = db.execute("""SELECT d.id,d.revision,d.content FROM import_origins o
            JOIN drafts d ON d.id=o.work_id WHERE o.source_key=? AND d.trashed_at IS NULL""", (key,)).fetchall() if key else []
        repeated = bool(key and key in seen_sources)
        seen_sources.add(key)
        if not candidates and not repeated:
            actions.append(("create", None))
            continue
        reason = ""
        if repeated:
            reason = "本次已选过相同路径"
        elif len(candidates) > 1:
            reason = "作品库已有多份同路径的原稿，请先整理重复的原稿"
        elif store._active(db, candidates[0]["id"]):
            reason = "作品有未结束的发布计划，取消计划后才能替换"
        target = candidates[0] if len(candidates) == 1 else None
        conflicts[str(index)] = {
            "source": assets[0].get("local_source_path") or assets[0].get("source_reference") or assets[0]["name"],
            "file_count": len(assets), "id": target["id"] if target else None,
            "revision": target["revision"] if target else None, "reason": reason,
        }
        decision = choices.get(str(index))
        if isinstance(decision, dict) and all(decision.get(k) == conflicts[str(index)][k] for k in ("id", "revision")):
            action = decision.get("action")
            if action == "skip" or (action in ("media", "media_and_copy") and not reason):
                actions.append((action, target))
    if len(actions) != len(groups) or set(choices) != set(conflicts):
        raise DomainError("发现已导入的路径，请选择替换或跳过。", "import_source_conflict", 409,
                          details={"conflicts": conflicts})
    return groups, actions
