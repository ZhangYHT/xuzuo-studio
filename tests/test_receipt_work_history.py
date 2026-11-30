"""Receipt work associations survive plan deletion through generated-data APIs."""

from http.client import HTTPConnection
import json
from pathlib import Path
import sqlite3
import tempfile
import threading
import unittest
import io
import zipfile
from uuid import uuid4

from server import WorkbenchServer
from workbench.errors import DomainError
from workbench.media import Media
from workbench.store import Store, now


class NoCredentials:
    def get(self, *_args):
        raise AssertionError("Receipt history fixtures must not access credentials")

    put = get


class ReceiptWorkHistoryTests(unittest.TestCase):
    def setUp(self):
        parent = Path(__file__).resolve().parents[1] / "output/tests"
        parent.mkdir(parents=True, exist_ok=True)
        temporary = tempfile.TemporaryDirectory(prefix="receipt-work-history-", dir=parent)
        self.addCleanup(temporary.cleanup)
        self.directory = Path(temporary.name)
        self.store = Store(self.directory, credentials=NoCredentials())
        self.store.configure_execution({"post_delay_min_seconds": 0, "post_delay_max_seconds": 0})
        self.account = self.store.add_account({"name": "Generated history account", "handle": "generated_receipt_work"})
        self.asset = {"id": "a" * 32, "file": "a" * 32 + ".png", "name": "Generated image.png", "mime": "image/png"}
        self.store.register_assets([self.asset])
        (self.directory / "media").mkdir(exist_ok=True)
        (self.directory / "media" / self.asset["file"]).write_bytes(b"generated fixture image")
        self.work = self.store.create_work({"title": "History fixture", "account_id": self.account,
                                           "asset_ids": [self.asset["id"]], "category_path": ["Original folder"]})

    def plan(self):
        return self.store.create_plan({"work_id": self.work["id"], "expected_revision": self.work["revision"],
                                       "idempotency_key": uuid4().hex})

    def manual(self):
        plan = self.plan()
        receipt = self.store.save_receipt({"task_id": plan["id"], "submitted_at": now()})
        return plan, receipt

    def item(self, resource, identifier):
        state = self.store.state()
        return next(item for item in state[resource] + state["trash"][resource] if item["id"] == identifier)

    def organize(self, operation, **fields):
        return self.store.library.command({"operation": operation, "expected_revision": self.store.state()["library"]["revision"],
                                           "idempotency_key": uuid4().hex, **fields})

    def move_work(self, name):
        folder = self.organize("create_folder", name=name, parent_id=None)["id"]
        self.organize("move_works", ids=[self.work["id"]], parent_id=folder)
        return folder

    def purge(self, resource, identifier):
        key = {"works": "drafts", "publication-plans": "tasks", "accounts": "accounts"}[resource]
        current = self.item(key, identifier)
        revision = "control_revision" if resource == "publication-plans" else "revision"
        self.store.recycle(resource, identifier, {"expected_revision": current[revision]})
        preview = self.store.deletions.preview(resource, identifier)
        self.assertTrue(preview["can_delete"], preview["blockers"])
        return self.store.deletions.purge(resource, identifier, {
            "confirmed": True, "expected_revision": preview["expected_revision"],
            "preview_token": preview["preview_token"], "idempotency_key": uuid4().hex})

    def stored_receipt(self, identifier):
        with self.store.connect() as db:
            return dict(db.execute("SELECT * FROM receipts WHERE id=?", (identifier,)).fetchone())

    def queued_image_capture(self):
        plan_id = self.plan()["id"]
        receipt_id = self.store.save_receipt({"task_id": plan_id, "submitted_at": now(),
            "url": "https://www.douyin.com/note/1234567890123456789"})["id"]
        self.store.captures.schedule(receipt_id)
        return plan_id, receipt_id

    def test_queued_capture_waits_for_both_sources_to_be_restored_and_skips_purged_sources(self):
        plan_id, receipt_id = self.queued_image_capture()
        with self.store.write() as db:
            db.execute("UPDATE receipts SET work_id=NULL WHERE id=?", (receipt_id,))
        work_id = self.work["id"]
        self.store.recycle("works", work_id, {"expected_revision": self.work["revision"]})
        self.store.recycle("publication-plans", plan_id, {"expected_revision": self.item("tasks", plan_id)["control_revision"]})
        self.assertIsNone(self.store.captures.claim())
        self.store.recycle("publication-plans", plan_id,
            {"expected_revision": self.item("tasks", plan_id)["control_revision"]}, restore=True)
        self.assertIsNone(self.store.captures.claim())
        self.purge("publication-plans", plan_id)
        self.assertIsNone(self.store.captures.claim())
        self.store.recycle("works", work_id, {"expected_revision": self.item("drafts", work_id)["revision"]}, restore=True)
        job = self.store.captures.claim()
        self.assertEqual((job["receipt_id"], job["attempts"]), (receipt_id, 1))
        self.store.captures.complete(job, self.asset, now())
        self.purge("works", work_id)
        self.store.captures.schedule(receipt_id)
        self.assertEqual(self.store.captures.claim()["receipt_id"], receipt_id)

    def test_late_running_capture_defers_until_its_recycled_source_is_restored(self):
        for table, outcome in (("tasks", "complete"), ("drafts", "complete"), ("tasks", "fail"), ("drafts", "fail")):
            with self.subTest(table=table, outcome=outcome):
                self.work["revision"] = self.item("drafts", self.work["id"])["revision"]
                plan_id, receipt_id = self.queued_image_capture()
                job = self.store.captures.claim()
                self.assertEqual(job["receipt_id"], receipt_id)
                resource, item_id, version = (("publication-plans", plan_id, "control_revision") if table == "tasks"
                                              else ("works", self.work["id"], "revision"))
                before = self.item(table, item_id)[version]
                with self.assertRaises(DomainError):
                    self.store.recycle(resource, item_id, {"expected_revision": before})
                # A legacy writer could recycle after claim. Recheck under the completion transaction.
                with self.store.write() as db:
                    db.execute(f"UPDATE {table} SET trashed_at=?,{version}={version}+1 WHERE id=?", (now(), item_id))
                if outcome == "complete":
                    with self.assertRaises(DomainError) as rejected:
                        self.store.captures.complete(job, self.asset, now())
                    self.assertEqual(rejected.exception.code, "capture_source_recycled")
                else:
                    self.store.captures.fail(job, "generated late result", terminal=True)
                self.assertIsNone(self.store.captures.claim())
                self.assertFalse(self.item("receipts", receipt_id)["screenshots"])
                self.store.recycle(resource, item_id, {"expected_revision": before + 1}, restore=True)
                resumed = self.store.captures.claim()
                self.assertEqual((resumed["receipt_id"], resumed["attempts"]), (receipt_id, 1))
                self.assertNotEqual(resumed["lease_id"], job["lease_id"])
                with self.assertRaises(DomainError) as stale:
                    self.store.captures.complete(job, self.asset, now())
                self.assertEqual(stale.exception.code, "capture_stale")
                self.store.captures.complete(resumed, self.asset, now())
                self.assertEqual(len(self.item("receipts", receipt_id)["screenshots"]), 1)

    def test_cancelled_plan_rejects_receipt_and_collection_notification_even_from_a_stale_form(self):
        plan_id = self.plan()["id"]
        payload = {"task_id": plan_id, "submitted_at": now(), "idempotency_key": uuid4().hex}
        self.store.task_action(plan_id, "cancel", {"expected_revision": self.item("tasks", plan_id)["control_revision"]})
        for recycled in (False, True):
            if recycled:
                self.store.recycle("publication-plans", plan_id, {"expected_revision": self.item("tasks", plan_id)["control_revision"]})
            with self.assertRaises(DomainError) as error:
                self.store.save_receipt(payload)
            self.assertEqual(error.exception.status, 409)
            self.assertEqual(self.item("tasks", plan_id)["status"], "cancelled")
            with self.store.connect() as db:
                self.assertEqual(db.execute("SELECT count(*) FROM receipts").fetchone()[0], 0)
                self.assertEqual(db.execute("SELECT count(*) FROM collection_outbox").fetchone()[0], 0)

    def test_cancelled_plan_historical_receipt_is_readable_and_rejects_stale_writes(self):
        plan, receipt = self.manual()
        with self.store.write() as db:
            db.execute("UPDATE tasks SET status='cancelled' WHERE id=?", (plan["id"],))
        saved = self.stored_receipt(receipt["id"])
        with self.assertRaises(DomainError):
            self.store.update_receipt(receipt["id"], {"expected_revision": 1, "note": "late edit"})
        with self.assertRaises(DomainError):
            self.store.receipt_attachments(receipt["id"], {"expected_attachments_revision": 1, "asset_ids": []})
        with self.assertRaises(DomainError):
            self.store.captures.schedule(receipt["id"])
        self.assertEqual(self.store.receipt_by_task(plan["id"])["id"], receipt["id"])
        self.assertEqual(self.stored_receipt(receipt["id"]), saved)

    def test_cancelled_history_remains_readonly_after_plan_purge_restart_and_receipt_restore(self):
        plan, receipt = self.manual()
        receipt_id = receipt["id"]
        # This is a legacy combination. Current entry points prevent creating it.
        with self.store.write() as db:
            db.execute("UPDATE tasks SET status='cancelled' WHERE id=?", (plan["id"],))
        self.store.recycle("receipts", receipt_id, {"expected_revision": 1})
        self.purge("publication-plans", plan["id"])
        self.store = Store(self.directory, credentials=NoCredentials())
        self.store.recycle("receipts", receipt_id, {"expected_revision": 2}, restore=True)
        history = self.item("receipts", receipt_id)
        self.assertTrue(history["plan_cancelled"])
        self.assertNotIn("edit", history["allowed_actions"])
        saved = self.stored_receipt(receipt_id)
        for operation in (lambda: self.store.update_receipt(receipt_id, {"expected_revision": 3, "note": "late edit"}),
                          lambda: self.store.receipt_attachments(receipt_id, {"expected_attachments_revision": 1, "asset_ids": []}),
                          lambda: self.store.captures.schedule(receipt_id)):
            with self.assertRaises(DomainError) as rejected:
                operation()
            self.assertEqual(rejected.exception.code, "state_conflict")
        self.assertEqual(self.stored_receipt(receipt_id), saved)

    def test_capture_jobs_cannot_write_cancelled_history_while_recorded_history_still_accepts_evidence(self):
        for stage in ("queued before purge", "running at completion", "running at failure", "recorded after purge"):
            with self.subTest(stage=stage):
                plan = self.plan()
                receipt_id = self.store.save_receipt({"task_id": plan["id"], "submitted_at": now(),
                    "url": "https://www.douyin.com/note/1234567890123456789"})["id"]
                self.store.captures.schedule(receipt_id)
                running = stage.startswith("running")
                job = self.store.captures.claim() if running else None
                if stage != "recorded after purge":
                    with self.store.write() as db:
                        db.execute("UPDATE tasks SET status='cancelled' WHERE id=?", (plan["id"],))
                if running:
                    self.assertEqual(job["receipt_id"], receipt_id)
                    if stage.endswith("completion"):
                        with self.assertRaises(DomainError) as stopped:
                            self.store.captures.complete(job, self.asset, now())
                        self.assertEqual(stopped.exception.code, "state_conflict")
                    else:
                        self.store.captures.fail(job, "generated failure")
                self.purge("publication-plans", plan["id"])
                if stage == "recorded after purge":
                    self.assertFalse(self.item("receipts", receipt_id)["plan_cancelled"])
                    self.store.update_receipt(receipt_id, {"expected_revision": 1, "note": "补记"})
                    self.store.captures.schedule(receipt_id)
                    job = self.store.captures.claim()
                    self.assertEqual(job["receipt_id"], receipt_id)
                    self.store.captures.complete(job, self.asset, now())
                    self.assertEqual(len(self.item("receipts", receipt_id)["screenshots"]), 1)
                else:
                    self.assertIsNone(self.store.captures.claim())
                    self.assertFalse(self.item("receipts", receipt_id).get("screenshots"))
                    state = next(row for row in self.store.state()["captures"] if row["receipt_id"] == receipt_id)
                    self.assertEqual((state["state"], state["error_code"], state["lease_id"]),
                                     ("needs_attention", "state_conflict", None))

    def test_manual_receipt_keeps_live_work_classification_after_plan_purge_and_restart(self):
        plan, receipt = self.manual()
        snapshot = self.item("receipts", receipt["id"])["snapshot"]
        self.move_work("Current folder")
        self.assertEqual(self.item("receipts", receipt["id"])["category_path"], ["Current folder"])
        self.purge("publication-plans", plan["id"])
        self.store = Store(self.directory, credentials=NoCredentials())
        kept = self.item("receipts", receipt["id"])
        self.assertEqual(kept["work_id"], self.work["id"])
        self.assertEqual(kept["category_path"], ["Current folder"])
        self.assertEqual(kept["snapshot"], snapshot)
        self.move_work("Moved again")
        self.assertEqual(self.item("receipts", receipt["id"])["category_path"], ["Moved again"])

    def test_export_from_store_preserves_origin_of_legacy_receipt_time(self):
        _, receipt = self.manual()
        content = json.loads(self.stored_receipt(receipt["id"])["content"])
        del content["submitted_at"]
        with self.store.write() as db:
            db.execute("UPDATE receipts SET content=? WHERE id=?", (json.dumps(content), receipt["id"]))
        media = Media(self.directory, Path(__file__).resolve().parents[1] / "web")
        exported = media.export_receipts(self.store.state(), [receipt["id"]])
        with zipfile.ZipFile(io.BytesIO(exported)) as archive:
            record, = json.loads(archive.read("记录.json"))
        self.assertEqual(record["submitted_at"], content["published_at"])
        self.assertEqual(record["submitted_at_source"], "published_at")

    def test_platform_receipt_persists_the_work_without_rewriting_the_frozen_snapshot(self):
        plan = self.plan()
        self.store.start_plan(plan["id"], {"expected_revision": 1})
        attempt = self.store.claim_execution()
        self.store.advance_execution(plan["id"], attempt["attempt_id"], "submitting")
        receipt = self.store.complete_execution(plan["id"], attempt["attempt_id"], {
            "evidence": {"kind": "success_toast", "text": "发布成功", "observed_at": now()}})
        snapshot = self.item("receipts", receipt["id"])["snapshot"]
        self.move_work("Platform result folder")
        self.purge("publication-plans", plan["id"])
        kept = self.item("receipts", receipt["id"])
        self.assertEqual(kept["work_id"], self.work["id"])
        self.assertEqual(kept["category_path"], ["Platform result folder"])
        self.assertEqual(kept["snapshot"], snapshot)
        self.assertEqual(self.stored_receipt(receipt["id"]).get("work_id"), self.work["id"])

    def test_legacy_schema_backfills_only_the_existing_task_relation(self):
        plan, receipt = self.manual()
        self.move_work("Legacy current folder")
        before = self.stored_receipt(receipt["id"])
        with self.store.write() as db:
            columns = {row["name"] for row in db.execute("PRAGMA table_info(receipts)")}
            if "work_id" in columns:
                db.execute("DROP INDEX IF EXISTS receipt_history_by_work")
                db.execute("ALTER TABLE receipts DROP COLUMN work_id")
        self.store = Store(self.directory, credentials=NoCredentials())
        migrated = self.stored_receipt(receipt["id"])
        self.assertEqual(migrated.get("work_id"), self.work["id"])
        for field in ("content", "created_at", "revision", "attachments_revision", "trashed_at"):
            self.assertEqual(migrated[field], before[field])
        self.purge("publication-plans", plan["id"])
        self.assertEqual(self.item("receipts", receipt["id"])["category_path"], ["Legacy current folder"])

    def test_deleting_a_plan_preserves_a_legacy_null_relation_in_the_same_transaction(self):
        plan, receipt = self.manual()
        with self.store.write() as db:
            db.execute("UPDATE receipts SET work_id=NULL,content=json_remove(content,'$.account_id') WHERE id=?", (receipt["id"],))
        self.move_work("Legacy null relation")
        self.purge("publication-plans", plan["id"])
        kept = self.item("receipts", receipt["id"])
        self.assertEqual(kept["work_id"], self.work["id"])
        self.assertEqual(kept["account_id"], self.account)
        self.assertEqual(kept["category_path"], ["Legacy null relation"])

    def test_legacy_receipt_with_already_deleted_plan_does_not_guess_from_shared_media(self):
        plan, receipt = self.manual()
        self.purge("publication-plans", plan["id"])
        self.store.copy_work(self.work["id"])
        with self.store.write() as db:
            columns = {row["name"] for row in db.execute("PRAGMA table_info(receipts)")}
            if "work_id" in columns:
                db.execute("DROP INDEX IF EXISTS receipt_history_by_work")
                db.execute("ALTER TABLE receipts DROP COLUMN work_id")
        self.store = Store(self.directory, credentials=NoCredentials())
        kept = self.item("receipts", receipt["id"])
        self.assertIsNone(kept["work_id"])
        self.assertEqual(kept["category_path"], ["Original folder"])

    def test_work_purge_keeps_the_receipt_origin_and_media_after_its_plan_is_gone(self):
        plan, receipt = self.manual()
        original = self.item("receipts", receipt["id"])
        origin_folder = original["snapshot"]["library_origin"]["folder_id"]
        self.move_work("Last live folder")
        self.purge("publication-plans", plan["id"])
        self.purge("works", self.work["id"])
        kept = self.item("receipts", receipt["id"])
        self.assertEqual(kept["work_id"], self.work["id"])
        self.assertEqual(kept["snapshot"], original["snapshot"])
        self.assertEqual(kept["category_path"], ["Original folder"])
        self.assertTrue((self.directory / "media" / self.asset["file"]).is_file())
        self.organize("rename_folder", id=origin_folder, name="Renamed historical folder")
        self.assertEqual(self.item("receipts", receipt["id"])["category_path"], ["Renamed historical folder"])
        self.organize("remove_folder", id=origin_folder)
        self.store = Store(self.directory, credentials=NoCredentials())
        self.assertEqual(self.item("receipts", receipt["id"])["category_path"], ["Original folder"])

    def test_recycled_receipt_restore_and_text_edit_keep_the_relation_without_a_plan(self):
        plan, receipt = self.manual()
        self.move_work("Receipt folder")
        self.purge("publication-plans", plan["id"])
        recycled = self.store.recycle("receipts", receipt["id"], {"expected_revision": 1})
        self.store.recycle("receipts", receipt["id"], {"expected_revision": recycled["revision"]}, restore=True)
        restored = self.item("receipts", receipt["id"])
        self.store.update_receipt(receipt["id"], {"expected_revision": restored["revision"],
                                                "note": "Historical receipt still editable", "work_id": "unrelated-work"})
        self.store = Store(self.directory, credentials=NoCredentials())
        kept = self.item("receipts", receipt["id"])
        self.assertEqual(kept["work_id"], self.work["id"])
        self.assertEqual(kept["category_path"], ["Receipt folder"])
        self.assertEqual(kept["note"], "Historical receipt still editable")

    def test_account_purge_retains_the_receipt_work_and_frozen_public_identity(self):
        plan, receipt = self.manual()
        original = self.item("receipts", receipt["id"])
        self.move_work("Account history folder")
        self.purge("publication-plans", plan["id"])
        self.purge("accounts", self.account)
        self.store = Store(self.directory, credentials=NoCredentials())
        kept = self.item("receipts", receipt["id"])
        self.assertEqual(kept["work_id"], self.work["id"])
        self.assertEqual(kept["category_path"], ["Account history folder"])
        self.assertEqual(kept["account_name"], original["account_name"])
        self.assertEqual(kept["snapshot"], original["snapshot"])
        self.assertIsNone(self.item("drafts", self.work["id"])["account_id"])

    def test_work_purge_preview_counts_the_receipt_after_its_plan_is_gone(self):
        plan, receipt = self.manual()
        self.purge("publication-plans", plan["id"])
        self.store.recycle("works", self.work["id"], {"expected_revision": 1})
        preview = self.store.deletions.preview("works", self.work["id"])
        self.assertTrue(preview["can_delete"])
        self.assertEqual(preview["effects"]["retained_receipts"], 1)
        self.assertEqual(self.item("receipts", receipt["id"])["work_id"], self.work["id"])

    def test_work_purge_still_blocks_a_running_receipt_capture_after_plan_purge(self):
        plan = self.plan()
        receipt = self.store.save_receipt({"task_id": plan["id"], "submitted_at": now(),
                                           "url": "https://www.douyin.com/note/7700000000000000001"})
        self.purge("publication-plans", plan["id"])
        self.store.captures.schedule(receipt["id"])
        job = self.store.captures.claim()
        self.assertIsNotNone(job)
        with self.assertRaises(DomainError) as busy:
            self.store.recycle("works", self.work["id"], {"expected_revision": 1})
        self.assertEqual(busy.exception.code, "capture_running")
        # A workspace produced by an older version might already contain this state.
        with self.store.write() as db:
            db.execute("UPDATE drafts SET trashed_at=? WHERE id=?", (now(), self.work["id"]))
        preview = self.store.deletions.preview("works", self.work["id"])
        self.assertFalse(preview["can_delete"])
        self.assertTrue(any(item["code"] == "capture_running" and item["target_id"] == receipt["id"]
                            for item in preview["blockers"]))

    def test_failed_plan_purge_rolls_back_the_legacy_relation_copy_and_allows_exact_retry(self):
        plan, receipt = self.manual()
        with self.store.write() as db:
            db.execute("UPDATE receipts SET work_id=NULL WHERE id=?", (receipt["id"],))
            db.execute("""CREATE TRIGGER generated_purge_failure BEFORE DELETE ON tasks
                BEGIN SELECT RAISE(ABORT,'generated purge failure'); END""")
        current = self.item("tasks", plan["id"])
        self.store.recycle("publication-plans", plan["id"], {"expected_revision": current["control_revision"]})
        preview = self.store.deletions.preview("publication-plans", plan["id"])
        command = {"confirmed": True, "expected_revision": preview["expected_revision"],
                   "preview_token": preview["preview_token"], "idempotency_key": uuid4().hex}
        with self.assertRaises(sqlite3.IntegrityError):
            self.store.deletions.purge("publication-plans", plan["id"], command)
        self.assertIsNone(self.stored_receipt(receipt["id"])["work_id"])
        self.assertTrue(self.item("tasks", plan["id"])["trashed_at"])
        with self.store.write() as db:
            self.assertIsNone(db.execute("SELECT 1 FROM requests WHERE key=?", (command["idempotency_key"],)).fetchone())
            db.execute("DROP TRIGGER generated_purge_failure")
        self.store.deletions.purge("publication-plans", plan["id"], command)
        self.assertEqual(self.item("receipts", receipt["id"])["work_id"], self.work["id"])

    def test_http_plan_purge_keeps_the_receipt_link_to_the_existing_work(self):
        server = WorkbenchServer(("127.0.0.1", 0), self.directory, credentials=NoCredentials(),
                                 publisher_factory=lambda _plan: None, start_workers=False)
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()

        def stop():
            server.shutdown()
            server.server_close()
            thread.join(5)

        self.addCleanup(stop)

        def request(path, data=None):
            connection = HTTPConnection("127.0.0.1", server.server_port, timeout=5)
            try:
                connection.request("GET" if data is None else "POST", path,
                                   None if data is None else json.dumps(data).encode("utf-8"),
                                   {"Content-Type": "application/json", "X-Workspace-Token": server.workspace_token})
                response = connection.getresponse()
                result = json.loads(response.read())
                self.assertEqual(response.status, 200, result)
                return result
            finally:
                connection.close()

        plan = request("/api/v2/publication-plans", {"work_id": self.work["id"], "expected_revision": 1,
                                                   "idempotency_key": uuid4().hex})
        receipt = request("/api/v2/receipts", {"task_id": plan["id"], "submitted_at": now()})
        self.move_work("HTTP current folder")
        current = request("/api/v2/publication-plans/" + plan["id"])
        path = "/api/v2/publication-plans/" + plan["id"]
        request(path + "/trash", {"expected_revision": current["control_revision"]})
        preview = request(path + "/purge-preview", {})
        request(path + "/purge", {"confirmed": True, "expected_revision": preview["expected_revision"],
                                  "preview_token": preview["preview_token"], "idempotency_key": uuid4().hex})
        kept = request("/api/v2/receipts/" + receipt["id"])
        self.assertEqual(kept["work_id"], self.work["id"])
        self.assertEqual(kept["category_path"], ["HTTP current folder"])


if __name__ == "__main__":
    unittest.main()
