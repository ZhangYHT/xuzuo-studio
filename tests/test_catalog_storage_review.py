"""Disposable catalog, media and concurrent-replay regression fixtures."""

from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from datetime import datetime, timedelta, timezone
import json
from pathlib import Path
import sqlite3
import tempfile
import threading
import unittest
from unittest.mock import patch
import zlib

from test_import_http import png
from workbench import catalog_migration, trash_catalog
from workbench.errors import DomainError
from workbench.media import Media
from workbench.store import Store
from workbench.workspace import ENTRY, SNAPSHOT


class CatalogStorageTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)

    def store(self):
        return Store(self.root, browser_available=False)

    def test_attachment_replay_races_outside_write_transaction_and_discards_loser(self):
        first, second = self.store(), self.store()
        media = Media(self.root, self.root)
        with first.write() as db:
            db.execute("INSERT INTO receipts(id,task_id,content,created_at) VALUES('r','t','{}','2026-01-01')")
        reached = threading.Barrier(3)
        finished_probe = threading.Event()
        save = media.save

        def while_decoding(*args):
            reached.wait(10)
            self.assertTrue(finished_probe.wait(10))
            return save(*args)

        upload = [("fixture.png", png(1))]
        with patch.object(media, "save", side_effect=while_decoding), ThreadPoolExecutor(2) as pool:
            futures = [pool.submit(store.upload_receipt_attachments, "r", 1, "key", upload, media)
                       for store in (first, second)]
            try:
                reached.wait(10)
                with closing(sqlite3.connect(first.path, timeout=0)) as probe:
                    probe.execute("BEGIN IMMEDIATE")
                    probe.rollback()
            finally:
                finished_probe.set()
            results = [future.result() for future in futures]
        self.assertEqual(results[0], results[1])
        self.assertEqual(results[0]["attachments_revision"], 2)
        with patch.object(media, "save", side_effect=AssertionError("cached replay decoded media")):
            self.assertEqual(first.upload_receipt_attachments("r", 1, "key", upload, media), results[0])
            with self.assertRaises(DomainError) as reused:
                first.upload_receipt_attachments("r", 1, "key", [("different.png", png(3))], media)
        self.assertEqual(reused.exception.code, "idempotency_conflict")
        with self.assertRaises(DomainError) as stale:
            first.upload_receipt_attachments("r", 1, "new-key", upload, media)
        self.assertEqual(stale.exception.code, "attachments_conflict")
        self.assertEqual(len(list(media.directory.iterdir())), 1)
        with first.connect() as db:
            self.assertEqual(db.execute("SELECT COUNT(*) FROM media_assets").fetchone()[0], 1)
            self.assertEqual(len(json.loads(db.execute("SELECT content FROM receipts").fetchone()[0])["screenshots"]), 1)

    def test_actual_instants_order_mixed_legacy_offsets_in_library_and_trash(self):
        store = self.store()
        times = ["2026-01-02T09:00:00+08:00", "2026-01-02T01:05:00Z", "2026-01-02T01:30:00+00:00"]
        ids = [store.create_work({"title": stamp})["id"] for stamp in times]
        with store.write() as db:
            db.executemany("UPDATE drafts SET updated_at=? WHERE id=?", zip(times, ids, strict=True))
        self.assertEqual([row["id"] for row in store.state("drafts")["drafts"]], ids[::-1])
        self.assertTrue(all(row["updated_at"].endswith("+08:00") for row in store.state("drafts")["drafts"]))
        with store.write() as db:
            db.executemany("UPDATE drafts SET updated_at=? WHERE id=?",
                           zip(["2026-01-02T09:00:00.000110+08:00", "2026-01-02T01:00:00.000070Z",
                                "2026-01-02T01:00:00.000090+00:00"], ids, strict=True))
        self.assertEqual([row["id"] for row in store.state("drafts")["drafts"]], [ids[0], ids[2], ids[1]])
        with store.write() as db:
            db.executemany("UPDATE drafts SET trashed_at=? WHERE id=?", zip(times, ids, strict=True))
            self.assertEqual([row["id"] for row in trash_catalog.read(store, db)["items"]], ids[::-1])

    def test_legacy_audit_triggers_retire_without_losing_payload_and_indexes_serve_queries(self):
        store = self.store()
        filename = "3"*32 + ".png"
        with store.write() as db:
            db.execute("INSERT INTO changes VALUES(1,'receipt','receipt-id',?,datetime('now'))",
                       (json.dumps({"file": filename}),))
            db.execute("INSERT INTO media_references VALUES('changes','1','receipts','receipt-id',?)", (filename,))
            for event in ("INSERT", "UPDATE", "DELETE"):
                db.execute(f"CREATE TRIGGER ref_changes_{event} AFTER {event} ON changes BEGIN SELECT 1; END")
        with self.store().connect() as db:
            self.assertIsNone(db.execute("SELECT 1 FROM media_references WHERE source='changes'").fetchone())
            self.assertIsNone(db.execute("SELECT 1 FROM sqlite_master WHERE name GLOB 'ref_changes_*'").fetchone())
            self.assertEqual(json.loads(db.execute("SELECT content FROM changes").fetchone()[0])["file"], filename)
            for sql, index in (
                    ("SELECT MAX(position) FROM library_placement WHERE folder_id IS NULL", "library_works_by_folder"),
                    ("SELECT MAX(position) FROM library_folders WHERE parent_id IS NULL", "library_folders_by_parent"),
                    ("SELECT content FROM changes WHERE entity='receipt' AND entity_id='id'", "audit_by_entity")):
                plan = " ".join(row["detail"] for row in db.execute("EXPLAIN QUERY PLAN " + sql))
                self.assertIn(index, plan)

    def test_malformed_generation_preserves_originals_and_good_rows_and_repairs_once(self):
        asset_file = "a"*32 + ".png"
        (self.root / "media").mkdir()
        (self.root / "media" / asset_file).write_bytes(b"historical payload")
        bad_receipt = '{"snapshot":{"assets":[null]}}'
        with closing(sqlite3.connect(self.root / ENTRY)) as db, db:
            db.execute("CREATE TABLE drafts(id TEXT PRIMARY KEY,content TEXT,revision INTEGER,updated_at TEXT)")
            db.execute("CREATE TABLE receipts(id TEXT PRIMARY KEY,task_id TEXT,content TEXT,created_at TEXT)")
            db.executemany("INSERT INTO drafts VALUES(?,?,1,'2026-01-02')",
                           [("bad", '{"assets":['), ("good", '{"title":"good","assets":[]}')])
            db.execute("INSERT INTO receipts VALUES('r','task',?,'2026-01-02')", (bad_receipt,))
            db.execute("PRAGMA user_version=6")
        store = self.store()
        before = store.path.parent / "previous"
        self.assertTrue((before / SNAPSHOT).is_file())
        self.assertEqual((before / "media" / asset_file).read_bytes(), b"historical payload")
        rows = {row["id"]: row for row in store.state()["drafts"]}
        self.assertEqual(rows["good"]["title"], "good")
        self.assertEqual(rows["bad"]["allowed_actions"], [])
        self.assertTrue(store.state()["receipts"][0]["recovery_required"])
        with store.connect() as db:
            self.assertEqual(dict(db.execute("SELECT record_id,original FROM catalog_recovery")),
                             {"bad": '{"assets":[', "r": bad_receipt})
        with self.assertRaises(DomainError) as unavailable:
            store.update_draft("bad", {"title": "would overwrite", "expected_revision": 1})
        self.assertEqual(unavailable.exception.code, "catalog_recovery_required")
        with patch.object(catalog_migration, "_validated_assets", side_effect=AssertionError("unconditional backfill")):
            self.store()
        catalog_migration.repair_record(store, "drafts", "bad", {"title": "recovered", "assets": []})
        self.assertEqual(store.state("drafts", "bad")["drafts"][0]["title"], "recovered")
        with store.connect() as db:
            self.assertEqual(db.execute("SELECT original FROM catalog_repairs WHERE record_id='bad'").fetchone()[0], '{"assets":[')

    def test_only_expired_never_attached_uploads_are_collected_and_replays_survive(self):
        store = self.store()
        media = Media(self.root, self.root)
        old, attached, fresh, legacy = [media.save(str(i) + ".png", png(1)) for i in range(4)]
        store.register_assets([old, attached, fresh])
        with store.write() as db:
            store._register_assets(db, [legacy])
            db.executemany("UPDATE unattached_uploads SET uploaded_at='2000-01-01' WHERE asset_id=?",
                           [(old["id"],), (attached["id"],)])
            db.execute("INSERT INTO purge_previews VALUES('expired','works','w','hash','2000-01-01')")
            db.execute("INSERT INTO purge_previews VALUES('fresh','works','w','hash',datetime('now'))")
            db.execute("INSERT INTO changes(entity,entity_id,content,created_at) VALUES('receipt','r',?,'2000-01-01')",
                       (json.dumps({"before": old}),))
        work_data = {"asset_ids": [attached["id"]], "title": "persistent", "idempotency_key": "remember"}
        work = store.create_work(work_data)
        store.deletions.maintain()
        store.deletions.retry()
        with self.assertRaises(DomainError):
            store.create_work({"asset_ids": [old["id"]]})
        self.assertFalse((media.directory / old["file"]).exists())
        for saved in (attached, fresh, legacy):
            self.assertTrue((media.directory / saved["file"]).is_file())
        with store.connect() as db:
            self.assertEqual([r[0] for r in db.execute("SELECT id FROM purge_previews")], ["fresh"])
            self.assertFalse(db.execute("SELECT 1 FROM media_references WHERE source='changes'").fetchone())
            self.assertTrue(db.execute("SELECT 1 FROM changes WHERE entity_id='r'").fetchone())
            self.assertFalse(db.execute("SELECT 1 FROM unattached_uploads WHERE asset_id=?", (attached["id"],)).fetchone())
        self.assertEqual(self.store().create_work(work_data), work)

    def test_purging_a_receipt_finds_old_attachment_and_replays_after_cleanup_archive(self):
        store, receipt_id = self.store(), "f"*32
        media = Media(self.root, self.root)
        screenshot = media.save("fixture.png", png(1))
        with store.write() as db:
            db.execute("""INSERT INTO receipts(id,task_id,content,created_at)
                VALUES(?, 'historic-plan', '{"snapshot":{},"screenshots":[]}',datetime('now'))""", (receipt_id,))
            store._register_assets(db, [screenshot])
            db.execute("INSERT INTO changes(entity,entity_id,content,created_at) VALUES('receipt',?,?,datetime('now'))",
                       (receipt_id, json.dumps({"screenshots": [screenshot]})))
        store.recycle("receipts", receipt_id, {"expected_revision": 1})
        preview = store.deletions.preview("receipts", receipt_id)
        self.assertEqual(preview["effects"]["remove_files"], 1)
        command = {"expected_revision": preview["expected_revision"], "preview_token": preview["preview_token"],
                   "confirmed": True, "idempotency_key": "purged"}
        result = store.deletions.purge("receipts", receipt_id, command)
        self.assertFalse((media.directory / screenshot["file"]).exists())
        with store.write() as db:
            db.execute("UPDATE deletion_cleanup SET updated_at='2000-01-01' WHERE id=?", (result["deletion_id"],))
            previous = dict(db.execute("SELECT * FROM deletion_cleanup WHERE id=?", (result["deletion_id"],)).fetchone())
        store.deletions.maintain()
        store.deletions.maintain()
        backups = list((store.directory / "backups").glob("workbench-*.sqlite3"))
        self.assertEqual(len(backups), 1)
        with store.connect() as db:
            archived = db.execute("SELECT record_zlib FROM deletion_history WHERE id=?", (result["deletion_id"],)).fetchone()
            self.assertEqual(json.loads(zlib.decompress(archived[0])), previous)
            self.assertEqual(store.deletions.state(db), [])
        self.assertEqual(store.deletions.retry(result["deletion_id"])["checked"], 0)
        self.assertEqual(store.deletions.purge("receipts", receipt_id, command), result)

    def test_retention_policy_is_partial_validated_and_rechecked_when_unlinking(self):
        store, media = self.store(), Media(self.root, self.root)
        early = media.save("old.png", png(1))
        racing = media.save("claimed.png", png(2))
        store.register_assets([early, racing])
        with store.write() as db:
            db.execute("UPDATE unattached_uploads SET uploaded_at='2000-01-01'")
        for invalid in ({"orphan_uploads_enabled": 1}, {"completed_history_days": True},
                        {"cleanup_history_days": 0}, {"recycled_history_days": 3651}, {"unknown_policy": True}):
            with self.assertRaises(DomainError):
                store.deletions.update_retention_settings(invalid)
        defaults = store.deletions.retention_settings()
        self.assertFalse(defaults["recycled_history_enabled"] or defaults["completed_history_enabled"]
                         or defaults["cleanup_history_enabled"])
        store.deletions.maintain()
        other = self.store()
        other.create_work({"title": "claimed during sweep", "asset_ids": [racing["id"]]})
        other.deletions.update_retention_settings({"orphan_uploads_enabled": False, "orphan_uploads_days": 5})
        store.deletions.retry()
        self.assertTrue(all((media.directory / asset["file"]).is_file() for asset in [early, racing]))
        self.assertEqual(store.deletions.retention_settings(), {**defaults, "orphan_uploads_enabled": False, "orphan_uploads_days": 5})
        other.deletions.update_retention_settings({"orphan_uploads_enabled": True})
        store.deletions.maintain()
        store.deletions.retry()
        self.assertFalse((media.directory / early["file"]).is_file())
        self.assertTrue((media.directory / racing["file"]).is_file())

    def test_history_switches_protect_unfinished_restored_and_still_visible_records(self):
        current = datetime(2026, 11, 27, tzinfo=timezone.utc)
        store = Store(self.root, clock=lambda: current)
        work = store.create_work({"title": "preserved"})["id"]
        stamp = "2000-01-01T00:00:00+00:00"
        receipts = {}
        with store.write() as db:
            for task in ("plain", "restored", "capture", "uncertain", "fresh", "only-one-recycled"):
                db.execute("""INSERT INTO tasks(id,draft_id,revision,account_id,snapshot,status,created_at)
                    VALUES(?,?,1,'test-account','{}','recorded',?)""", (task, work, stamp))
                receipts[task] = "r-" + task
                db.execute("""INSERT INTO receipts(id,task_id,content,created_at,work_id) VALUES(?,?,?,?,?)""",
                           (receipts[task], task, json.dumps({"snapshot": {}, "status": "submitted",
                            "submitted_at": stamp}), stamp, work))
            db.execute("""UPDATE receipts SET content=json_set(content,'$.note','new note') WHERE id='r-fresh'""")
            db.execute("""INSERT INTO receipt_capture_jobs(receipt_id,account_id,state,updated_at)
                VALUES('r-capture','test-account','retry',?)""", (stamp,))
            for task, status in (("plain", "submitted"), ("uncertain", "uncertain")):
                db.execute("""INSERT INTO execution_attempts(id,task_id,account_id,status,phase,owner_pid,
                    heartbeat_at,started_at,finished_at,submit_intent_at)
                    VALUES(?,?,'test-account',?,'submitting',1,?,?,?,?)""", (task, task, status, stamp, stamp, stamp, stamp))
            db.execute("INSERT INTO changes(entity,entity_id,content,created_at) VALUES('plan','plain',?,?)",
                       (json.dumps({"action":"observe-accepted-submission","result":{}}), stamp))
            db.execute("UPDATE receipts SET trashed_at=? WHERE id='r-only-one-recycled'", (stamp,))
        store.deletions.update_retention_settings({"recycled_history_enabled": True, "recycled_history_days": 1})
        store.deletions.maintain()
        with store.connect() as db:
            self.assertEqual(db.execute("SELECT COUNT(*) FROM receipts").fetchone()[0], 6)
        store.deletions.update_retention_settings({"completed_history_enabled": True, "completed_history_days": 5})
        store.deletions.maintain()
        with store.connect() as db:
            trashed = {row[0] for row in db.execute("SELECT id FROM tasks WHERE trashed_at IS NOT NULL")}
            self.assertEqual(trashed, {"plain", "restored", "only-one-recycled"})
            self.assertEqual(db.execute("SELECT COUNT(*) FROM receipts").fetchone()[0], 6)
        store.recycle("receipts", "r-restored", {"expected_revision": 2}, restore=True)
        current += timedelta(days=2)
        store.deletions.maintain()
        with store.connect() as db:
            remaining = {row[0] for row in db.execute("SELECT id FROM receipts")}
            self.assertEqual(remaining, {"r-restored", "r-uncertain", "r-capture", "r-fresh"})
            self.assertIsNone(db.execute("SELECT trashed_at FROM receipts WHERE id='r-restored'").fetchone()[0])
            self.assertIsNotNone(db.execute("SELECT 1 FROM execution_attempts WHERE id='plain'").fetchone())
            self.assertIsNotNone(db.execute("SELECT 1 FROM changes WHERE entity_id='plain'").fetchone())
            self.assertIsNotNone(db.execute("SELECT 1 FROM drafts WHERE id=?", (work,)).fetchone())

    def test_optional_cleanup_expiry_keeps_pending_jobs_and_dedup_results(self):
        store = self.store()
        with store.write() as db:
            for identifier, state in (("complete", "done"), ("pending", "pending")):
                db.execute("INSERT INTO deletion_cleanup VALUES(?,'works','w','title','[]',?,'2000-01-01','2000-01-01')",
                           (identifier, state))
            db.execute("INSERT INTO requests(key,fingerprint,result) VALUES('stable','fixture','{}')")
        store.deletions.maintain()
        with store.connect() as db:
            self.assertIsNotNone(db.execute("SELECT 1 FROM deletion_history WHERE id='complete'").fetchone())
        store.deletions.update_retention_settings({"cleanup_history_enabled": True, "cleanup_history_days": 1})
        store.deletions.maintain()
        with store.connect() as db:
            self.assertIsNone(db.execute("SELECT 1 FROM deletion_history").fetchone())
            self.assertIsNotNone(db.execute("SELECT 1 FROM deletion_cleanup WHERE id='pending'").fetchone())
            self.assertIsNotNone(db.execute("SELECT 1 FROM requests WHERE key='stable'").fetchone())

    def test_pending_batch_can_claim_a_queued_upload_and_failed_apply_releases_reservation(self):
        store, media = self.store(), Media(self.root, self.root)
        asset = media.save("reserved.png", png(1))
        store.register_assets([asset])
        work = store.create_work({"title": "empty"})
        with store.write() as db:
            db.execute("UPDATE unattached_uploads SET uploaded_at='2000-01-01'")
        store.deletions.maintain()
        preview = store.batch_preview({"items": [{"id": work["id"], "expected_revision": 1,
                                                  "changes": {"asset_ids": [asset["id"]]}}]})
        self.assertTrue(preview["items"][0]["ok"])
        store.deletions.retry()
        self.assertTrue((media.directory / asset["file"]).is_file())
        store.update_draft(work["id"], {"expected_revision": 1, "title": "changed in another editor"})
        payload = {"preview_id": preview["preview_id"], "idempotency_key": "failed-batch"}
        result = store.batch_apply(payload)
        self.assertEqual(result["items"][0]["code"], "revision_conflict")
        store.deletions.maintain()
        store.deletions.retry()
        self.assertFalse((media.directory / asset["file"]).exists())
        self.assertEqual(store.batch_apply(payload), result)
