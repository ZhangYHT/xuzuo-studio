"""Reproduce the 0.4.32 design review with disposable data. No worker or browser starts."""

import json
from concurrent.futures import ThreadPoolExecutor, wait
from pathlib import Path
import sys
import tempfile
from statistics import median
from threading import Event
from time import perf_counter
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
from workbench.evidence_queue import capture_target
from workbench.errors import DomainError
from workbench.store import Store
from workbench.version import VERSION


class OfflineCredentials:
    def get(self, target):
        return None


def rejected_code(command):
    try:
        command()
    except DomainError as exc:
        return exc.code
    return "accepted"


def plan_probe(store):
    asset_id = "a" * 32
    filename = asset_id + ".png"
    store.register_assets([{"id": asset_id, "name": "fixture.png", "mime": "image/png",
                            "file": filename, "url": "/media/" + filename}])
    account = store.add_account({"name": "离线样例"})
    store.integration.bind_account(account, {"expected_revision": 1, "handle": "fixture-account"})
    store.configure_execution({"enabled": False})
    targets = []
    for index in range(24):
        work = store.create_work({"body": f"示例 {index}", "kind": "image", "asset_ids": [asset_id]})
        targets.append({"work_id": work["id"], "expected_revision": work["revision"], "account_id": account})

    # A synthetic future request, sent only to this temporary store.
    targets[0]["platform_id"] = "simulated-b"
    with patch.object(store.library, "placements", wraps=store.library.placements) as placements:
        first = store.create_batch({"targets": targets, "idempotency_key": "fresh"})
    repeat = store.create_batch({"targets": targets, "start": False, "idempotency_key": "other-attempt"})
    again = store.create_batch({"targets": targets, "start": False, "idempotency_key": "other-attempt"})
    with store.connect() as db:
        first_plan = db.execute("SELECT snapshot FROM tasks WHERE id=?", (first["items"][0]["task_id"],)).fetchone()
        snapshot = json.loads(first_plan[0])
        enabled = json.loads(db.execute("SELECT content FROM execution_settings WHERE id=1").fetchone()[0])["enabled"]
        attempts = db.execute("SELECT count(*) FROM execution_attempts").fetchone()[0]
        authorized = db.execute("SELECT count(*) FROM tasks WHERE execution_authorized=1").fetchone()[0]
        batch_exists = bool(db.execute("SELECT 1 FROM publication_batches WHERE id=?", (repeat["batch_id"],)).fetchone())
    claim = store.claim_execution()  # Only obtains a local task and attempt. No execution worker.
    evidence_result = rejected_code(lambda: store.complete_execution(
        claim["id"], claim["attempt_id"], {"evidence": {"kind": "api_accepted", "text": "Accepted"}}))
    object_result = rejected_code(lambda: capture_target({"kind": "image", "platform_post_id": "fixture/item-35"}))
    result = {
        "target_count": len(targets), "accepted_plans": first["succeeded"],
        "placements_calls_during_batch": placements.call_count,
        "enabled_when_start_omitted": enabled, "authorized_rows": authorized,
        "attempts_before_manual_local_claim": attempts,
        "unknown_platform_preserved_in_snapshot": snapshot.get("platform_id") == "simulated-b",
        "all_duplicate_batch": {"failed": repeat["failed"], "has_returned_id": bool(repeat["batch_id"]),
                                "has_batch_record": batch_exists, "replay_same_result": repeat == again},
        "synthetic_acceptance_result": evidence_result, "opaque_capture_id_result": object_result,
    }
    assert result["accepted_plans"] == 24 and authorized == 24 and enabled and attempts == 0
    assert not result["unknown_platform_preserved_in_snapshot"] and repeat["failed"] == 24 and not batch_exists
    assert repeat == again and evidence_result == "submission_uncertain" and object_result == "capture_target_invalid"
    return result


def contention_probe(store):
    started = Event()

    def full_view():
        started.set()
        return store.state()

    with ThreadPoolExecutor(max_workers=1) as executor:
        with store.write():
            pending = executor.submit(full_view)
            assert started.wait(3)
            with store.connect() as db:
                simple_result = db.execute("SELECT count(*) FROM drafts").fetchone()[0]
            blocked = pending in wait([pending], timeout=0.25).not_done
        assert pending.result(timeout=5)["drafts"]
    assert blocked
    return {"read_only_count_while_writer_active": simple_result, "full_state_waited_250ms": blocked,
            "full_state_completed_after_release": True}


def future_version_probe(path):
    store = Store(path, credentials=OfflineCredentials())
    with store.connect() as db:
        db.execute("PRAGMA user_version=7")
    reopened = Store(path, credentials=OfflineCredentials())
    reopened.add_account({"name": "向前兼容性样例"})
    with reopened.connect() as db:
        rows = db.execute("SELECT count(*) FROM accounts").fetchone()[0]
        version = db.execute("PRAGMA user_version").fetchone()[0]
    assert rows == 1 and version == 7
    return {"synthetic_schema_marker": version, "older_program_wrote_accounts": rows}


def read_cost_probe(path):
    store = Store(path, credentials=OfflineCredentials())
    output, previous = [], 0
    for size in (24, 240):
        for index in range(previous, size):
            store.create_work({"body": f"隔离目录中的模拟图文 {index}", "kind": "image"})
        previous = size
        elapsed = []
        for run in range(8):
            start = perf_counter()
            encoded = json.dumps(store.state(), ensure_ascii=False, separators=(",", ":")).encode("utf-8")
            if run:
                elapsed.append((perf_counter() - start) * 1000)
        output.append({"drafts": size, "bytes": len(encoded), "median_ms": round(median(elapsed), 2)})
    return output


if __name__ == "__main__":
    with tempfile.TemporaryDirectory() as temporary:
        root = Path(temporary)
        store = Store(root / "plans", credentials=OfflineCredentials())
        result = {"version": VERSION, "scope": "offline; synthetic data; no network or browser",
                  "batch": plan_probe(store), "contention": contention_probe(store),
                  "downgrade": future_version_probe(root / "future"),
                  "store_state_json_drafts_only": read_cost_probe(root / "reads")}
    print(json.dumps(result, ensure_ascii=False, indent=2))
