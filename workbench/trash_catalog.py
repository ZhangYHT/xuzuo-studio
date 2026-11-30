"""Read recoverable rows without loading active works, media or browser profiles."""

import json
from datetime import datetime, timezone

from workbench.content_text import snapshot_title_label, work_label


def _trash_order(record):
    try:
        stamp = datetime.fromisoformat(record["trashed_at"])
        if stamp.tzinfo is None:
            stamp = stamp.replace(tzinfo=timezone.utc)
        return stamp, record["title"]
    except ValueError:
        return datetime.min.replace(tzinfo=timezone.utc), record["title"]


def read(store, db):
    locations = store.library.folder_locations(db, include_trash=True)
    records = []

    def add(row, resource, title, path=(), reason=""):
        records.append({"id": row["id"], "resource": resource, "revision": row["revision"],
                        "title": title, "trashed_at": row["trashed_at"], "category_path": path,
                        "reason": reason})

    folders = db.execute("""SELECT id,name,revision,trashed_at FROM library_folders
        WHERE trashed_at IS NOT NULL AND trash_root_id=id""")
    for row in folders:
        add(row, "library-folders", row["name"], locations.get(row["id"], {}).get("category_path", ()))

    works = db.execute("""SELECT d.id,d.content,d.revision,d.trashed_at,p.folder_id,m.root_id,
        f.name AS root_name FROM drafts d LEFT JOIN library_placement p ON p.work_id=d.id
        LEFT JOIN library_folder_trash_works m ON m.work_id=d.id
        LEFT JOIN library_folders f ON f.id=m.root_id WHERE d.trashed_at IS NOT NULL""")
    for row in works:
        reason = f"随文件夹「{row['root_name']}」一并恢复或删除" if row["root_id"] else ""
        add(row, "works", work_label(json.loads(row["content"])),
            locations.get(row["folder_id"], {}).get("category_path", ()), reason)

    accounts = db.execute("""SELECT a.id,a.name,a.revision,a.trashed_at,json_extract(l.content,'$.nickname') AS nickname
        FROM accounts a LEFT JOIN account_links l ON l.account_id=a.id WHERE a.trashed_at IS NOT NULL""")
    for row in accounts:
        add(row, "accounts", row["nickname"] or row["name"])

    for row in db.execute("SELECT id,content,revision,trashed_at FROM receipts WHERE trashed_at IS NOT NULL"):
        snapshot = json.loads(row["content"]).get("snapshot") or {}
        add(row, "receipts", snapshot_title_label(snapshot), (snapshot.get("library_origin") or {}).get("category_path") or ())

    for row in db.execute("SELECT id,snapshot,control_revision AS revision,trashed_at FROM tasks WHERE trashed_at IS NOT NULL"):
        snapshot = json.loads(row["snapshot"])
        add(row, "publication-plans", snapshot_title_label(snapshot), (snapshot.get("library_origin") or {}).get("category_path") or ())

    return {"items": sorted(records, key=_trash_order, reverse=True)}
