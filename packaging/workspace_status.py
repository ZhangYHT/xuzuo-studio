"""Read-only installation preflight. Print catalog totals and active work only."""

import argparse
from contextlib import closing
import json
from pathlib import Path
import sys

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from workbench.publication_checkpoints import ACTIVE_CHECKPOINT_SQL
from workbench.workspace import inspect_workspace, readonly


def status(directory):
    info = inspect_workspace(directory)
    if not info:
        raise ValueError("所选目录没有工作区")
    with closing(readonly(info["path"])) as db:
        db.execute("BEGIN")
        totals = {name: db.execute(f"SELECT count(*) FROM {name}").fetchone()[0]
                  for name in ("accounts", "drafts", "tasks", "receipts", "collection_outbox")}
        busy = {
            "publishing": "SELECT count(*) FROM execution_attempts WHERE status='running'",
            "plans_in_execution": "SELECT count(*) FROM tasks WHERE status IN ('running','submitting','cancelling')",
            "screenshot": "SELECT count(*) FROM receipt_capture_jobs WHERE state='running'",
            "active_editor": f"SELECT count(*) FROM publication_checkpoints WHERE {ACTIVE_CHECKPOINT_SQL}",
            "sending_notification": "SELECT count(*) FROM collection_outbox WHERE sending_pid IS NOT NULL",
        }
        active = {key: db.execute(query).fetchone()[0] for key, query in busy.items()}
        enabled = json.loads(db.execute("SELECT content FROM execution_settings WHERE id=1").fetchone()[0])["enabled"]
        authorized = db.execute("SELECT count(*) FROM tasks WHERE status='ready' AND execution_authorized=1 AND trashed_at IS NULL").fetchone()[0]
        unresolved = db.execute("SELECT count(*) FROM tasks WHERE status IN ('unknown','reconciling') AND trashed_at IS NULL").fetchone()[0]
        return {"schema": info["version"], "totals": totals, "active": active, "executor_enabled": bool(enabled),
                "authorized_waiting": authorized, "awaiting_reconciliation": unresolved}


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("directory", type=Path)
    args = parser.parse_args()
    print(json.dumps(status(args.directory), ensure_ascii=False))
