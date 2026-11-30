"""Import concurrency, crash recovery, original-source ownership and ZIP streaming."""

from contextlib import closing
import json
import os
from pathlib import Path
import sqlite3
import tempfile
import unittest
from unittest.mock import patch
import zipfile

from test_import_http import png
from workbench.errors import DomainError
from workbench.media import Media, recover_interrupted_imports
from workbench.process_owner import process_alive, process_started_us
from workbench.store import Store


class StagedMediaDeliveryTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.store = Store(self.root)
        self.media = Media(self.root, self.root)

    def preview(self):
        return self.media.preview_import([("稿件.png", png(1))], origins=["D:/fixture/稿件.png"])

    def commit(self, preview, choices=None):
        return self.store.commit_import(preview["id"], preview["groups"], None, media=self.media, choices=choices)

    def test_preparing_files_allows_independent_writer_and_allocation_failure_retries(self):
        preview = self.preview()
        original = self.media._save_preview_asset
        def while_preparing(*args):
            with closing(sqlite3.connect(self.store.path, timeout=0)) as db:
                db.execute("BEGIN IMMEDIATE")
                db.rollback()
            return original(*args)
        with patch.object(self.media, "_save_preview_asset", while_preparing), \
             patch.object(self.store, "_add_drafts", side_effect=OSError("disk full")):
            with self.assertRaises(OSError):
                self.commit(preview)
        self.assertEqual(list(self.media.directory.iterdir()), [])
        self.assertEqual([p.name for p in (self.media.staging / preview["id"]).glob("prepared-*")], [])
        saved = self.commit(preview)
        self.assertEqual(saved["items"], [{"work_id": saved["ids"][0], "disposition": "created"}])
        self.assertEqual(self.commit(preview), saved)

    def test_request_retention_is_independent_from_original_source_ownership(self):
        work = self.commit(self.preview())["ids"][0]
        self.store.copy_work(work)
        with self.store.write() as db:
            db.execute("DELETE FROM requests")
        preview = self.preview()
        with self.assertRaises(DomainError) as conflict:
            self.commit(preview)
        candidate = conflict.exception.details["conflicts"]["0"]
        self.assertEqual(candidate["id"], work)
        self.assertEqual(self.commit(preview, {"0": {**candidate, "action": "skip"}})["items"],
                         [{"work_id": work, "disposition": "skipped"}])

    def test_interrupted_promotion_reclaims_only_uncommitted_files(self):
        preview = self.preview()
        saved = self.media.save("图.png", png(1))
        self.store.register_assets([saved])
        loose = self.media.save("散落.png", png(1))
        journal = self.media.staging / preview["id"] / ("commit-" + "a"*32 + ".json")
        journal.write_text(json.dumps({"pid": 0, "files": [saved["file"], loose["file"]]}))
        recover_interrupted_imports(self.store, lambda _: False)
        self.assertTrue((self.media.directory / saved["file"]).exists())
        self.assertFalse((self.media.directory / loose["file"]).exists())
        self.assertFalse(journal.exists())

    def test_matching_import_owner_survives_old_marker_then_reused_pid_reclaims_only_loose_file(self):
        preview = self.preview()
        saved = self.media.save("已登记.png", png(1))
        self.store.register_assets([saved])
        loose = self.media.save("未登记.png", png(1))
        directory = self.media.staging / preview["id"]
        with self.media.preparing(preview["id"]):
            for entry in (saved, loose):
                self.media.local.prepared.append((directory / ("prepared-" + entry["file"]), self.media.directory / entry["file"]))
            self.media.journal_prepared(preview["id"])
            marker = self.media.local.commit_marker
            owner = json.loads(marker.read_text())
            self.assertEqual(owner["owner_started_us"], process_started_us(os.getpid()))
            os.utime(marker, (946684800, 946684800))
            recover_interrupted_imports(self.store, process_alive)
            self.assertTrue(marker.exists())
            owner["owner_started_us"] = 1
            marker.write_text(json.dumps(owner))
            recover_interrupted_imports(self.store, process_alive)
            self.assertFalse(marker.exists())
        self.assertTrue((self.media.directory / saved["file"]).is_file())
        self.assertFalse((self.media.directory / loose["file"]).exists())

    def test_export_creates_a_seekable_disk_archive_before_delivery(self):
        saved = self.media.save("图.png", png(1))
        state = {"accounts": [], "receipts": [{"id": "r", "account_id": "a", "snapshot":
                 {"title": "稿件", "kind": "image", "assets": [saved]}, "submitted_at": "2026-11-19T09:00:00+08:00"}]}
        with patch("workbench.media.io.BytesIO", side_effect=AssertionError("unbounded buffer")):
            with self.media.receipt_archive(state) as stream:
                self.assertGreaterEqual(stream.fileno(), 0)
                self.assertEqual(stream.read(2), b"PK")
        with self.media.receipt_archive(state) as stream, zipfile.ZipFile(stream) as archive:
            self.assertEqual(archive.read("001/media/01.png"), png(1))
