"""Verify permanent removal using fictional files beneath output/tests."""

import base64
import json
from pathlib import Path
import re
import shutil
import tempfile
import threading
import unittest
from unittest.mock import patch
from urllib.error import HTTPError
from urllib.request import Request, urlopen
from uuid import uuid4

from server import WorkbenchServer
from workbench.errors import DomainError
from workbench.media import Media
from workbench.store import Store


PNG = base64.b64decode("iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mNk+A8AAQUBAScY42YAAAAASUVORK5CYII=")


class ForbiddenCredentials:
    def get(self, target):
        raise AssertionError("deletion fixtures cannot read credentials")

    def put(self, target, value):
        raise AssertionError("deletion fixtures cannot write credentials")


class FixtureBrowsers:
    def __init__(self, directory):
        self.directory = directory / "profiles"
        self.lock = threading.RLock()
        self.live = set()
        self.fail_discard = False

    def is_running(self, identifier):
        return identifier in self.live

    def close(self, identifier):
        self.live.discard(identifier)
        return True

    def discard_profile(self, identifier):
        target = self.directory / identifier
        if (not re.fullmatch(r"[a-f0-9]{32}", identifier) or target.is_symlink()
                or target.resolve().parent != self.directory.resolve() or self.is_running(identifier)):
            raise ValueError("fixture profile target is invalid")
        if self.fail_discard:
            raise OSError("fixture directory is busy")
        if target.exists():
            shutil.rmtree(target)


class PermanentDeletionTests(unittest.TestCase):
    def setUp(self):
        root = Path(__file__).resolve().parents[1]
        test_root = root / "output" / "tests"
        test_root.mkdir(parents=True, exist_ok=True)
        self.temp = tempfile.TemporaryDirectory(dir=test_root)
        self.directory = Path(self.temp.name)
        self.store = Store(self.directory, credentials=ForbiddenCredentials())
        self.media = Media(self.directory, root / "web")
        self.browsers = FixtureBrowsers(self.directory)
        self.account = self.store.add_account({"name": "虚构删除账号", "handle": "deletion_fixture_1187"})
        self.asset = self.asset_file("虚构素材.png")

    def tearDown(self):
        self.temp.cleanup()

    def asset_file(self, name):
        asset = self.media.save(name, PNG)
        self.store.register_assets([asset])
        return asset

    def work(self, asset=None):
        return self.store.create_work({"title": "虚构删除作品", "account_id": self.account,
                                       "asset_ids": [(asset or self.asset)["id"]], "tags": ["测试"]})

    def plan(self, work):
        return self.store.create_plan({"work_id": work["id"], "expected_revision": work["revision"],
                                       "idempotency_key": uuid4().hex})

    def receipt(self, plan):
        return self.store.save_receipt({"task_id": plan["id"], "status": "submitted",
                                       "submitted_at": "2026-11-10T10:00:00+08:00", "note": "虚构平台提交成功"})

    def recycle(self, resource, item_id):
        tables = {"accounts": "accounts", "works": "drafts", "publication-plans": "tasks", "receipts": "receipts"}
        revision = "control_revision" if resource == "publication-plans" else "revision"
        with self.store.connect() as db:
            expected = db.execute(f"SELECT {revision} FROM {tables[resource]} WHERE id=?", (item_id,)).fetchone()[0]
        return self.store.recycle(resource, item_id, {"expected_revision": expected})

    def preview(self, resource, item_id):
        return self.store.deletions.preview(resource, item_id, browsers=self.browsers)

    def command(self, preview):
        return {"confirmed": True, "expected_revision": preview["expected_revision"],
                "preview_token": preview["preview_token"], "idempotency_key": uuid4().hex}

    def purge(self, resource, item_id):
        preview = self.preview(resource, item_id)
        self.assertTrue(preview["can_delete"], preview["blockers"])
        return self.store.deletions.purge(resource, item_id, self.command(preview), browsers=self.browsers)

    def test_recycle_confirmation_revision_and_preview_are_enforced(self):
        work = self.work()
        with self.assertRaises(DomainError) as error:
            self.preview("works", work["id"])
        self.assertEqual(error.exception.code, "not_recycled")
        self.recycle("works", work["id"])
        preview = self.preview("works", work["id"])
        command = self.command(preview)
        for invalid in ({"confirmed": False}, {"expected_revision": True}, {"preview_token": uuid4().hex}, {"preview_token": []}):
            with self.assertRaises(DomainError):
                self.store.deletions.purge("works", work["id"], {**command, **invalid}, browsers=self.browsers)
        self.assertEqual(len(self.store.state()["trash"]["drafts"]), 1)
        self.assertTrue((self.media.directory / self.asset["file"]).exists())

    def test_work_disappears_after_restart_and_only_owned_copy_is_removed(self):
        source = self.directory / "用户原始素材.png"
        source.write_bytes(PNG)
        work = self.work()
        with self.store.write() as db:
            row = db.execute("SELECT content FROM drafts WHERE id=?", (work["id"],)).fetchone()
            content = json.loads(row[0])
            content["source_path"] = str(source)
            db.execute("UPDATE drafts SET content=? WHERE id=?", (json.dumps(content), work["id"]))
        self.recycle("works", work["id"])
        preview = self.preview("works", work["id"])
        self.assertEqual(preview["effects"]["remove_files"], 1)
        self.assertEqual(preview["effects"]["remove_bytes"], len(PNG))
        command = self.command(preview)
        result = self.store.deletions.purge("works", work["id"], command, browsers=self.browsers)
        self.assertEqual(result["cleanup_pending"], 0)
        restarted = Store(self.directory, credentials=ForbiddenCredentials())
        self.assertEqual(restarted.state()["trash"]["drafts"], [])
        self.assertEqual(restarted.state()["drafts"], [])
        replay = restarted.deletions.purge("works", work["id"], command, browsers=self.browsers)
        self.assertEqual(replay["deletion_id"], result["deletion_id"])
        self.assertFalse((self.media.directory / self.asset["file"]).exists())
        self.assertEqual(source.read_bytes(), PNG)
        with restarted.connect() as db:
            self.assertEqual(db.execute("SELECT COUNT(*) FROM media_assets").fetchone()[0], 0)
            self.assertEqual(db.execute("SELECT COUNT(*) FROM deletion_cleanup").fetchone()[0], 1)

    def test_shared_media_and_published_snapshots_are_retained(self):
        first, second = self.work(), self.work()
        plan = self.plan(first)
        receipt = self.receipt(plan)
        self.recycle("works", first["id"])
        preview = self.preview("works", first["id"])
        self.assertEqual(preview["effects"]["remove_files"], 0)
        self.assertEqual(preview["effects"]["retained_receipts"], 1)
        self.purge("works", first["id"])
        self.assertTrue((self.media.directory / self.asset["file"]).exists())
        self.recycle("works", second["id"])
        self.purge("works", second["id"])
        self.assertTrue((self.media.directory / self.asset["file"]).exists())
        self.recycle("publication-plans", plan["id"])
        self.purge("publication-plans", plan["id"])
        saved = self.store.receipt_by_task(plan["id"])["content"]
        self.assertEqual(saved["snapshot"]["title"], "虚构删除作品")
        self.store.update_receipt(receipt["id"], {"expected_revision": 1, "note": "历史仍可编辑"})
        export = self.media.export_receipts(self.store.state(), [receipt["id"]], allow_missing=True)
        self.assertTrue(export)
        self.assertTrue((self.media.directory / self.asset["file"]).exists())

    def test_receipt_deletion_cleans_its_screenshots_and_pending_jobs(self):
        work = self.work()
        receipt = self.receipt(self.plan(work))
        screenshot = self.asset_file("虚构截图.png")
        self.store.receipt_attachments(receipt["id"], {"expected_attachments_revision": 1}, added=[screenshot])
        self.store.update_receipt(receipt["id"], {"expected_revision": 1, "note": "会留下附件历史"})
        self.store.captures.schedule(receipt["id"])
        self.recycle("receipts", receipt["id"])
        preview = self.preview("receipts", receipt["id"])
        self.assertEqual(preview["effects"]["remove_files"], 1)
        self.purge("receipts", receipt["id"])
        self.assertFalse((self.media.directory / screenshot["file"]).exists())
        self.assertTrue((self.media.directory / self.asset["file"]).exists())
        with self.store.connect() as db:
            for table in ("receipt_capture_jobs", "collection_outbox"):
                self.assertIsNone(db.execute(f"SELECT 1 FROM {table} WHERE receipt_id=?", (receipt["id"],)).fetchone())
            self.assertIsNone(db.execute("SELECT 1 FROM changes WHERE entity='receipt' AND entity_id=?", (receipt["id"],)).fetchone())

    def test_account_deletes_login_environment_and_detaches_drafts_retaining_history(self):
        work = self.work()
        historical = self.plan(work)
        receipt = self.receipt(historical)
        waiting = self.plan(self.work())
        profile = self.browsers.directory / self.account
        profile.mkdir(parents=True)
        (profile / "fictional-environment.txt").write_text("fictional test environment")
        with self.store.write() as db:
            db.execute("INSERT INTO account_login_sessions(id,state,channel,result,created_at,updated_at) VALUES(?,'saved','chrome','{}','fixture','fixture')", (self.account,))
        self.store.captures.schedule(receipt["id"])
        self.recycle("accounts", self.account)
        preview = self.preview("accounts", self.account)
        self.assertEqual(preview["account_handle"], "deletion_fixture_1187")
        self.assertEqual(preview["effects"]["cancel_plans"], 1)
        self.assertEqual(preview["effects"]["detach_works"], 2)
        self.assertEqual(preview["effects"]["retained_receipts"], 1)
        self.purge("accounts", self.account)
        state = Store(self.directory, credentials=ForbiddenCredentials()).state()
        self.assertEqual(state["accounts"] + state["trash"]["accounts"], [])
        self.assertFalse(profile.exists())
        self.assertTrue(all(work["account_id"] is None for work in state["drafts"]))
        self.assertEqual(next(task for task in state["tasks"] if task["id"] == waiting["id"])["status"], "cancelled")
        self.assertEqual(state["receipts"][0]["account_name"], "虚构删除账号")
        self.assertEqual(state["captures"][0]["state"], "needs_attention")
        with self.store.connect() as db:
            identity = self.store.integration.identity(db, self.account)
            self.assertEqual(identity["handle"], "deletion_fixture_1187")
            self.assertEqual(db.execute("SELECT state FROM account_login_sessions WHERE id=?", (self.account,)).fetchone()[0], "removed")
        with self.assertRaises(DomainError):
            self.store.complete_account_login(self.account, {"handle": "deletion_fixture_1187", "sec_uid": "", "nickname": "晚到结果"})
        replacement = self.store.add_account({"name": "重新添加虚构账号", "handle": "deletion_fixture_1187"})
        self.assertNotEqual(replacement, self.account)

    def test_unknown_submission_and_running_capture_offer_processing_targets(self):
        work = self.work()
        plan = self.plan(work)
        self.recycle("accounts", self.account)
        # Model an older workspace that already recycled this account.
        with self.store.write() as db:
            db.execute("UPDATE tasks SET status='unknown' WHERE id=?", (plan["id"],))
        preview = self.preview("accounts", self.account)
        self.assertFalse(preview["can_delete"])
        self.assertEqual(preview["blockers"][0]["target_id"], plan["id"])
        with self.assertRaises(DomainError) as error:
            self.store.deletions.purge("accounts", self.account, self.command(preview), browsers=self.browsers)
        self.assertEqual(error.exception.code, "purge_blocked")
        with self.store.write() as db:
            db.execute("UPDATE tasks SET status='recorded' WHERE id=?", (plan["id"],))
        receipt = self.receipt(plan)
        with self.store.write() as db:
            db.execute("INSERT INTO receipt_capture_jobs(receipt_id,account_id,state,updated_at) VALUES(?,?,'running','fixture')", (receipt["id"], self.account))
        preview = self.preview("accounts", self.account)
        self.assertEqual(preview["blockers"][0]["target_resource"], "receipts")
        self.assertEqual(preview["blockers"][0]["target_id"], receipt["id"])

    def test_open_browser_requires_explicit_close_and_preview_refresh(self):
        self.recycle("accounts", self.account)
        self.browsers.live.add(self.account)
        preview = self.preview("accounts", self.account)
        self.assertEqual(preview["blockers"][0]["code"], "browser_open")
        self.assertTrue(self.store.deletions.close_browser(self.account, self.browsers)["closed"])
        with self.assertRaises(DomainError) as error:
            self.store.deletions.purge("accounts", self.account, self.command(preview), browsers=self.browsers)
        self.assertEqual(error.exception.code, "purge_preview_changed")
        self.purge("accounts", self.account)

    def test_changed_related_data_invalidates_preview(self):
        self.work()
        self.recycle("accounts", self.account)
        preview = self.preview("accounts", self.account)
        with self.store.write() as db:
            db.execute("UPDATE drafts SET revision=revision+1")
        with self.assertRaises(DomainError) as error:
            self.store.deletions.purge("accounts", self.account, self.command(preview), browsers=self.browsers)
        self.assertEqual(error.exception.code, "purge_preview_changed")

    def test_receipt_and_plan_cannot_disappear_during_active_execution_or_capture(self):
        plan = self.plan(self.work())
        receipt = self.receipt(plan)
        self.recycle("receipts", receipt["id"])
        self.recycle("publication-plans", plan["id"])
        with self.store.write() as db:
            db.execute("UPDATE tasks SET status='submitting' WHERE id=?", (plan["id"],))
        blocked = self.preview("receipts", receipt["id"])
        self.assertEqual(blocked["blockers"][0]["target_id"], plan["id"])
        with self.store.write() as db:
            db.execute("UPDATE tasks SET status='recorded' WHERE id=?", (plan["id"],))
            db.execute("INSERT INTO receipt_capture_jobs(receipt_id,account_id,state,updated_at) VALUES(?,?,'running','fixture')", (receipt["id"], self.account))
        for resource, identifier in (("receipts", receipt["id"]), ("publication-plans", plan["id"])):
            blocked = self.preview(resource, identifier)
            self.assertEqual(blocked["blockers"][0]["code"], "capture_running")
            self.assertEqual(blocked["blockers"][0]["target_id"], receipt["id"])

    def test_receipt_waits_for_collection_and_completed_replay_remains_available(self):
        receipt = self.receipt(self.plan(self.work()))
        self.recycle("receipts", receipt["id"])
        preview = self.preview("receipts", receipt["id"])
        command = self.command(preview)
        with self.store.write() as db:
            db.execute("UPDATE collection_outbox SET state='running' WHERE receipt_id=?", (receipt["id"],))
        blocked = self.preview("receipts", receipt["id"])
        self.assertEqual(blocked["blockers"][0]["code"], "collection_running")
        with self.assertRaises(DomainError) as error:
            self.store.deletions.purge("receipts", receipt["id"], command, browsers=self.browsers)
        self.assertEqual(error.exception.code, "purge_blocked")
        with self.store.write() as db:
            db.execute("UPDATE collection_outbox SET state='checked' WHERE receipt_id=?", (receipt["id"],))
        result = self.store.deletions.purge("receipts", receipt["id"], command, browsers=self.browsers)
        with self.store.integration.lock:
            replay = self.store.deletions.purge("receipts", receipt["id"], command, browsers=self.browsers)
        self.assertEqual(result["deletion_id"], replay["deletion_id"])

    def test_failed_media_cleanup_persists_and_recovers_after_restart(self):
        work = self.work()
        self.recycle("works", work["id"])
        with patch.object(Path, "unlink", side_effect=PermissionError("fixture file busy")):
            result = self.purge("works", work["id"])
        self.assertEqual(result["cleanup_pending"], 1)
        self.assertEqual(self.store.state()["drafts"] + self.store.state()["trash"]["drafts"], [])
        pending = self.store.state()["deletions"]
        self.assertEqual(len(pending), 1)
        self.assertNotIn(str(self.directory), pending[0]["error"])
        restarted = Store(self.directory, credentials=ForbiddenCredentials())
        restarted.deletions.retry(result["deletion_id"], browsers=self.browsers)
        self.assertEqual(restarted.state()["deletions"], [])
        self.assertFalse((self.media.directory / self.asset["file"]).exists())

    def test_failed_profile_cleanup_does_not_resurrect_account(self):
        profile = self.browsers.directory / self.account
        profile.mkdir(parents=True)
        (profile / "fictional-environment.txt").write_text("fixture")
        self.recycle("accounts", self.account)
        self.browsers.fail_discard = True
        result = self.purge("accounts", self.account)
        self.assertEqual(result["cleanup_pending"], 1)
        restarted = Store(self.directory, credentials=ForbiddenCredentials())
        self.assertEqual(restarted.state()["accounts"] + restarted.state()["trash"]["accounts"], [])
        self.browsers.fail_discard = False
        restarted.deletions.retry(result["deletion_id"], browsers=self.browsers)
        self.assertFalse(profile.exists())
        self.assertEqual(restarted.state()["deletions"], [])

    def test_referenced_media_becomes_retained_during_cleanup_retry(self):
        work = self.work()
        self.recycle("works", work["id"])
        with patch.object(Path, "unlink", side_effect=PermissionError("fixture file busy")):
            result = self.purge("works", work["id"])
        self.store.register_assets([self.asset])
        self.work()
        self.store.deletions.retry(result["deletion_id"], browsers=self.browsers)
        self.assertEqual(self.store.state()["deletions"], [])
        self.assertTrue((self.media.directory / self.asset["file"]).exists())

    def test_media_reparse_points_are_preserved_for_manual_path_repair(self):
        work = self.work()
        self.recycle("works", work["id"])
        original_check = Path.is_junction

        def fixture_junction(path):
            return path == self.media.directory or original_check(path)

        with patch.object(Path, "is_junction", fixture_junction), patch.object(Path, "unlink") as unlink:
            result = self.purge("works", work["id"])
            unlink.assert_not_called()
        self.assertEqual(result["cleanup_pending"], 1)
        self.assertTrue((self.media.directory / self.asset["file"]).exists())
        self.store.deletions.retry(result["deletion_id"], browsers=self.browsers)
        self.assertEqual(self.store.state()["deletions"], [])

    def test_cleanup_identifier_validation_does_not_change_files(self):
        for invalid in ([], {}, "../outside", 1):
            with self.assertRaises(DomainError):
                self.store.deletions.retry(invalid, browsers=self.browsers)
        self.assertTrue((self.media.directory / self.asset["file"]).exists())


class PermanentDeletionHTTPTests(unittest.TestCase):
    def test_preview_purge_and_cleanup_routes_use_the_shipped_server(self):
        root = Path(__file__).resolve().parents[1] / "output" / "tests"
        root.mkdir(parents=True, exist_ok=True)
        with tempfile.TemporaryDirectory(dir=root) as directory:
            server = WorkbenchServer(("127.0.0.1", 0), Path(directory), credentials=ForbiddenCredentials(), start_workers=False)
            thread = threading.Thread(target=server.serve_forever, daemon=True)
            thread.start()
            try:
                account = server.store.add_account({"name": "虚构接口账号"})
                server.store.recycle("accounts", account, {"expected_revision": 1})

                def post(path, payload):
                    request = Request(f"http://127.0.0.1:{server.server_port}" + path, json.dumps(payload).encode(),
                                      {"Content-Type": "application/json", "X-Workspace-Token": server.workspace_token}, method="POST")
                    try:
                        response = urlopen(request, timeout=5)
                    except HTTPError as exc:
                        response = exc
                    with response:
                        data = json.loads(response.read())
                        self.assertEqual(response.status, 200, data)
                        return data

                preview = post(f"/api/v2/accounts/{account}/purge-preview", {})
                self.assertTrue(preview["can_delete"])
                self.assertTrue(post(f"/api/v2/accounts/{account}/close-browser", {})["closed"])
                result = post(f"/api/v2/accounts/{account}/purge", {"confirmed": True,
                              "expected_revision": preview["expected_revision"], "preview_token": preview["preview_token"],
                              "idempotency_key": uuid4().hex})
                self.assertTrue(result["purged"])
                self.assertEqual(post("/api/v2/purge-cleanup/retry", {"deletion_id": result["deletion_id"]})["checked"], 0)
                self.assertEqual(server.store.state()["trash"]["accounts"], [])
            finally:
                server.shutdown()
                server.server_close()
                thread.join(timeout=5)


if __name__ == "__main__":
    unittest.main()
