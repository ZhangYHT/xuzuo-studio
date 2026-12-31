"""Verify the supervised in-app update handoff and the detached installer helper."""

import base64
from collections import deque
import io
import os
from pathlib import Path
import shutil
import subprocess
import sys
from tempfile import TemporaryDirectory
import time
from threading import Event, Thread
import unittest
from unittest.mock import Mock, patch

import launcher
from workbench import native_desktop, update_installer
from workbench.version import VERSION


ROOT = Path(__file__).resolve().parents[1]
NAME = f"XuzuoStudio-Setup-{VERSION}-NativeRelease-x64.exe"
REQUEST = "update-install "


def remove_temporary(temporary):
    """Windows can still hold the copied executable for a moment after a helper exits."""
    for _ in range(40):
        try:
            temporary.cleanup()
            return
        except OSError:
            time.sleep(0.25)


class UpdateInstallerTests(unittest.TestCase):
    def setUp(self):
        self.temporary = TemporaryDirectory(prefix="xuzuo-update-")
        self.addCleanup(remove_temporary, self.temporary)
        self.root = Path(self.temporary.name).resolve()
        self.local = self.root / "local"
        self.local.mkdir()
        patcher = patch.dict(os.environ, {"LOCALAPPDATA": str(self.local)})
        patcher.start()
        self.addCleanup(patcher.stop)
        self.installer = self.local / "XuzuoStudio" / "updates" / VERSION / NAME
        self.installer.parent.mkdir(parents=True)
        self.installer.write_bytes(b"Generated installer fixture, never executed by these tests.")

    def request_line(self, path=None):
        payload = str(path if path is not None else self.installer).encode("utf-8")
        return REQUEST + base64.b64encode(payload).decode("ascii")

    def test_protocol_lines_match_the_desktop_client(self):
        self.assertEqual(update_installer.UPDATE_REQUEST_PREFIX, "update-install ")
        self.assertEqual(update_installer.UPDATE_INSTALL_ACCEPTED, "update-install-accepted")
        self.assertEqual(update_installer.UPDATE_INSTALL_REJECTED, "update-install-rejected")
        self.assertEqual(update_installer.UPDATE_INSTALL_CANCEL, "update-install-cancel")

    def test_request_lines_carry_the_exact_installer_path(self):
        self.assertEqual(update_installer.decode_request(self.request_line()), str(self.installer))
        self.assertIsNone(update_installer.decode_request("ready"))
        self.assertIsNone(update_installer.decode_request(REQUEST + "@@@"))
        installer, seen = update_installer.accept_request(self.request_line())
        self.assertTrue(seen)
        self.assertEqual(installer, self.installer.resolve())
        rejected, seen = update_installer.accept_request(self.request_line(self.root / "installer.exe"))
        self.assertTrue(seen)
        self.assertIsNone(rejected)
        self.assertEqual(update_installer.accept_request("ready"), (None, False))

    def test_only_official_release_installers_in_the_update_cache_are_accepted(self):
        self.assertEqual(update_installer.validate_installer(self.installer), self.installer.resolve())
        outside = self.root / NAME
        outside.write_bytes(b"Generated outside the update cache")
        self.assertIsNone(update_installer.validate_installer(outside))
        candidate = self.installer.with_name(NAME.replace("NativeRelease", "NativeCandidate"))
        candidate.write_bytes(b"Generated candidate edition marker")
        self.assertIsNone(update_installer.validate_installer(candidate))
        wrong_folder = self.installer.parent.parent / "9.9.9" / NAME
        wrong_folder.parent.mkdir(parents=True)
        wrong_folder.write_bytes(b"Generated installer in the wrong version folder")
        self.assertIsNone(update_installer.validate_installer(wrong_folder))
        self.assertIsNone(update_installer.validate_installer(self.installer.parent / "installer.exe"))
        self.assertIsNone(update_installer.validate_installer(self.installer.parent / "missing.exe"))
        renamed = self.installer.with_name("XuzuoStudio-Setup-0.0.1-NativeRelease-x64.exe")
        renamed.write_bytes(b"Generated installer with a mismatched version")
        self.assertIsNone(update_installer.validate_installer(renamed))

    def test_helper_script_is_ascii_and_waits_before_a_silent_install(self):
        script = update_installer.HELPER_SCRIPT
        self.assertTrue(script.isascii())
        for token in ('/SILENT', '/SUPPRESSMSGBOXES', '/NORESTART', '/LOG=', '"%INSTALLER%"',
                      'start "" "%RESTART%"', 'tasklist', '"%WAIT_PID%"'):
            self.assertIn(token, script)
        self.assertLess(script.index(":wait_loop"), script.index(":ready"))
        self.assertLess(script.index(":ready"), script.index(":restart"))
        self.assertNotIn("--force", script)

    def test_schedule_writes_the_helper_and_detaches_without_running_it(self):
        spawn = Mock()
        restart = [sys.executable, str(ROOT / "launcher.py"), "--saved-workspace",
                   "--data-dir", "D:\\文稿\\序作"]
        result = update_installer.schedule_update(self.installer, restart=restart, wait_pid=4242, spawn=spawn)
        spawn.assert_called_once()
        args, kwargs = spawn.call_args
        self.assertEqual(args[0][:3], [os.environ.get("COMSPEC", "cmd.exe"), "/d", "/c"])
        helper = Path(args[0][3])
        self.assertEqual(helper, self.installer.parent / update_installer.HELPER_NAME)
        self.assertEqual(helper.read_text(encoding="ascii").count("\n"), helper.read_bytes().count(b"\n"))
        self.assertIn(b"\r\n", helper.read_bytes())
        environment = kwargs["env"]
        self.assertEqual(environment["XUZUO_UPDATE_INSTALLER"], str(self.installer.resolve()))
        self.assertEqual(environment["XUZUO_UPDATE_WAIT_PID"], "4242")
        self.assertEqual(environment["XUZUO_UPDATE_RESTART"], restart[0])
        self.assertIn("launcher.py", environment["XUZUO_UPDATE_RESTART_ARGS"])
        self.assertIn("--saved-workspace", environment["XUZUO_UPDATE_RESTART_ARGS"])
        self.assertEqual(kwargs["cwd"], str(self.installer.parent))
        self.assertEqual(kwargs["stdin"], subprocess.DEVNULL)
        self.assertTrue(kwargs["creationflags"] & getattr(subprocess, "CREATE_NO_WINDOW", 0))
        self.assertEqual(result["installer"], str(self.installer.resolve()))
        self.assertEqual(result["helper"], str(helper))

    @unittest.skipUnless(os.name == "nt", "executes the generated Windows helper")
    def test_generated_helper_waits_installs_and_restarts(self):
        # A real executable stands in for the signed installer; the helper must run it,
        # ignore its silent-install arguments safely, and then reopen the app command.
        shutil.copyfile(os.environ.get("COMSPEC", "C:\\Windows\\System32\\cmd.exe"), self.installer)
        exited = subprocess.Popen([sys.executable, "-c", "pass"])
        exited.wait(timeout=30)
        marker = self.root / "restart-marker.txt"
        restart = [sys.executable, "-c",
                   "import pathlib,sys; pathlib.Path(sys.argv[1]).write_text('restarted', encoding='utf-8')",
                   str(marker)]
        result = update_installer.schedule_update(self.installer, restart=restart, wait_pid=exited.pid)
        self.assertTrue(Path(result["helper"]).is_file())
        deadline = time.monotonic() + 30
        while not marker.exists() and time.monotonic() < deadline:
            time.sleep(0.1)
        self.assertTrue(marker.exists(), "The helper must reopen the app after the installer runs")
        self.assertEqual(marker.read_text(encoding="utf-8"), "restarted")

    def test_unsafe_installers_are_never_scheduled(self):
        spawn = Mock()
        for path in (self.root / "installer.exe", self.installer.parent / "installer.exe",
                     self.installer.parent.parent / "9.9.9" / NAME):
            with self.subTest(path=path):
                with self.assertRaises(ValueError):
                    update_installer.schedule_update(path, spawn=spawn)
        spawn.assert_not_called()

    def test_restart_command_reuses_the_launcher_arguments(self):
        with patch.object(sys, "frozen", True, create=True), patch.object(
                sys, "argv", ["C:\\app\\XuzuoStudio.exe", "--saved-workspace", "--data-dir", "D:\\数据"]):
            self.assertEqual(update_installer.restart_command(),
                             [sys.executable, "--saved-workspace", "--data-dir", "D:\\数据"])
        with patch.object(sys, "frozen", False, create=True), patch.object(
                sys, "argv", ["launcher.py", "--saved-workspace", "--data-dir", "D:\\数据"]):
            command = update_installer.restart_command()
            self.assertEqual(command[0], sys.executable)
            self.assertEqual(Path(command[1]).name, "launcher.py")
            self.assertEqual(command[2:], ["--saved-workspace", "--data-dir", "D:\\数据"])


class NativeDesktopUpdateRequestTests(unittest.TestCase):
    def setUp(self):
        self.temporary = TemporaryDirectory(prefix="xuzuo-native-update-")
        self.addCleanup(remove_temporary, self.temporary)
        self.root = Path(self.temporary.name).resolve()
        local = self.root / "local"
        local.mkdir()
        self.installer = local / "XuzuoStudio" / "updates" / VERSION / NAME
        self.installer.parent.mkdir(parents=True)
        self.installer.write_bytes(b"Generated installer fixture")
        self.environment = patch.dict(os.environ, {"LOCALAPPDATA": str(local)})
        self.environment.start()
        self.addCleanup(self.environment.stop)
        self.desktop = self.root / "native" / "Xuzuo.Desktop.exe"
        self.desktop.parent.mkdir()
        self.desktop.write_bytes(b"Generated desktop fixture")
        self.lease = Mock(instance_id="fixture-instance", stop_requested=Mock(return_value=False),
                          consume_activation=Mock(return_value=False))
        self.server = Mock()
        self.server.is_alive.return_value = True

    def fake_child(self, lines):
        class Child:
            def __init__(self):
                self.stdout = self
                self.stdin = io.StringIO()
                self._lines = deque(lines)
                self.done = Event()
                self.poll_calls = 0

            def __iter__(self):
                while self._lines:
                    yield self._lines.popleft()
                self.done.set()

            def __enter__(self):
                return self

            def __exit__(self, *exc):
                return False

            def poll(self):
                self.poll_calls += 1
                return 0 if self.poll_calls > 2 and self.done.is_set() else None

            def wait(self, timeout=None):
                return 0

            def terminate(self):
                pass

        return Child()

    def test_verified_request_is_acknowledged_and_returned(self):
        line = REQUEST + base64.b64encode(str(self.installer).encode("utf-8")).decode("ascii")
        child = self.fake_child(["ready\n", line + "\n"])
        ready = Mock()
        with patch("workbench.native_desktop.subprocess.Popen", return_value=child) as popen:
            pending = native_desktop.run_native_desktop(self.desktop, "http://127.0.0.1:1", self.lease, Event(),
                                                        self.server, ready)
        ready.assert_called_once()
        self.assertEqual(pending, self.installer.resolve())
        self.assertEqual(child.stdin.getvalue(), update_installer.UPDATE_INSTALL_ACCEPTED + "\n")
        command = popen.call_args.args[0]
        self.assertEqual(command[0], str(self.desktop))
        self.assertIn("--supervised", command)
        self.assertEqual(popen.call_args.kwargs["env"]["XUZUO_INSTANCE_ID"], "fixture-instance")

    def test_cancelled_request_is_withdrawn_before_exit(self):
        line = REQUEST + base64.b64encode(str(self.installer).encode("utf-8")).decode("ascii")
        child = self.fake_child(["ready\n", line + "\n", update_installer.UPDATE_INSTALL_CANCEL + "\n"])
        with patch("workbench.native_desktop.subprocess.Popen", return_value=child):
            pending = native_desktop.run_native_desktop(self.desktop, "http://127.0.0.1:1", self.lease, Event(),
                                                        self.server, Mock())
        self.assertIsNone(pending)
        self.assertEqual(child.stdin.getvalue(),
                         update_installer.UPDATE_INSTALL_ACCEPTED + "\n")

    def test_untrusted_request_is_rejected_and_never_returned(self):
        outside = self.root / "installer.exe"
        outside.write_bytes(b"Generated installer outside the update cache")
        line = REQUEST + base64.b64encode(str(outside).encode("utf-8")).decode("ascii")
        child = self.fake_child(["ready\n", line + "\n"])
        with patch("workbench.native_desktop.subprocess.Popen", return_value=child):
            pending = native_desktop.run_native_desktop(self.desktop, "http://127.0.0.1:1", self.lease, Event(),
                                                        self.server, Mock())
        self.assertIsNone(pending)
        self.assertEqual(child.stdin.getvalue(), update_installer.UPDATE_INSTALL_REJECTED + "\n")


class LauncherUpdateScheduleTests(unittest.TestCase):
    def setUp(self):
        self.temporary = TemporaryDirectory(prefix="xuzuo-launcher-update-")
        self.addCleanup(remove_temporary, self.temporary)
        self.root = Path(self.temporary.name).resolve()
        self.local = self.root / "local"
        self.local.mkdir()
        patcher = patch.dict(os.environ, {"LOCALAPPDATA": str(self.local)})
        patcher.start()
        self.addCleanup(patcher.stop)
        self.installer = self.local / "XuzuoStudio" / "updates" / VERSION / NAME
        self.installer.parent.mkdir(parents=True)
        self.installer.write_bytes(b"Generated installer fixture")
        self.workspace = self.root / "fictional-workspace"
        self.desktop = self.root / "native" / "Xuzuo.Desktop.exe"
        self.desktop.parent.mkdir()
        self.desktop.write_bytes(b"Generated desktop fixture")

    def run_launcher(self, scheduled, error=None):
        server = Mock(server_address=("127.0.0.1", 12345))
        signal = Event()
        server.serve_forever.side_effect = lambda **_: signal.wait(5)
        server.shutdown.side_effect = signal.set
        server.store.prepare_native_handoff.return_value = 0
        args = launcher.arguments(["--native-desktop", str(self.desktop), "--data-dir", str(self.workspace),
                                   "--port", "0"])
        schedule = Mock(return_value={"installer": str(self.installer)}, side_effect=error)
        with patch("launcher.create_server", return_value=server), patch("launcher.InstallationGuard"), \
                patch("launcher._configured_data_directory", return_value=None), \
                patch("launcher.emit") as emit, \
                patch("workbench.native_desktop.run_native_desktop", return_value=self.installer), \
                patch("launcher.update_installer.schedule_update", schedule):
            code = launcher.run_application(args)
        return code, emit, schedule

    def test_requested_update_is_scheduled_after_the_workspace_is_released(self):
        code, emit, schedule = self.run_launcher(None)
        self.assertEqual(code, 0)
        schedule.assert_called_once_with(self.installer)
        events = [call.args[0] for call in emit.call_args_list]
        self.assertEqual(events, ["ready", "closed", "update_scheduled"])

    def test_schedule_failure_is_reported_without_failing_the_exit(self):
        code, emit, schedule = self.run_launcher(None, error=OSError("fixture cannot spawn"))
        self.assertEqual(code, 0)
        schedule.assert_called_once_with(self.installer)
        events = [call.args[0] for call in emit.call_args_list]
        self.assertEqual(events, ["ready", "closed", "update_schedule_error"])


if __name__ == "__main__":
    unittest.main()
