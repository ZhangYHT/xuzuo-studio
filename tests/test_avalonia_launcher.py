"""Exercise the native sidecar against an isolated saved workbench."""

import json
from contextlib import closing
import os
from pathlib import Path
from queue import Empty, Queue
import sqlite3
import subprocess
import sys
from tempfile import TemporaryDirectory
from threading import Event, Thread
import time
import unittest
from unittest.mock import Mock, patch
from urllib.error import HTTPError
from urllib.request import Request, urlopen
from uuid import uuid4

import launcher
from avalonia_fixture import fixture_path
from workbench.runtime import DataDirectoryError, remember_workspace
from workbench.store import Store
from workbench.workspace import ENTRY, SCHEMA


ROOT = Path(__file__).resolve().parents[1]


class AvaloniaLauncherTests(unittest.TestCase):
    def test_missing_executable_leaves_saved_workspace_unopened(self):
        with patch("launcher.default_data_directory") as default_directory, patch("launcher.emit") as emit, \
                patch.dict(os.environ, {"QT_QPA_PLATFORM": "offscreen"}):
            result = launcher.main(["--native-desktop", str(ROOT / "missing-native.exe")])
        self.assertEqual(result, 1)
        self.assertEqual(emit.call_args.kwargs["code"], "native_desktop_missing")
        default_directory.assert_not_called()

    def test_broken_packaged_apphost_preserves_legacy_catalog_in_both_startup_modes(self):
        fixture_parent = ROOT / "output" / "launcher-tests"
        fixture_parent.mkdir(parents=True, exist_ok=True)
        with TemporaryDirectory(prefix="avalonia-broken-runtime-", dir=fixture_parent) as temporary:
            scratch = Path(temporary).resolve()
            apphost = scratch / "native" / "Xuzuo.Desktop.exe"
            apphost.parent.mkdir()
            apphost.write_bytes(b"generated invalid apphost")
            directory = scratch / "old-catalog"
            directory.mkdir()
            catalog = directory / ENTRY
            with closing(sqlite3.connect(catalog)) as db, db:
                db.execute("CREATE TABLE drafts(id TEXT PRIMARY KEY)")
                db.execute("INSERT INTO drafts VALUES ('fixture')")
                db.execute(f"PRAGMA user_version={SCHEMA - 1}")
            original = catalog.read_bytes()
            with patch.object(launcher.sys, "_xuzuo_native_release", True, create=True), \
                    patch("launcher.sys.executable", str(scratch / "XuzuoStudio.exe")), \
                    patch("launcher._configured_data_directory", return_value=None), \
                    patch("launcher.create_server") as create:
                for mode in ([], ["--headless"]):
                    with self.subTest(mode=mode), self.assertRaises(DataDirectoryError) as error:
                        launcher.run_application(launcher.arguments(["--data-dir", str(directory), *mode]))
                    self.assertEqual(error.exception.code, "native_runtime_unavailable")
                create.assert_not_called()
            self.assertEqual(list(directory.iterdir()), [catalog])
            self.assertEqual(catalog.read_bytes(), original)

    def test_packaged_runtime_probe_is_workspace_free_and_only_used_for_older_catalogs(self):
        fixture_parent = ROOT / "output" / "launcher-tests"
        fixture_parent.mkdir(parents=True, exist_ok=True)
        with TemporaryDirectory(prefix="avalonia-runtime-probe-", dir=fixture_parent) as temporary:
            scratch = Path(temporary).resolve()
            apphost = scratch / "native" / "Xuzuo.Desktop.exe"
            apphost.parent.mkdir()
            apphost.touch()
            directory = scratch / "fixture-catalog"
            for version in (SCHEMA - 1, SCHEMA, None):
                with self.subTest(version=version):
                    existing = {"version": version} if version is not None else None
                    calls = Mock()
                    calls.lease.return_value.acquire.side_effect = RuntimeError("lease boundary")
                    with patch.object(launcher.sys, "_xuzuo_native_release", True, create=True), \
                            patch("launcher.sys.executable", str(scratch / "XuzuoStudio.exe")), \
                            patch("launcher._configured_data_directory", return_value=None), \
                            patch("workbench.workspace.inspect_workspace", return_value=existing), \
                            patch("workbench.native_desktop.subprocess.run", calls.probe), \
                            patch("launcher.InstanceLease", calls.lease):
                        with self.assertRaisesRegex(RuntimeError, "lease boundary"):
                            launcher.run_application(launcher.arguments(["--data-dir", str(directory)]))
                    self.assertFalse(directory.exists())
                    if version == SCHEMA - 1:
                        self.assertEqual(calls.mock_calls[0].args, ([str(apphost), "--check-packaged-runtime"],))
                        calls.probe.assert_called_once()
                        self.assertEqual(calls.probe.call_args.kwargs["cwd"], apphost.parent)
                        self.assertEqual(calls.probe.call_args.kwargs["timeout"], 25)
                    else:
                        calls.probe.assert_not_called()

    def test_frozen_candidate_direct_launch_selects_native_ui_and_disables_workers(self):
        fixture_parent = ROOT / "output" / "launcher-tests"
        fixture_parent.mkdir(parents=True, exist_ok=True)
        with TemporaryDirectory(prefix="avalonia-candidate-", dir=fixture_parent) as temporary:
            scratch = Path(temporary).resolve()
            fake_launcher = scratch / "XuzuoStudio.exe"
            desktop = scratch / "native" / "Xuzuo.Desktop.exe"
            desktop.parent.mkdir()
            desktop.touch()
            data = scratch / "fictional-workspace"
            args = launcher.arguments(["--data-dir", str(data)])
            signal = Event()
            server = Mock(server_address=("127.0.0.1", 12345))
            server.serve_forever.side_effect = lambda **_: signal.wait(5)
            server.shutdown.side_effect = signal.set

            def connect_native(executable, endpoint, lease, stopped, thread, ready):
                self.assertEqual(executable, desktop)
                self.assertEqual(server.dispatch_mode, "isolated")
                ready()

            with patch("launcher.is_native_candidate", return_value=True), \
                    patch("launcher.sys.executable", str(fake_launcher)), \
                    patch("launcher.create_server", return_value=server) as create, \
                    patch("launcher._configured_data_directory", return_value=None), \
                    patch("launcher.emit"), \
                    patch("workbench.native_desktop.run_native_desktop", side_effect=connect_native):
                self.assertEqual(launcher.run_application(args), 0)
            create.assert_called_once_with(data, 4173, None, start_workers=False, native_handoff=False, native_host=True)
            server.start_background_workers.assert_not_called()
            server.store.prepare_native_handoff.assert_not_called()

    def test_frozen_release_starts_workers_only_after_native_window_acknowledges_service(self):
        fixture_parent = ROOT / "output" / "launcher-tests"
        fixture_parent.mkdir(parents=True, exist_ok=True)
        with TemporaryDirectory(prefix="avalonia-ready-", dir=fixture_parent) as temporary:
            scratch = Path(temporary).resolve()
            desktop = scratch / "native" / "Xuzuo.Desktop.exe"
            desktop.parent.mkdir()
            desktop.touch()
            data = scratch / "fictional-workspace"
            signal = Event()
            server = Mock(server_address=("127.0.0.1", 12345))
            server.store.prepare_native_handoff.return_value = 0
            server.serve_forever.side_effect = lambda **_: signal.wait(5)
            server.shutdown.side_effect = signal.set

            def connect_native(executable, endpoint, lease, stopped, thread, ready):
                self.assertEqual(executable, desktop)
                self.assertEqual(endpoint, "http://127.0.0.1:12345")
                self.assertEqual(server.dispatch_mode, "starting")
                server.store.prepare_native_handoff.assert_called_once_with()
                server.start_background_workers.assert_not_called()
                ready()
                server.start_background_workers.assert_called_once_with()
                self.assertEqual(server.dispatch_mode, "ready")

            args = launcher.arguments(["--data-dir", str(data)])
            with patch("launcher.create_server", return_value=server) as create, \
                    patch("launcher._configured_data_directory", return_value=None), \
                    patch("launcher.InstallationGuard"), \
                    patch.object(launcher.sys, "_xuzuo_native_release", True, create=True), \
                    patch("launcher.sys.executable", str(scratch / "XuzuoStudio.exe")), \
                    patch("launcher.emit") as emit, \
                    patch("workbench.native_desktop.run_native_desktop", side_effect=connect_native):
                self.assertEqual(launcher.run_application(args), 0)
            create.assert_called_once_with(data, 4173, None, start_workers=False, native_handoff=True, native_host=True)
            self.assertEqual([call.args[0] for call in emit.call_args_list], ["ready", "desktop_ready", "closed"])
            # Default edition selection must leave the moved-workspace chooser enabled.
            self.assertIsNone(args.native_desktop)

    def test_frozen_release_headless_diagnostics_cannot_start_workers(self):
        fixture_parent = ROOT / "output" / "launcher-tests"
        fixture_parent.mkdir(parents=True, exist_ok=True)
        with TemporaryDirectory(prefix="avalonia-headless-", dir=fixture_parent) as temporary:
            data = Path(temporary).resolve()
            args = launcher.arguments(["--headless", "--data-dir", str(data)])
            signal = Event()
            server = Mock(server_address=("127.0.0.1", 12345))
            server.serve_forever.side_effect = lambda **_: signal.wait(5)
            server.shutdown.side_effect = signal.set
            with patch("launcher.create_server", return_value=server) as create, \
                    patch("launcher._configured_data_directory", return_value=None), \
                    patch("launcher.InstallationGuard"), \
                    patch.object(launcher.sys, "_xuzuo_native_release", True, create=True), \
                    patch("launcher.emit"), patch("launcher.run_headless"):
                self.assertEqual(launcher.run_application(args), 0)
            create.assert_called_once_with(data, 4173, None, start_workers=False, native_handoff=True, native_host=True)
            self.assertEqual(server.dispatch_mode, "isolated")
            server.start_background_workers.assert_not_called()
            server.store.prepare_native_handoff.assert_not_called()

    def test_native_sidecar_opens_saved_workspace_raises_existing_window_and_stops(self):
        native_fixture = fixture_path()
        fixture_parent = ROOT / "output" / "launcher-tests"
        fixture_parent.mkdir(parents=True, exist_ok=True)
        with TemporaryDirectory(prefix="avalonia-", dir=fixture_parent) as temporary:
            root = Path(temporary)
            workspace = root / "moved-data"
            configured = root / "unavailable-original"
            environment = {**os.environ, "LOCALAPPDATA": str(root / "local"),
                           "PYTHONIOENCODING": "utf-8", "QT_QPA_PLATFORM": "offscreen",
                           "PYTHONPATH": os.pathsep.join([str(ROOT / "output/build-deps"), str(ROOT)])}
            with patch.dict(os.environ, {"LOCALAPPDATA": environment["LOCALAPPDATA"]}):
                store = Store(workspace)
                account = store.add_account({"name": "隔离启动验证", "handle": "native_launcher_fixture"})
                asset = uuid4().hex
                store.register_assets([{"id": asset, "file": asset + ".png", "name": "fixture.png",
                                        "mime": "image/png", "url": "/media/" + asset + ".png"}])
                work = store.create_work({"title": "隔离草稿", "account_id": account, "asset_ids": [asset]})
                plan = store.create_plan({"work_id": work["id"], "expected_revision": work["revision"],
                                          "idempotency_key": uuid4().hex})
                remember_workspace(workspace, configured, store.workspace_id)
            profile = workspace / "profiles" / account
            profile.mkdir(parents=True)
            marker = profile / "fixture-preserved.txt"
            marker.write_text("fictional profile fixture", encoding="utf-8")

            base = [sys.executable, str(ROOT / "launcher.py"), "--saved-workspace", "--data-dir", str(configured)]
            native = [*base, "--native-desktop", str(native_fixture), "--no-workers", "--port", "0"]
            stop = [*base, "--headless", "--stop"]
            options = {"env": environment, "encoding": "utf-8"}
            if os.name == "nt":
                options["creationflags"] = subprocess.CREATE_NO_WINDOW
            original = subprocess.Popen(native, stdout=subprocess.PIPE, stderr=subprocess.PIPE, **options)
            events = Queue()

            def read_events():
                for line in original.stdout:
                    events.put(json.loads(line))
                events.put({"event": "eof"})

            watcher = Thread(target=read_events, daemon=True)
            watcher.start()

            def next_event():
                try:
                    return events.get(timeout=30)
                except Empty:
                    self.fail("Native launcher did not report its next lifecycle event")

            try:
                started = next_event()
                self.assertEqual(started.get("event"), "ready", started)
                self.assertEqual(next_event(), {"event": "desktop_ready"})
                self.assertEqual(set(started), {"event", "url", "version", "pid"})
                token = (workspace / ".runtime" / "workspace-token").read_text(encoding="utf-8").strip()
                auth = {"X-Workspace-Token": token}
                with urlopen(Request(started["url"] + "/api/v4/overview", headers=auth), timeout=5) as response:
                    overview = json.load(response)
                self.assertEqual((overview["works"], overview["accounts"]), (1, 1))
                headers = {**auth, "Content-Type": "application/json"}
                for route, payload, code in (
                    ("/api/v2/executor", {"enabled": True}, "queue_selection_required"),
                    ("/api/v2/receipts", {"task_id": plan["id"], "submitted_at": store.clock().isoformat()}, "verified_receipt_required"),
                ):
                    request = Request(started["url"] + route, data=json.dumps(payload).encode(), headers=headers)
                    with self.assertRaises(HTTPError) as rejected:
                        urlopen(request, timeout=5).close()
                    with closing(rejected.exception) as response:
                        self.assertEqual(response.code, 409)
                        self.assertEqual(json.load(response)["code"], code)

                second = subprocess.run(native, capture_output=True, timeout=20, **options)
                self.assertEqual(second.returncode, 0, second.stderr)
                self.assertEqual(json.loads(second.stdout), {**started, "event": "reused"})
                signal = workspace / ".runtime" / "activate.json"
                deadline = time.monotonic() + 5
                while signal.exists() and time.monotonic() < deadline:
                    time.sleep(0.05)
                self.assertFalse(signal.exists())

                stopped = subprocess.run(stop, capture_output=True, timeout=20, **options)
                self.assertEqual(stopped.returncode, 0, stopped.stderr)
                self.assertEqual(json.loads(stopped.stdout), {"event": "stopped"})
                self.assertEqual(original.wait(timeout=10), 0)
                self.assertEqual(next_event(), {"event": "closed"})
                self.assertFalse((workspace / ".runtime" / "instance.json").exists())
                self.assertFalse(configured.exists())
                self.assertEqual(marker.read_text(encoding="utf-8"), "fictional profile fixture")
                with Store(workspace).connect() as db:
                    self.assertIsNone(db.execute("SELECT 1 FROM sqlite_master WHERE name='workspace_handoffs'").fetchone())
            finally:
                if original.poll() is None:
                    subprocess.run(stop, capture_output=True, timeout=20, **options)
                    try:
                        original.wait(timeout=10)
                    except subprocess.TimeoutExpired:
                        original.kill()
                        original.wait(timeout=5)
                watcher.join(timeout=2)
                original.stdout.close()
                original.stderr.close()


if __name__ == "__main__":
    unittest.main()
