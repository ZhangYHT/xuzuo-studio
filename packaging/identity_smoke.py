"""Check duplicate identities through the shipped API using only fake records."""

import argparse
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
import json
from pathlib import Path
import shutil
import sqlite3
import tempfile
from uuid import uuid4

from crud_smoke import RunningPackage, fixture_root
from workbench.version import VERSION
from workbench.workspace import inspect_workspace


FAKE_UID = "release-fixture-SecUID-aB12"


def bind(api, account_id, handle, sec_uid="", *, expected=200):
    return api.call(f"/api/v2/accounts/{account_id}/identity", {
        "expected_revision": api.item("accounts", account_id)["revision"],
        "handle": handle, "sec_uid": sec_uid, "idempotency_key": uuid4().hex,
    }, expected=expected)


def assert_duplicate(result, existing_id, *, trashed=False, field="handle"):
    assert result["code"] == "duplicate_account" and result["field"] == field
    details = result["details"]
    assert details["existing_account_id"] == existing_id
    assert details["existing_account_name"]
    assert details["existing_account_trashed"] is trashed


def seed_authorized_cache(directory):
    # Only this stopped, newly-created fake database is edited. No credential is
    # saved, and the collection connection remains disabled throughout the test.
    with closing(sqlite3.connect(inspect_workspace(directory)["path"])) as database:
        config = json.loads(database.execute("SELECT content FROM collection_config WHERE id=1").fetchone()[0])
        assert not config["credential_saved"] and not config["enabled"]
        config["accounts"] = [{"id": "fictional-remote", "sec_uid": FAKE_UID,
                               "handle": "", "nickname": "虚构授权缓存", "enabled": True}]
        database.execute("UPDATE collection_config SET content=? WHERE id=1", (json.dumps(config),))
        database.commit()


def check_current(executable, directory):
    with RunningPackage(executable, directory, VERSION) as api:
        api.call("/api/v2/integration/config", {"enabled": False})
        payload = {"name": "虚构重复检查A", "handle": "  Release_Mixed  ", "idempotency_key": uuid4().hex}
        first = api.call("/api/v2/accounts", payload)
        assert api.call("/api/v2/accounts", payload) == first
        account_a = first["id"]
        count = len(api.state()["accounts"])
        duplicate = api.call("/api/v2/accounts", {"name": "不应留下的创建", "handle": "release_mixed"}, expected=409)
        assert_duplicate(duplicate, account_a)
        assert len(api.state()["accounts"]) == count
        account_b = api.call("/api/v2/accounts", {"name": "虚构重复检查B"})["id"]
        before = api.item("accounts", account_b)
        assert_duplicate(bind(api, account_b, "RELEASE_MIXED", expected=409), account_a)
        assert api.item("accounts", account_b)["revision"] == before["revision"]
        assert not api.item("accounts", account_b)["identity"].get("handle")
        bind(api, account_a, "release_mixed")
        account = api.item("accounts", account_a)
        api.call(f"/api/v2/accounts/{account_a}", {"expected_revision": account["revision"], "status": "disabled"}, method="PATCH")
        assert_duplicate(bind(api, account_b, "release_mixed", expected=409), account_a)
        account = api.item("accounts", account_a)
        api.call(f"/api/v2/accounts/{account_a}/trash", {"expected_revision": account["revision"]})
        assert_duplicate(bind(api, account_b, "release_mixed", expected=409), account_a, trashed=True)
        count = len(api.state()["accounts"]) + len(api.state()["trash"]["accounts"])
        duplicate = api.call("/api/v2/accounts", {"name": "回收身份不应重建", "handle": "RELEASE_MIXED"}, expected=409)
        assert_duplicate(duplicate, account_a, trashed=True)
        assert len(api.state()["accounts"]) + len(api.state()["trash"]["accounts"]) == count
        account = api.item("accounts", account_a, trashed=True)
        api.call(f"/api/v2/accounts/{account_a}/restore", {"expected_revision": account["revision"]})
        def concurrent_create(index):
            return api.call("/api/v2/accounts", {"name": f"虚构并发{index}", "handle": "Release_Concurrent"}, expected=(200, 409))
        with ThreadPoolExecutor(max_workers=2) as pool:
            results = list(pool.map(concurrent_create, range(2)))
        winners = [result for result in results if "id" in result]
        losers = [result for result in results if result.get("code") == "duplicate_account"]
        assert len(winners) == len(losers) == 1
        assert_duplicate(losers[0], winners[0]["id"])
    seed_authorized_cache(directory)
    with RunningPackage(executable, directory, VERSION) as api:
        bind(api, account_a, "UID_Owner_A", FAKE_UID)
        assert_duplicate(bind(api, account_b, "UID_Owner_B", FAKE_UID, expected=409), account_a, field="sec_uid")
        account = api.item("accounts", account_a)
        api.call(f"/api/v2/accounts/{account_a}/trash", {"expected_revision": account["revision"]})
        assert_duplicate(bind(api, account_b, "UID_Owner_B", FAKE_UID, expected=409), account_a, trashed=True, field="sec_uid")
    return {"atomic_handle_creation_rollback": True, "same_key_creation_replay": True,
            "trim_casefold_handle_duplicate": True, "own_identity_allowed": True,
            "disabled_and_recycled_identity_reserved": True, "exact_sec_uid_duplicate": True,
            "concurrent_creation_one_winner": True, "existing_account_location_metadata": True}


def check_legacy_restore(executable, previous_executable, directory, previous_version):
    # Seed unique identities through the genuine previous binary. Recreate the
    # historical duplicates in this stopped, synthetic catalog. Recent 0.4
    # versions already reject new duplicates through their public API.
    with RunningPackage(previous_executable, directory, previous_version) as api:
        ids = [api.call("/api/v2/accounts", {"name": f"虚构旧版重复{index}"})["id"] for index in range(8)]
        api.call("/api/v2/integration/config", {"enabled": False})
        handles = ["Legacy_Shared", "legacy_shared", "Legacy_UID_A", "Legacy_UID_B",
                   "Enable_Shared", "enable_shared", "Both_Trash", "both_trash"]
        for index, identifier in enumerate(ids):
            bind(api, identifier, f"generated_unique_{index}")
        account = api.item("accounts", ids[4])
        api.call(f"/api/v2/accounts/{ids[4]}", {"expected_revision": account["revision"], "status": "disabled"}, method="PATCH")
        for identifier in (ids[0], ids[2], ids[6], ids[7]):
            account = api.item("accounts", identifier)
            api.call(f"/api/v2/accounts/{identifier}/trash", {"expected_revision": account["revision"]})
    seed_authorized_cache(directory)
    with closing(sqlite3.connect(inspect_workspace(directory)["path"])) as db, db:
        for index, identifier in enumerate(ids):
            db.execute("UPDATE account_links SET content=json_set(content,'$.handle',?,'$.sec_uid',?) WHERE account_id=?",
                       (handles[index], FAKE_UID if index in (2, 3) else "", identifier))
    with RunningPackage(executable, directory, VERSION) as api:
        before = api.state()
        for archived, active, field in ((ids[0], ids[1], "handle"), (ids[2], ids[3], "sec_uid")):
            account = api.item("accounts", archived, trashed=True)
            result = api.call(f"/api/v2/accounts/{archived}/restore", {"expected_revision": account["revision"]}, expected=409)
            assert_duplicate(result, active, field=field)
            assert api.item("accounts", archived, trashed=True)["revision"] == account["revision"]
        disabled = api.item("accounts", ids[4])
        result = api.call(f"/api/v2/accounts/{ids[4]}", {"expected_revision": disabled["revision"], "status": "active"}, method="PATCH", expected=409)
        assert_duplicate(result, ids[5])
        assert api.item("accounts", ids[4])["revision"] == disabled["revision"]
        assert api.item("accounts", ids[4])["status"] == "disabled"
        after = api.state()
        assert len(before["accounts"]) == len(after["accounts"]) == 4
        assert len(before["trash"]["accounts"]) == len(after["trash"]["accounts"]) == 4
        account = api.item("accounts", ids[6], trashed=True)
        api.call(f"/api/v2/accounts/{ids[6]}/restore", {"expected_revision": account["revision"]})
        account = api.item("accounts", ids[7], trashed=True)
        result = api.call(f"/api/v2/accounts/{ids[7]}/restore", {"expected_revision": account["revision"]}, expected=409)
        assert_duplicate(result, ids[6])
        final = api.state()
        assert len(final["accounts"]) == 5 and len(final["trash"]["accounts"]) == 3
        assert {item["id"] for item in final["accounts"] + final["trash"]["accounts"]} == set(ids)
    return {"legacy_handle_restore_rejected": True, "legacy_sec_uid_restore_rejected": True,
            "failed_restore_preserves_history": True, "legacy_enable_duplicate_rejected": True,
            "both_recycled_allow_first_restore_only": True}


def main(executable, previous_executable, report, previous_version):
    temp_root = fixture_root()
    temp_root.mkdir(parents=True, exist_ok=True)
    directory = Path(tempfile.mkdtemp(prefix="identity-", dir=temp_root)).resolve()
    assert directory.parent == temp_root
    checks = check_current(executable, directory / "current")
    checks.update(check_legacy_restore(executable, previous_executable, directory / "legacy", previous_version))
    report.parent.mkdir(parents=True, exist_ok=True)
    report.write_text(json.dumps({"version": VERSION, "previous_version": previous_version, "checks": checks,
                                 "legacy_duplicates": "generated_in_stopped_fixture",
                                 "publisher_exercised": False, "credential_storage_exercised": False},
                                ensure_ascii=False, indent=2), encoding="utf-8")
    assert directory.resolve().parent == temp_root
    shutil.rmtree(directory)
    print(json.dumps(checks))


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("executable", type=Path)
    parser.add_argument("previous_executable", type=Path)
    parser.add_argument("report", type=Path)
    parser.add_argument("--previous-version", default="0.3.1")
    args = parser.parse_args()
    main(args.executable.resolve(), args.previous_executable.resolve(), args.report.resolve(), args.previous_version)
