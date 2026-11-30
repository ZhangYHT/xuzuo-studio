"""Verify real launcher supervision and worker claims using fake platform submission."""

import json
from pathlib import Path
import subprocess
import sys
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import Mock, patch
from uuid import uuid4

import launcher
from server import WorkbenchServer
from workbench.runtime import DataDirectoryError
from workbench.store import Store


TESTS = Path(__file__).resolve().parent
FIXTURE = TESTS / "fixtures" / "native_worker_shell.py"


class NativeWorkerLifecycleTests(unittest.TestCase):
    def setUp(self):
        output = TESTS.parent / "output" / "tests"
        output.mkdir(parents=True, exist_ok=True)
        self.directory = Path(self.enterContext(TemporaryDirectory(prefix="worker-native-", dir=output)))
        self.workspace = self.directory / "workspace"
        self.credentials = Mock()
        self.credentials.get.side_effect = AssertionError("Fixture must not read credentials")
        self.transport = Mock(side_effect=AssertionError("Fixture must not use the collection service"))
        self.store = Store(self.workspace, credentials=self.credentials, browser_available=True)
        self.store.integration.configure({"enabled": False})
        self.store.configure_execution({"post_delay_min_seconds": 0, "post_delay_max_seconds": 0})
        self.account = self.store.add_account({"name": "Fixture account"})
        self.store.integration.bind_account(self.account, {"expected_revision": 1, "handle": "native_worker_fixture"})
        asset = uuid4().hex
        self.filename = asset + ".png"
        media = self.workspace / "media"
        media.mkdir(exist_ok=True)
        (media / self.filename).write_bytes(b"fixture asset for the fake publisher")
        self.store.register_assets([{"id": asset, "file": self.filename, "name": "fixture.png", "mime": "image/png"}])
        self.old, self.selected = (self.plan(title, asset) for title in ("Existing grant", "Selected after ready"))
        self.store.start_plan(self.old, {"expected_revision": 1})
        self.assertEqual(self.store.publication_queue("processing")["items"][0]["state"], "queued")
        self.server = None
        self.mock_publisher = Mock(side_effect=self.submit)
        self.publisher_factory = Mock(return_value=Mock(publish=self.mock_publisher))

    def plan(self, title, asset):
        work = self.store.create_work({"body": title, "account_id": self.account, "asset_ids": [asset]})
        return self.store.create_plan({"work_id": work["id"], "expected_revision": work["revision"],
                                       "idempotency_key": uuid4().hex})["id"]

    def submit(self, snapshot, *, account_id, expected_identity, on_stage, **kwargs):
        self.assertEqual(account_id, self.account)
        self.assertEqual(expected_identity["handle"], "native_worker_fixture")
        self.assertEqual(snapshot["body"], "Selected after ready")
        self.assertEqual(Path(snapshot["assets"][0]["path"]), self.workspace / "media" / self.filename)
        on_stage("submitting")
        return {"evidence": {"kind": "success_toast", "text": "发布成功"}}

    def launch(self, mode):
        def server_factory(address, directory):
            self.assertEqual(directory, self.workspace)
            self.server = WorkbenchServer(address, directory, credentials=self.credentials,
                                          bridge_transport=self.transport, publisher_factory=self.publisher_factory,
                                          start_workers=False)
            return self.server

        actual_popen = subprocess.Popen
        log = self.directory / "shell-errors.txt"

        def start_shell(command, **options):
            self.assertEqual(command[0], str(Path(sys.executable).resolve()))
            return actual_popen([sys.executable, "-u", str(FIXTURE), *command[1:], mode,
                                 self.old, self.selected, str(log)], **options)

        options = launcher.arguments(["--native-desktop", sys.executable, "--data-dir", str(self.workspace), "--port", "0"])
        with (patch("launcher._configured_data_directory", return_value=None), patch("launcher.InstallationGuard"),
              patch("launcher.emit") as emit, patch("workbench.native_desktop.subprocess.Popen", side_effect=start_shell),
              patch("workbench.browser.BrowserManager.open", side_effect=AssertionError("Fixture must not open Chrome"))):
            self.events = emit
            try:
                return launcher.run_application(options, server_factory)
            except DataDirectoryError:
                if log.exists():
                    self.fail(log.read_text(encoding="utf-8"))
                raise

    def attempt_rows(self):
        with self.store.connect() as db:
            return [dict(row) for row in db.execute("SELECT * FROM execution_attempts")]

    def assert_clean_exit(self):
        self.assertFalse((self.workspace / ".runtime" / "instance.json").exists())
        self.assertFalse(any(thread.is_alive() for thread in self.server.worker.threads))
        self.credentials.get.assert_not_called()
        self.transport.assert_not_called()

    def test_unusable_shell_cannot_start_background_workers(self):
        with self.assertRaises(DataDirectoryError) as failure:
            self.launch("unavailable")
        self.assertEqual(failure.exception.code, "native_desktop_unavailable")
        self.assertEqual([call.args[0] for call in self.events.call_args_list], ["ready", "closed"])
        self.assertEqual(self.server.worker.threads, [])
        self.publisher_factory.assert_not_called()
        self.assertEqual(self.attempt_rows(), [])
        self.assert_clean_exit()

    def test_ready_shell_can_explicitly_start_one_submission_and_exit(self):
        self.assertEqual(self.launch("ready"), 0)
        self.assertEqual([call.args[0] for call in self.events.call_args_list], ["ready", "desktop_ready", "closed"])
        self.publisher_factory.assert_called_once()
        self.mock_publisher.assert_called_once()
        attempt, = self.attempt_rows()
        self.assertEqual((attempt["task_id"], attempt["status"]), (self.selected, "submitted"))
        with self.store.connect() as db:
            receipt, = db.execute("SELECT task_id,content FROM receipts").fetchall()
        self.assertEqual(receipt["task_id"], self.selected)
        self.assertEqual(json.loads(receipt["content"])["source"], "platform")
        self.assert_clean_exit()
