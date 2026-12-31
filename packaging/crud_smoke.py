"""Exercise packaged management APIs and a real previous-version fake database.

Every workspace is newly created under output/release-smoke/<version>. The
publisher stays disabled and manual receipts have no remote URL. Authentication
values remain in memory and are omitted from the report.
"""

import argparse
import base64
from contextlib import closing
from datetime import datetime, timezone
from http.client import HTTPConnection, HTTPException
import io
import json
import os
from pathlib import Path
import shutil
import sqlite3
import subprocess
import tempfile
import time
from urllib.parse import urlsplit
from uuid import uuid4
from zipfile import ZipFile

from workbench.runtime import _loopback_url, _read_json, running_instance
from workbench.version import APP_ID, VERSION


ROOT = Path(__file__).resolve().parent.parent


def fixture_root():
    return (Path(os.environ.get("XUZUO_BUILD_OUTPUT", ROOT / "output")) / "release-smoke" / VERSION).resolve()
PNG = base64.b64decode("iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mNk+A8AAQUBAScY42YAAAAASUVORK5CYII=")
RESOURCES = {"accounts": "accounts", "works": "drafts", "publication-plans": "tasks", "receipts": "receipts"}


class PackagedApi:
    def __init__(self, url, token=None):
        parsed = urlsplit(url)
        if parsed.scheme != "http" or parsed.hostname != "127.0.0.1" or not parsed.port:
            raise RuntimeError("Packaged test escaped loopback")
        self.port = parsed.port
        self._token = token or ""
        state = self.state()
        assert state.get("executor", {}).get("enabled") is False

    def call(self, path, data=None, *, method="POST", expected=200, headers=None):
        request_headers = {"X-Workspace-Token": self._token, **(headers or {})}
        body = data if isinstance(data, bytes) else None
        if data is not None and not isinstance(data, bytes):
            body = json.dumps(data, ensure_ascii=False).encode("utf-8")
            request_headers["Content-Type"] = "application/json"
        connection = HTTPConnection("127.0.0.1", self.port, timeout=20)
        try:
            connection.request(method, path, body=body, headers=request_headers)
            response = connection.getresponse()
            value = response.read()
            statuses = (expected,) if isinstance(expected, int) else expected
            if response.status not in statuses:
                raise AssertionError(f"Packaged API {method} {path} returned {response.status}, expected {expected}")
            if response.getheader("Content-Type", "").startswith("application/json"):
                return json.loads(value)
            return value
        finally:
            connection.close()

    def state(self):
        state = self.call("/api/state", method="GET")
        token = state.pop("workspace_token", None)
        if token and not self._token:
            self._token = token
        return state

    def item(self, resource, identifier, *, trashed=False):
        state = self.state()
        values = state["trash"][RESOURCES[resource]] if trashed else state[RESOURCES[resource]]
        return next(item for item in values if item["id"] == identifier)

    def upload(self, path="/api/v2/media", revision=None):
        boundary = "fictional-release-" + uuid4().hex
        body = (f'--{boundary}\r\nContent-Disposition: form-data; name="files"; filename="fictional.png"\r\n'
                'Content-Type: image/png\r\n\r\n').encode() + PNG + f"\r\n--{boundary}--\r\n".encode()
        headers = {"Content-Type": "multipart/form-data; boundary=" + boundary}
        if revision is not None:
            headers["X-Attachments-Revision"] = str(revision)
        return self.call(path, body, headers=headers)

    def recycle(self, resource, identifier):
        column = "control_revision" if resource == "publication-plans" else "revision"
        for action in ("trash", "restore"):
            current = self.item(resource, identifier, trashed=action == "restore")
            self.call(f"/api/v2/{resource}/{identifier}/{action}", {
                "expected_revision": current[column], "idempotency_key": uuid4().hex,
            })
            self.item(resource, identifier, trashed=action == "trash")


class RunningPackage:
    def __init__(self, executable, directory, expected_version):
        self.executable, self.directory = Path(executable), Path(directory)
        self.expected_version = expected_version
        self.options = {"creationflags": subprocess.CREATE_NO_WINDOW} if os.name == "nt" else {}
        self.process = None

    def _owned_instance(self):
        instance = running_instance(self.directory)
        if instance is not None:
            return instance if instance["pid"] == self.process.pid else None
        if self.expected_version == VERSION:
            return None
        # Older test binaries predate instance IDs. They are launched on port 0
        # in our own fixture directory. Check the child PID and exact version
        # before issuing any fixture writes. Production discovery stays strict.
        marker = _read_json(self.directory / ".runtime" / "instance.json")
        if (not marker or "instance_id" in marker or marker.get("pid") != self.process.pid
                or marker.get("version") != self.expected_version):
            return None
        url = _loopback_url(marker.get("url"))
        if not url:
            return None
        connection = HTTPConnection("127.0.0.1", urlsplit(url).port, timeout=1)
        try:
            connection.request("GET", "/api/health")
            response = connection.getresponse()
            if response.status == 200:
                health = json.loads(response.read(4096))
                if isinstance(health, dict) and health.get("service") == APP_ID and health.get("version") == self.expected_version:
                    return marker
        except (ValueError, OSError, HTTPException):
            pass
        finally:
            connection.close()
        return None

    def __enter__(self):
        self.process = subprocess.Popen([str(self.executable), "--headless", "--data-dir", str(self.directory), "--port", "0"],
                                        stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, **self.options)
        try:
            deadline = time.monotonic() + 35
            while self.process.poll() is None and time.monotonic() < deadline:
                instance = self._owned_instance()
                if instance:
                    assert instance["version"] == self.expected_version
                    token = None
                    if self.expected_version == VERSION:
                        token = (self.directory / ".runtime" / "workspace-token").read_text(encoding="utf-8").strip()
                    return PackagedApi(instance["url"], token)
                time.sleep(0.1)
            raise RuntimeError("Packaged API did not become ready")
        except BaseException:
            self.__exit__()
            raise

    def __exit__(self, *args):
        if self.process.poll() is None:
            try:
                stop = subprocess.run([str(self.executable), "--headless", "--stop", "--data-dir", str(self.directory)],
                                      stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=25, **self.options)
                try:
                    self.process.wait(timeout=15)
                except subprocess.TimeoutExpired:
                    raise RuntimeError("Owned packaged test process did not stop normally") from None
                if stop.returncode or self.process.returncode:
                    raise RuntimeError("Packaged API did not exit normally")
            finally:
                if self.process.poll() is None:
                    self.process.kill()
                    self.process.wait(timeout=5)


def create_fixture(api, *, legacy_music=False):
    account = api.call("/api/v2/accounts", {"name": "发行虚构账号", "note": "isolated release fixture"})["id"]
    asset = api.upload()["assets"][0]["id"]
    work = api.call("/api/v2/works", {"title": "发行虚构作品", "body": "虚构迁移正文", "tags": ["C#开发", "New York"],
                                       "kind": "image", "account_id": account, "asset_ids": [asset],
                                       "category_path": ["发行迁移", "旧目录"],
                                       **({"music_category": "推荐", "music_name": "旧版手填曲名"} if legacy_music else {})})["id"]
    plan = api.call("/api/v2/publication-plans", {"work_id": work, "expected_revision": api.item("works", work)["revision"],
                                               "idempotency_key": uuid4().hex})["id"]
    receipt = api.call("/api/v2/receipts", {"task_id": plan, "url": "", "status": "submitted",
                                           "submitted_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
                                           "note": "虚构人工登记"})["id"]
    return {"account": account, "asset": asset, "work": work, "plan": plan, "receipt": receipt}


def preserved_view(api, ids):
    account, work = api.item("accounts", ids["account"]), api.item("works", ids["work"])
    plan, receipt = api.item("publication-plans", ids["plan"]), api.item("receipts", ids["receipt"])
    snapshot = {key: value for key, value in plan["snapshot"].items() if key != "library_origin"}
    snapshot.setdefault("platform_id", "douyin")
    return {"account": {key: account[key] for key in ("id", "name", "note")},
            "work": {**{key: work[key] for key in ("id", "title", "body", "tags", "account_id", "kind")},
                     "category_path": work.get("category_path", [])},
            "assets": [item["id"] for item in work["assets"]],
            "plan": {"id": plan["id"], "status": plan["status"], "snapshot": snapshot},
            "receipt": {**{key: receipt[key] for key in ("id", "task_id", "note", "submitted_at", "source")},
                        "work_id": receipt.get("work_id", ids["work"])}}


def check_folder_recycling(api, folder, work, receipt):
    def organize(operation, **fields):
        return api.call("/api/v2/library/organize", {"operation": operation, **fields,
                        "expected_revision": api.state()["library"]["revision"], "idempotency_key": uuid4().hex})

    empty = organize("create_folder", name="空目录", parent_id=folder)["id"]
    resource = f"/api/v2/library-folders/{folder}"
    before = api.item("works", work)
    organize("remove_folder", id=folder)
    archived = api.call(resource, method="GET")
    assert {item["id"] for item in archived["folders"]} == {folder, empty}
    assert [item["id"] for item in archived["works"]] == [work]
    assert {folder, empty}.isdisjoint(item["id"] for item in api.call("/api/v2/library-folders", method="GET")["items"])
    assert work not in {item["id"] for item in api.state()["drafts"]}
    event = next(row for row in api.state()["integration"]["events"] if row["receipt_id"] == receipt["id"])
    assert event["work_label"] == "发行虚构作品" and event["retry_block_reason"] == "作品在回收站，恢复后可重试"
    retry = f"/api/v2/integration/events/{event['id']}/retry"
    api.call(retry, {}, expected=409)
    assert api.item("receipts", receipt["id"])["snapshot"] == receipt["snapshot"]
    namesake = organize("create_folder", name=archived["name"], parent_id=archived["parent_id"])["id"]
    api.call(resource + "/restore", {"expected_revision": archived["revision"], "idempotency_key": uuid4().hex}, expected=409)
    assert api.call(resource, method="GET")["trashed_at"]
    rename = {"name": "发行验收已改名", "expected_revision": archived["revision"], "idempotency_key": uuid4().hex}
    renamed = api.call(resource, rename, method="PATCH")
    assert api.call(resource, rename, method="PATCH") == renamed
    command = {"expected_revision": renamed["revision"], "idempotency_key": uuid4().hex}
    restored = api.call(resource + "/restore", command)
    assert api.call(resource + "/restore", command) == restored
    after = api.item("works", work)
    assert api.call(retry, {})["id"] == event["id"]
    assert (after["folder_id"], after["body"], after["assets"]) == (before["folder_id"], before["body"], before["assets"])
    assert after["category_path"][-1] == rename["name"]
    assert api.call(f"/api/v2/library-folders/{namesake}", method="GET")["name"] == archived["name"]
    assert api.call(f"/api/v2/library-folders/{empty}", method="GET")["parent_id"] == folder
    organize("remove_folder", id=folder)
    preview = api.call(resource + "/purge-preview", {})
    assert preview["can_delete"] and preview["effects"]["delete_folders"] == 2 and preview["effects"]["delete_works"] == 1
    api.call(resource + "/purge", {"confirmed": True, "expected_revision": preview["expected_revision"],
                                 "preview_token": preview["preview_token"], "idempotency_key": uuid4().hex})
    for removed in (resource, f"/api/v2/library-folders/{empty}", f"/api/v2/works/{work}"):
        api.call(removed, method="GET", expected=404)
    assert api.item("receipts", receipt["id"])["snapshot"] == receipt["snapshot"]


def check_crud(api):
    ids = create_fixture(api)
    state = api.state()
    account = next(item for item in state["accounts"] if item["id"] == ids["account"])
    receipt = next(item for item in state["receipts"] if item["id"] == ids["receipt"])
    event = next(item for item in state["integration"]["events"] if item["receipt_id"] == receipt["id"])
    assert account["collection_binding"] == "未绑定"
    assert receipt["receipt_complete"] and receipt["collection"]["state"] == event["state"]
    body = {"name": "发行幂等虚构账号", "idempotency_key": uuid4().hex}
    first = api.call("/api/v2/accounts", body)
    assert api.call("/api/v2/accounts", body) == first
    account = api.item("accounts", first["id"])
    body = {"expected_revision": account["revision"], "note": "一次保存", "idempotency_key": uuid4().hex}
    saved = api.call(f"/api/v2/accounts/{account['id']}", body, method="PATCH")
    assert api.call(f"/api/v2/accounts/{account['id']}", body, method="PATCH") == saved
    work = api.item("works", ids["work"])
    body = {"expected_revision": work["revision"], "title": "发行修订作品", "idempotency_key": uuid4().hex}
    saved = api.call(f"/api/v2/works/{work['id']}", body, method="PATCH")
    assert api.call(f"/api/v2/works/{work['id']}", body, method="PATCH") == saved
    api.call(f"/api/v2/works/{work['id']}", {"expected_revision": work["revision"], "body": "过期版本不能覆盖"}, method="PATCH", expected=409)
    current = api.item("works", work["id"])
    assert current["title"] == "发行修订作品" and current["body"] == "虚构迁移正文"
    copy_body = {"expected_revision": current["revision"], "idempotency_key": uuid4().hex}
    copied = api.call(f"/api/v2/works/{work['id']}/copy", copy_body)
    assert api.call(f"/api/v2/works/{work['id']}/copy", copy_body) == copied
    copy_id = copied["id"]
    selection = [{"id": item["id"], "expected_revision": item["revision"]}
                 for item in (current, api.item("works", copy_id))]
    merge = {"items": selection, "idempotency_key": uuid4().hex}
    api.call("/api/v2/works/merge", merge, expected=422)
    choice = {"mode": "platform_scheduled", "date": api.state()["platform_scheduling"]["max_date"]}
    merge["changes"] = {"publication": choice}
    merged = api.call("/api/v2/works/merge", merge)
    assert api.call("/api/v2/works/merge", merge) == merged
    assert api.item("works", merged["id"])["publication"] == choice
    assert all(api.item("works", row["id"])["publication"] == {"mode": "immediate"} for row in selection)
    plan = api.call("/api/v2/publication-plans", {"work_id": copy_id, "expected_revision": api.item("works", copy_id)["revision"], "idempotency_key": uuid4().hex})["id"]
    assert api.item("works", copy_id)["title"] == current["title"]
    new_snapshot = api.item("publication-plans", plan)["snapshot"]
    assert new_snapshot["platform_title"] == current["title"] and new_snapshot["description_body"] == current["body"]
    assert api.item("works", copy_id)["locked"]
    api.call(f"/api/v2/works/{copy_id}", {"expected_revision": api.item("works", copy_id)["revision"], "title": "不能修改锁定作品"}, method="PATCH", expected=409)
    api.recycle("accounts", ids["account"])
    assert api.item("publication-plans", plan)["status"] == "paused"
    api.call(f"/api/v2/publication-plans/{plan}/cancel", {"expected_revision": api.item("publication-plans", plan)["control_revision"], "idempotency_key": uuid4().hex})
    assert not api.item("works", copy_id)["locked"]
    receipt = api.item("receipts", ids["receipt"])
    api.call(f"/api/v2/receipts/{receipt['id']}", {"expected_revision": receipt["revision"], "note": "修订人工备注", "idempotency_key": uuid4().hex}, method="PATCH")
    api.upload(f"/api/v2/receipts/{receipt['id']}/attachments", receipt["attachments_revision"])
    assert api.item("receipts", receipt["id"])["note"] == "修订人工备注"
    with ZipFile(io.BytesIO(api.call("/api/v2/exports", {"receipt_ids": [receipt["id"]], "allow_missing": True}))) as package:
        assert package.testzip() is None
        assert any(package.read(name) == PNG for name in package.namelist() if name.lower().endswith(".png"))
    for resource, identifier in (("receipts", ids["receipt"]), ("publication-plans", ids["plan"]), ("works", ids["work"]), ("works", copy_id), ("accounts", first["id"])):
        api.recycle(resource, identifier)
    for path in ("/api/v2/exports/preview", "/api/v2/exports"):
        api.call(path, {"receipt_ids": [], "allow_missing": True}, expected=400)
    receipt_before = api.item("receipts", ids["receipt"])
    folder = api.call("/api/v2/library/organize", {
        "operation": "create_folder", "name": "发行回执关联分类", "parent_id": None,
        "expected_revision": api.state()["library"]["revision"], "idempotency_key": uuid4().hex,
    })["id"]
    api.call("/api/v2/library/organize", {
        "operation": "move_works", "ids": [ids["work"]], "parent_id": folder,
        "expected_revision": api.state()["library"]["revision"], "idempotency_key": uuid4().hex,
    })
    path = f"/api/v2/publication-plans/{ids['plan']}"
    api.call(path + "/trash", {
        "expected_revision": api.item("publication-plans", ids["plan"])["control_revision"],
        "idempotency_key": uuid4().hex,
    })
    preview = api.call(path + "/purge-preview", {})
    assert preview["can_delete"] and preview["effects"]["retained_receipts"] == 1
    api.call(path + "/purge", {"confirmed": True, "expected_revision": preview["expected_revision"],
                               "preview_token": preview["preview_token"], "idempotency_key": uuid4().hex})
    api.call(path, method="GET", expected=404)
    kept = api.item("receipts", ids["receipt"])
    assert kept["work_id"] == ids["work"]
    assert kept["folder_id"] == api.item("works", ids["work"])["folder_id"] == folder
    assert kept["category_path"] == ["发行回执关联分类"]
    assert kept["snapshot"] == receipt_before["snapshot"]
    assert kept["revision"] == receipt_before["revision"]
    assert kept["attachments_revision"] == receipt_before["attachments_revision"]
    check_folder_recycling(api, folder, ids["work"], kept)
    return {"account_crud": True, "collection_binding_and_receipt_status": True,
            "work_crud_and_copy": True, "metadata_idempotency": True,
            "stale_revision_rejected": True, "plan_lock_cancel": True, "account_restore_keeps_plan_paused": True,
            "receipt_crud_attachments_export": True, "history_restore": True,
            "explicit_empty_export_selection_rejected": True,
            "merge_requires_fresh_publication_choice_and_preserves_sources": True,
            "archived_work_keeps_original_notification_and_blocks_retry_until_restored": True,
            "receipt_work_link_survives_plan_purge": True,
            "receipt_classification_tracks_live_work_after_plan_purge": True,
            "receipt_snapshot_and_revisions_preserved_after_plan_purge": True,
            "folder_subtree_recycle_restore_and_purge_preserves_receipt": True}


def main(executable, previous_executable, report, previous_version):
    temp_root = fixture_root()
    temp_root.mkdir(parents=True, exist_ok=True)
    directory = Path(tempfile.mkdtemp(prefix="management-", dir=temp_root)).resolve()
    assert directory.parent == temp_root
    with RunningPackage(executable, directory / "crud", VERSION) as api:
        checks = check_crud(api)
    with RunningPackage(previous_executable, directory / "upgrade", previous_version) as api:
        ids = create_fixture(api, legacy_music=True)
        pending = api.call("/api/v2/publication-plans", {
            "work_id": ids["work"], "expected_revision": api.item("works", ids["work"])["revision"],
            "idempotency_key": uuid4().hex})["id"]
        before = preserved_view(api, ids)
        old_title_model = "description_body" not in before["plan"]["snapshot"]
        former_name = before["work"]["title"]
        if old_title_model:
            before["work"]["title"] = api.item("works", ids["work"]).get("platform_title", "")
    with RunningPackage(executable, directory / "upgrade", VERSION) as api:
        assert preserved_view(api, ids) == before
        if old_title_model:
            assert api.item("works", ids["work"])["previous_local_title"] == former_name
        assert api.item("receipts", ids["receipt"])["work_id"] == ids["work"]
        assert api.call("/media/" + api.item("works", ids["work"])["assets"][0]["file"], method="GET") == PNG
        assert api.item("works", ids["work"])["created_at"]
        category = before["work"]["category_path"]
        for resource, identifier in (("publication-plans", ids["plan"]),
                                     ("publication-plans", pending), ("receipts", ids["receipt"])):
            item = api.item(resource, identifier)
            assert item["category_path"] == item["snapshot"]["library_origin"]["category_path"] == category
        pending_plan = api.item("publication-plans", pending)
        assert pending_plan["status"] == "ready"
        assert pending_plan["snapshot"]["music_category"] == "推荐" and not pending_plan["snapshot"].get("music_name")
        assert api.item("works", ids["work"])["music_category"] == "推荐"
        assert not api.item("works", ids["work"]).get("music_name")
        assert api.item("receipts", ids["receipt"])["snapshot"].get("music_name") == before["plan"]["snapshot"].get("music_name")
        second_account = api.call("/api/v2/accounts", {"name": "迁移后的第二虚构账号"})["id"]
        target = {"work_id": ids["work"], "account_id": second_account,
                  "expected_revision": api.item("works", ids["work"])["revision"], "idempotency_key": uuid4().hex}
        second_plan = api.call("/api/v2/publication-plans", target)["id"]
        snapshot = api.item("publication-plans", second_plan)["snapshot"]
        assert snapshot["platform_title"] == before["work"]["title"] and snapshot["description_body"] == before["work"]["body"]
        api.call("/api/v2/publication-plans", {**target, "idempotency_key": uuid4().hex}, expected=409)
        assert api.item("works", ids["work"])["active_plan_count"] == 2
    from workbench.workspace import SCHEMA, inspect_workspace
    with closing(sqlite3.connect(inspect_workspace(directory / "upgrade")["path"])) as database:
        schema = database.execute("PRAGMA user_version").fetchone()[0]
        assert schema == SCHEMA
    with RunningPackage(executable, directory / "upgrade", VERSION) as api:
        assert preserved_view(api, ids) == before
        assert api.item("publication-plans", second_plan)["account_id"] == second_account
        assert api.item("works", ids["work"])["active_plan_count"] == 2
    checks.update(previous_fixture_compatible=True, schema_user_version=schema, second_start_preserves_migration=True,
                  legacy_pending_plan_preserved=True, migrated_categories_across_stages=True,
                  migrated_work_account_unique_index=True, migrated_receipt_work_link=True)
    report.parent.mkdir(parents=True, exist_ok=True)
    report.write_text(json.dumps({"version": VERSION, "previous_version": previous_version, "checks": checks,
                                 "publisher_exercised": False}, ensure_ascii=False, indent=2), encoding="utf-8")
    assert directory.resolve().parent == temp_root
    shutil.rmtree(directory)
    print(json.dumps(checks))


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("executable", type=Path)
    parser.add_argument("previous_executable", type=Path)
    parser.add_argument("report", type=Path)
    parser.add_argument("--previous-version", default="0.4.7")
    args = parser.parse_args()
    main(args.executable.resolve(), args.previous_executable.resolve(), args.report.resolve(), args.previous_version)
