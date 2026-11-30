"""All workspaces and location preferences belong to the current disposable fixture."""

from contextlib import closing
import json
import os
from pathlib import Path
import sqlite3
import subprocess
import tempfile
import unittest
from unittest.mock import patch

from workbench.runtime import DataDirectoryError, locate_workspace, remember_workspace
from workbench.store import Store
from workbench.workspace import ENTRY, SCHEMA, inspect_workspace, restore_previous, rollback_report


class WorkspaceGenerationTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.workspace = self.root / "workspace"
        self.workspace.mkdir()

    def legacy(self):
        with closing(sqlite3.connect(self.workspace / ENTRY)) as db, db:
            db.execute("CREATE TABLE accounts(id TEXT PRIMARY KEY,name TEXT NOT NULL,note TEXT NOT NULL,created_at TEXT NOT NULL)")
            db.execute("INSERT INTO accounts VALUES('legacy','原账号','','2026-11-19')")
            db.execute("PRAGMA user_version=6")

    def test_future_schema_read_only_even_before_schema_creation(self):
        self.legacy()
        with closing(sqlite3.connect(self.workspace / ENTRY)) as db:
            db.execute(f"PRAGMA user_version={SCHEMA+1}")
        before = (self.workspace / ENTRY).read_bytes()
        with self.assertRaises(DataDirectoryError) as error:
            Store(self.workspace)
        self.assertEqual(error.exception.code, "workspace_too_new")
        self.assertEqual((self.workspace / ENTRY).read_bytes(), before)
        self.assertEqual(list(self.workspace.iterdir()), [self.workspace / ENTRY])

    def test_interruption_leaves_original_retryable_and_downgrade_blocked_at_old_filename(self):
        self.legacy()
        before = (self.workspace / ENTRY).read_bytes()
        with patch("workbench.workspace._verify_generation", side_effect=OSError("simulated disk full")):
            with self.assertRaises(OSError):
                Store(self.workspace)
        self.assertEqual((self.workspace / ENTRY).read_bytes(), before)
        store = Store(self.workspace)
        self.assertEqual(store.get_account("legacy")["name"], "原账号")
        self.assertEqual(Store(self.workspace).workspace_id, store.workspace_id)
        with closing(sqlite3.connect(self.workspace / ENTRY)) as old, self.assertRaises(sqlite3.DatabaseError):
            old.execute("CREATE TABLE unexpected(id)")
        report = rollback_report(self.workspace)
        self.assertTrue(report["previous_generation"])
        self.assertEqual(report["post_upgrade_activity"], 0)
        target = self.root / "separate-old-copy"
        restore_previous(self.workspace, target)
        with closing(sqlite3.connect(target / ENTRY)) as db:
            self.assertEqual(db.execute("SELECT name FROM accounts").fetchall(), [("原账号",)])
        with store.write() as db:
            db.execute("INSERT INTO receipts(id,task_id,content,created_at) VALUES('r','p','{}','2026-11-20')")
            db.execute("DELETE FROM receipts WHERE id='r'")
        self.assertGreater(rollback_report(self.workspace)["post_upgrade_activity"], 0)
        with self.assertRaises(DataDirectoryError) as denied:
            restore_previous(self.workspace, self.root / "unsafe")
        self.assertEqual(denied.exception.code, "rollback_needs_review")
        self.assertFalse((self.root / "unsafe").exists())

    def test_disconnected_recreated_swapped_and_recovered_workspace(self):
        with patch.dict(os.environ, {"LOCALAPPDATA": str(self.root / "appdata")}):
            self.legacy()
            store = Store(self.workspace)
            remember_workspace(self.workspace, self.workspace, store.workspace_id)
            moved = self.root / "moved"
            self.workspace.rename(moved)
            with self.assertRaises(DataDirectoryError):
                locate_workspace(self.workspace, required=True)
            self.assertFalse(self.workspace.exists())
            self.workspace.mkdir()
            with self.assertRaises(DataDirectoryError):
                locate_workspace(self.workspace)
            self.assertEqual(list(self.workspace.iterdir()), [])
            Store(self.workspace)
            with self.assertRaises(DataDirectoryError) as wrong:
                locate_workspace(self.workspace)
            self.assertEqual(wrong.exception.code, "workspace_identity_mismatch")
            self.assertEqual(locate_workspace(self.workspace, recover=moved), moved)
            remember_workspace(moved, self.workspace, store.workspace_id)
            self.assertEqual(locate_workspace(self.workspace, required=True), moved)

    def test_native_upgrade_refuses_old_binary_and_restores_a_separate_paused_generation(self):
        self.legacy()
        with patch("workbench.workspace.SCHEMA", 7):
            old = Store(self.workspace)
            with old.write() as db:
                db.execute("""INSERT INTO tasks(id,draft_id,revision,account_id,snapshot,status,created_at,execution_authorized)
                              VALUES ('queued','work',1,'legacy','{}','ready','2026-11-20',1)""")
                db.execute("UPDATE rollback_activity SET changes=17")
                db.execute("UPDATE execution_settings SET content=json_set(content,'$.enabled',json('true'))")
        profile = self.workspace / "profiles" / "legacy"
        profile.mkdir(parents=True)
        marker = profile / "fixture.txt"
        marker.write_text("synthetic profile marker", encoding="utf-8")

        native = Store(self.workspace)
        current = inspect_workspace(self.workspace)
        self.assertEqual((current["id"], current["version"]), (old.workspace_id, SCHEMA))
        self.assertNotEqual(current["path"], old.path)
        with native.connect() as db:
            self.assertEqual(db.execute("SELECT execution_authorized FROM tasks WHERE id='queued'").fetchone()[0], 0)
        self.assertEqual(rollback_report(self.workspace)["post_upgrade_activity"], 0)
        self.assertEqual(marker.read_text(encoding="utf-8"), "synthetic profile marker")

        target = self.root / "schema-seven-rollback"
        result = restore_previous(self.workspace, target)
        with patch("workbench.workspace.SCHEMA", 7):
            with self.assertRaises(DataDirectoryError) as denied:
                Store(self.workspace)
            self.assertEqual(denied.exception.code, "workspace_too_new")
            restored = Store(target)
        self.assertEqual(result["restored_workspace_id"], restored.workspace_id)
        self.assertNotEqual(restored.workspace_id, old.workspace_id)
        with restored.connect() as db:
            self.assertFalse(db.execute("SELECT execution_authorized FROM tasks WHERE id='queued'").fetchone()[0])
            self.assertFalse(db.execute("SELECT json_extract(content,'$.enabled') FROM execution_settings").fetchone()[0])
            self.assertFalse(db.execute("SELECT json_extract(content,'$.enabled') FROM collection_config").fetchone()[0])
        self.assertEqual(restored.get_account("legacy")["name"], "原账号")
        self.assertFalse((target / "profiles").exists())
        self.assertEqual(inspect_workspace(self.workspace), current)

    @unittest.skipUnless(os.environ.get("XUZUO_TEST_0432"), "opt-in isolated 0.4.32 package test")
    def test_real_0432_fixture_and_old_binary_refusal(self):
        from crud_smoke import RunningPackage, create_fixture
        executable = Path(os.environ["XUZUO_TEST_0432"]).resolve()
        with RunningPackage(executable, self.workspace, "0.4.32") as api:
            api.call("/api/v2/integration/config", {"enabled": False})
            ids = create_fixture(api)
        with closing(sqlite3.connect(self.workspace / ENTRY)) as old, old:
            old.execute("UPDATE tasks SET execution_authorized=1")
            old.execute("UPDATE execution_settings SET content=json_set(content,'$.enabled',json('true'))")
            receipt = old.execute("SELECT content FROM receipts WHERE id=?", (ids["receipt"],)).fetchone()[0]
        store = Store(self.workspace)
        with store.connect() as db:
            self.assertEqual(db.execute("SELECT COUNT(*) FROM execution_attempts").fetchone()[0], 0)
            self.assertEqual(db.execute("SELECT COUNT(*) FROM tasks WHERE execution_authorized<>0").fetchone()[0], 0)
            self.assertFalse(json.loads(db.execute("SELECT content FROM execution_settings").fetchone()[0])["enabled"])
            self.assertEqual(json.loads(db.execute("SELECT content FROM receipts WHERE id=?", (ids["receipt"],)).fetchone()[0]),
                             json.loads(receipt))
        previous = Path(rollback_report(self.workspace)["previous_snapshot"])
        manifest = json.loads((previous / "manifest.json").read_text(encoding="utf-8"))
        self.assertTrue(manifest["media"][0]["present"])
        self.assertFalse((previous / "profiles").exists())
        exited = subprocess.run([str(executable), "--headless", "--port", "0", "--data-dir", str(self.workspace)],
                                creationflags=subprocess.CREATE_NO_WINDOW, timeout=30, capture_output=True)
        self.assertNotEqual(exited.returncode, 0)
        self.assertEqual(inspect_workspace(self.workspace)["id"], store.workspace_id)
