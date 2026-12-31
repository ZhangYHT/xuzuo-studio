"""Drive one missed schedule through the native queue and real local service."""

from datetime import datetime, timedelta
import os
from pathlib import Path
import subprocess
from tempfile import TemporaryDirectory
from threading import Thread
import unittest
from unittest.mock import patch
from uuid import uuid4

from server import WorkbenchServer
from avalonia_fixture import fixture_command
from test_account_login import ForbiddenCredentials
from test_channel_scheduling import OfflineChannel
from test_import_http import png
from workbench.publication import LOCAL_TIMEZONE


ROOT = Path(__file__).resolve().parents[1]


class NativeQueueCatchUpTests(unittest.TestCase):
    def test_decline_then_confirm_expired_local_schedule(self):
        command = fixture_command()
        fixtures = ROOT / "output" / "tests"
        fixtures.mkdir(parents=True, exist_ok=True)
        channel = OfflineChannel()
        with TemporaryDirectory(prefix="avalonia-catch-up-", dir=fixtures) as path, \
                WorkbenchServer(("127.0.0.1", 0), Path(path), credentials=ForbiddenCredentials(),
                                start_workers=False, native_host=True, channels=[channel]) as server:
            store = server.store
            clock = datetime(2031, 2, 1, 9, tzinfo=LOCAL_TIMEZONE)
            due = clock.replace(hour=12) + timedelta(days=1)
            store.clock = lambda: clock
            account = store.add_account({"name": "隔离排期账号", "platform_id": channel.platform_id, "subject": "fixture"})
            asset = uuid4().hex
            leaf = asset + ".png"
            (server.media.directory / leaf).write_bytes(png(12))
            store.register_assets([{"id": asset, "file": leaf, "name": "定时图文.png", "mime": "image/png", "url": "/media/" + leaf}])
            targets = []
            for label in ("隔离补发稿", "隔离同批稿"):
                work = store.create_work({"title": label, "asset_ids": [asset]})
                targets.append({"work_id": work["id"], "account_id": account, "expected_revision": work["revision"],
                                "publication": {"mode": "platform_scheduled", "date": due.date().isoformat()},
                                "local_schedule": True, "local_due_at": due.isoformat()})
            batch = store.create_batch({"targets": targets, "start": True, "idempotency_key": uuid4().hex})
            first, second = [item["task_id"] for item in batch["items"]]
            clock = due + timedelta(minutes=5)
            store.recover_execution()
            store.configure_execution({"enabled": False})
            original = {task["id"]: task for task in store.state()["tasks"]}
            self.assertTrue(all(task["status"] == "expired" for task in original.values()))

            thread = Thread(target=server.serve_forever, daemon=True)
            with patch.object(store, "task_action", wraps=store.task_action) as action:
                thread.start()
                try:
                    result = subprocess.run([*command, "--queue-catch-up-smoke",
                                             f"http://127.0.0.1:{server.server_port}"],
                                            capture_output=True, encoding="utf-8", timeout=40,
                                            env={**os.environ, "XUZUO_WORKSPACE_TOKEN": server.workspace_token},
                                            creationflags=subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0)
                    self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
                    action.assert_called_once()
                    task_id, name, request = action.call_args.args
                    self.assertEqual((task_id, name), (first, "publish-now"))
                    self.assertEqual(request["expected_revision"], original[first]["control_revision"])
                    self.assertRegex(request["idempotency_key"], r"^[0-9a-f]{32}$")
                    self.assertIs(request["only_if_claiming_stopped"], True)
                finally:
                    server.shutdown()
                    thread.join(timeout=5)
            tasks = {task["id"]: task for task in store.state()["tasks"]}
            self.assertEqual(tasks[first]["snapshot"]["missed_schedule"]["local_due_at"], due.isoformat())
            self.assertEqual(tasks[second]["status"], "expired")
            self.assertFalse(tasks[second]["execution_authorized"])
            self.assertFalse(channel.submissions)


if __name__ == "__main__":
    unittest.main()
