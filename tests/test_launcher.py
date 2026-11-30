import json
import os
from pathlib import Path
import socket
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from unittest.mock import patch

import launcher
from workbench.runtime import InstanceLease, default_data_directory, request_activation, running_instance
from workbench.version import APP_ID, VERSION


ROOT = Path(__file__).resolve().parent.parent
TEMP_ROOT = ROOT / "output" / "launcher-tests"


def child_options():
    options = {"cwd": ROOT, "encoding": "utf-8",
               "env": {**os.environ, "PYTHONPATH": str(ROOT), "PYTHONIOENCODING": "utf-8"}}
    if os.name == "nt":
        options["creationflags"] = subprocess.CREATE_NO_WINDOW
    return options


class LauncherTests(unittest.TestCase):
    def setUp(self):
        TEMP_ROOT.mkdir(parents=True, exist_ok=True)
        self.temporary = tempfile.TemporaryDirectory(dir=TEMP_ROOT)
        self.addCleanup(self.temporary.cleanup)
        self.directory = Path(self.temporary.name).resolve()
        self.assertTrue(self.directory.is_relative_to(TEMP_ROOT.resolve()))

    def test_default_data_is_per_user_and_not_the_resource_directory(self):
        with patch.dict(os.environ, {"LOCALAPPDATA": str(self.directory)}), \
             patch("workbench.runtime._configured_data_directory", return_value=None):
            self.assertEqual(default_data_directory(), self.directory / APP_ID)
        self.assertFalse((self.directory / APP_ID).exists())

    def test_workspace_lock_is_exclusive_and_released(self):
        lease = InstanceLease(self.directory)
        self.assertTrue(lease.acquire())
        self.addCleanup(lease.close)
        code = "from pathlib import Path; from workbench.runtime import InstanceLease; import sys; l=InstanceLease(Path(sys.argv[1])); print(l.acquire()); l.close()"
        blocked = subprocess.run([sys.executable, "-c", code, str(self.directory)], capture_output=True,
                                 timeout=10, **child_options())
        self.assertEqual(blocked.returncode, 0, blocked.stderr)
        self.assertEqual(blocked.stdout.strip(), "False")
        lease.close()
        allowed = subprocess.run([sys.executable, "-c", code, str(self.directory)], capture_output=True,
                                 timeout=10, **child_options())
        self.assertEqual(allowed.stdout.strip(), "True")

    def test_close_retries_transient_occupancy_for_every_owned_metadata_file(self):
        lease = InstanceLease(self.directory)
        self.assertTrue(lease.acquire())
        self.addCleanup(lease.close)
        lease.publish(4173)
        for name in ("stop.json", "activate.json"):
            (lease.runtime / name).write_text(json.dumps({"pid": lease.pid}), encoding="utf-8")
        attempts = {}
        original_unlink = Path.unlink

        def busy_once(path, *args, **kwargs):
            if path.parent == lease.runtime:
                attempts[path.name] = attempts.get(path.name, 0) + 1
                if attempts[path.name] == 1:
                    raise PermissionError("fixture metadata is briefly being read")
            return original_unlink(path, *args, **kwargs)

        with patch.object(Path, "unlink", busy_once):
            lease.close()
        self.assertEqual(attempts, {"instance.json": 2, "stop.json": 2, "activate.json": 2})
        self.assertTrue(all(not (lease.runtime / name).exists() for name in attempts))
        self.assertIsNone(lease.stream)

    def test_close_rechecks_metadata_owner_after_a_failed_unlink(self):
        lease = InstanceLease(self.directory)
        self.assertTrue(lease.acquire())
        self.addCleanup(lease.close)
        lease.publish(4173)
        marker = lease.runtime / "instance.json"
        original_unlink = Path.unlink
        attempted = []

        def replace_owner(path, *args, **kwargs):
            if path == marker:
                attempted.append(path)
                marker.write_text(json.dumps({"pid": lease.pid + 10000}), encoding="utf-8")
                raise PermissionError("fixture metadata changed during a read")
            return original_unlink(path, *args, **kwargs)

        with patch.object(Path, "unlink", replace_owner):
            lease.close()
        self.assertEqual(attempted, [marker])
        self.assertEqual(json.loads(marker.read_text(encoding="utf-8"))["pid"], lease.pid + 10000)
        self.assertIsNone(lease.stream)

    def test_persistent_metadata_occupancy_is_visible_and_releases_the_workspace_lock(self):
        lease = InstanceLease(self.directory)
        self.assertTrue(lease.acquire())
        lease.publish(4173)
        with patch.object(Path, "unlink", side_effect=PermissionError("fixture remains occupied")), \
             patch("workbench.runtime.time.monotonic", side_effect=[0, 0, 1]), \
             patch("workbench.runtime.time.sleep"):
            with self.assertRaises(PermissionError):
                lease.close()
        self.assertIsNone(lease.stream)
        self.assertTrue((lease.runtime / "instance.json").exists())
        replacement = InstanceLease(self.directory)
        self.assertTrue(replacement.acquire())
        replacement.close()

    @unittest.skipUnless(os.name == "nt", "requires Windows read-handle deletion semantics")
    def test_close_recovers_when_a_real_windows_metadata_reader_releases_its_handle(self):
        lease = InstanceLease(self.directory)
        self.assertTrue(lease.acquire())
        self.addCleanup(lease.close)
        lease.publish(4173)
        marker = lease.runtime / "instance.json"
        held = marker.open("r", encoding="utf-8")
        blocked = threading.Event()
        original_unlink = Path.unlink

        def observe_busy_reader(path, *args, **kwargs):
            try:
                return original_unlink(path, *args, **kwargs)
            except PermissionError:
                if path == marker:
                    blocked.set()
                raise

        def release_reader():
            blocked.wait(3)
            held.close()

        reader = threading.Thread(target=release_reader)
        reader.start()
        try:
            with patch.object(Path, "unlink", observe_busy_reader):
                lease.close()
            self.assertTrue(blocked.is_set())
            self.assertFalse(marker.exists())
        finally:
            blocked.set()
            reader.join(3)
            held.close()

    def test_discovery_contains_public_metadata_only(self):
        lease = InstanceLease(self.directory)
        self.assertTrue(lease.acquire())
        self.addCleanup(lease.close)
        value = lease.publish(4173)
        path = self.directory / ".runtime" / "instance.json"
        self.assertEqual(set(json.loads(path.read_text(encoding="utf-8"))), {"pid", "url", "version", "instance_id", "mode"})
        self.assertEqual(running_instance(self.directory, check=lambda url, identity: identity == lease.instance_id), value)
        self.assertIsNone(running_instance(self.directory, check=lambda url, identity: False))
        lease.close()
        self.assertFalse(path.exists())

    def test_discovery_rejects_external_or_credential_urls(self):
        runtime = self.directory / ".runtime"
        runtime.mkdir()
        for url in ("https://example.com", "http://user:secret@127.0.0.1:4173", "http://127.0.0.1:4173/?token=x"):
            with self.subTest(url=url):
                (runtime / "instance.json").write_text(json.dumps({"pid": 123, "url": url}), encoding="utf-8")
                self.assertIsNone(running_instance(self.directory, check=lambda value: True))

    def test_stop_requests_only_affect_current_owner(self):
        lease = InstanceLease(self.directory)
        self.assertTrue(lease.acquire())
        self.addCleanup(lease.close)
        stop = self.directory / ".runtime" / "stop.json"
        stop.write_text(json.dumps({"pid": -1}), encoding="utf-8")
        self.assertFalse(lease.stop_requested())
        stop.write_text(json.dumps({"pid": os.getpid(), "instance_id": "earlier"}), encoding="utf-8")
        self.assertFalse(lease.stop_requested())
        stop.write_text(json.dumps({"pid": os.getpid(), "instance_id": lease.instance_id}), encoding="utf-8")
        self.assertTrue(lease.stop_requested())

    def test_activation_is_consumed_only_by_current_owner(self):
        lease = InstanceLease(self.directory)
        self.assertTrue(lease.acquire())
        self.addCleanup(lease.close)
        activation = self.directory / ".runtime" / "activate.json"
        activation.write_text(json.dumps({"pid": -1}), encoding="utf-8")
        self.assertFalse(lease.consume_activation())
        activation.write_text(json.dumps({"pid": os.getpid(), "instance_id": lease.instance_id}), encoding="utf-8")
        self.assertTrue(lease.consume_activation())
        self.assertFalse(lease.consume_activation())

    def test_activation_request_targets_only_the_verified_instance(self):
        with patch("workbench.runtime.running_instance", return_value={"pid": os.getpid(), "instance_id": "a"*32, "mode": "desktop"}):
            with patch("ctypes.WinDLL", create=True):
                self.assertFalse(request_activation(self.directory, os.getpid() + 1))
                self.assertTrue(request_activation(self.directory, os.getpid()))
        activation = self.directory / ".runtime" / "activate.json"
        self.assertEqual(json.loads(activation.read_text(encoding="utf-8")), {"pid": os.getpid(), "instance_id": "a"*32})

    def test_launcher_has_no_browser_or_gui_import_in_headless_entry(self):
        self.assertNotIn("webbrowser", launcher.__dict__)
        self.assertNotIn("tkinter", launcher.__dict__)

    def test_occupied_preferred_port_uses_a_new_loopback_port(self):
        from http.server import HTTPServer, BaseHTTPRequestHandler

        occupied = socket.socket()
        occupied.bind(("127.0.0.1", 0))
        occupied.listen()
        self.addCleanup(occupied.close)
        port = occupied.getsockname()[1]
        created = launcher.create_server(self.directory, port,
                                          factory=lambda address, directory: HTTPServer(address, BaseHTTPRequestHandler))
        self.addCleanup(created.server_close)
        self.assertEqual(created.server_address[0], "127.0.0.1")
        self.assertNotEqual(created.server_address[1], port)

    def test_confirmed_headless_switch_acquires_the_workspace_before_opening_desktop(self):
        from http.server import BaseHTTPRequestHandler, HTTPServer
        from types import SimpleNamespace

        old = InstanceLease(self.directory)
        self.assertTrue(old.acquire())
        self.addCleanup(old.close)
        previous = old.publish(4173, headless=True)
        opened = []
        fake_desktop = self.directory / "fake-desktop.exe"
        fake_desktop.write_bytes(b"")

        def stop_owner(directory, *, expected_instance):
            self.assertEqual((directory, expected_instance), (self.directory, old.instance_id))
            old.close()
            return True

        def desktop(native, url, lease, stopped, thread, ready):
            active = running_instance(self.directory, check=lambda endpoint, identity: endpoint == url and identity == lease.instance_id)
            self.assertEqual(active["mode"], "desktop")
            self.assertIsNotNone(lease.stream)
            self.assertNotEqual(lease.instance_id, previous["instance_id"])
            opened.append(url)

        native_module = SimpleNamespace(run_native_desktop=desktop, native_executable=lambda path: path)
        args = launcher.arguments(["--native-desktop", str(fake_desktop), "--no-workers", "--data-dir", str(self.directory), "--port", "0"])
        with patch("launcher.wait_for_instance", return_value=previous),              patch("launcher.confirm_desktop_switch", return_value=True),              patch("launcher.request_stop", side_effect=stop_owner),              patch.dict(sys.modules, {"workbench.native_desktop": native_module}):
            self.assertEqual(launcher.run_application(args, lambda address, directory: HTTPServer(address, BaseHTTPRequestHandler)), 0)
        self.assertEqual(len(opened), 1)

    def test_headless_reuses_instance_and_stop_closes_server(self):
        runner = self.directory / "fake_app.py"
        runner.write_text('''import json
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import launcher
from workbench.version import APP_ID
class Handler(BaseHTTPRequestHandler):
    def log_message(self, *args): pass
    def do_GET(self):
        body=json.dumps({"service":APP_ID,"instance_id":self.server.instance_id}).encode()
        self.send_response(200);self.send_header("Content-Length",str(len(body)));self.end_headers();self.wfile.write(body)
class Server(ThreadingHTTPServer):
    def __init__(self,address,directory):
        super().__init__(address,Handler);self.directory=directory
    def server_close(self):
        super().server_close();(self.directory/"closed.txt").write_text("closed")
import sys
assert "desktop.window" not in sys.modules
raise SystemExit(launcher.run_application(launcher.arguments(),Server))
''', encoding="utf-8")
        data = self.directory / "isolated-data"
        command = [sys.executable, str(runner), "--headless", "--no-browser", "--data-dir", str(data), "--port", "0"]
        process = subprocess.Popen(command, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                   stderr=subprocess.PIPE, **child_options())
        self.addCleanup(lambda: process.kill() if process.poll() is None else None)
        try:
            deadline = time.monotonic() + 10
            running = None
            while time.monotonic() < deadline and process.poll() is None:
                running = running_instance(data)
                if running:
                    break
                time.sleep(0.05)
            self.assertIsNotNone(running)
            second = subprocess.run(command, capture_output=True, timeout=10, **child_options())
            self.assertEqual(second.returncode, 0, second.stderr)
            self.assertEqual(json.loads(second.stdout)["event"], "reused")
            self.assertEqual(json.loads(second.stdout)["pid"], process.pid)
            gui_args = launcher.arguments(["--data-dir", str(data)])
            with patch("launcher.confirm_desktop_switch", return_value=False) as offered:
                self.assertEqual(launcher.run_application(gui_args), 0)
            offered.assert_called_once()
            self.assertIsNone(process.poll())
            stop = subprocess.run([sys.executable, str(ROOT / "launcher.py"), "--headless", "--stop",
                                   "--data-dir", str(data)], capture_output=True, timeout=15, **child_options())
            diagnostic = stop.stdout + stop.stderr
            if stop.returncode:
                log = data / "logs" / "launcher.log"
                if log.exists():
                    diagnostic += log.read_text(encoding="utf-8")[-3000:]
            self.assertEqual(stop.returncode, 0, diagnostic)
            process.communicate(timeout=10)
            self.assertEqual(process.returncode, 0)
            self.assertTrue((data / "closed.txt").is_file())
            self.assertFalse((data / ".runtime" / "instance.json").exists())
            self.assertEqual(json.loads(stop.stdout)["event"], "stopped")
        finally:
            if process.poll() is None:
                process.kill()
                process.communicate(timeout=5)

    @unittest.skipUnless(os.name == "nt", "Windows exclusive socket policy")
    def test_workbench_listener_is_exclusive_and_health_identifies_its_instance(self):
        from server import WorkbenchServer
        from workbench.runtime import service_responds
        with WorkbenchServer(("127.0.0.1", 0), self.directory, start_workers=False) as service:
            self.assertEqual(service.socket.getsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR), 0)
            self.assertTrue(service.socket.getsockopt(socket.SOL_SOCKET, socket.SO_EXCLUSIVEADDRUSE))
            thread = threading.Thread(target=service.serve_forever, daemon=True)
            thread.start()
            try:
                url = f"http://127.0.0.1:{service.server_port}"
                self.assertTrue(service_responds(url, instance_id=service.instance_id))
                self.assertFalse(service_responds(url, instance_id="incorrect"))
            finally:
                service.shutdown()
                thread.join(2)


if __name__ == "__main__":
    unittest.main()
