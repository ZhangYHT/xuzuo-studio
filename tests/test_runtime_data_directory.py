"""Resolve the application-owned Windows preference without changing registry."""

import os
from contextlib import redirect_stdout
import io
from pathlib import Path
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import MagicMock, patch

import launcher
from workbench.runtime import DataDirectoryError, default_data_directory, workspace_preference_path
from workbench.version import APP_ID, NATIVE_CANDIDATE_ID


class RuntimeDataDirectoryTests(unittest.TestCase):
    def registry(self, value, kind=1):
        registry = MagicMock()
        registry.HKEY_CURRENT_USER = object()
        registry.REG_SZ, registry.REG_EXPAND_SZ = 1, 2
        registry.QueryValueEx.return_value = value, kind
        registry.ExpandEnvironmentStrings.side_effect = lambda text: text
        return registry

    @unittest.skipUnless(os.name == "nt", "Windows path semantics")
    def test_valid_d_drive_preference_is_the_exact_default(self):
        registry = self.registry(r"D:\序作数据\业务空间")
        with patch.dict("sys.modules", {"winreg": registry}):
            self.assertEqual(default_data_directory(), Path(r"D:\序作数据\业务空间"))
        registry.OpenKey.assert_called_once_with(registry.HKEY_CURRENT_USER, r"Software\XuzuoStudio")
        registry.QueryValueEx.assert_called_once_with(registry.OpenKey.return_value.__enter__.return_value, "DataDirectory")
        registry.CreateKey.assert_not_called()
        registry.SetValueEx.assert_not_called()

    @unittest.skipUnless(os.name == "nt", "Windows path semantics")
    def test_candidate_resolves_its_own_registry_and_saved_location(self):
        registry = self.registry("")
        registry.OpenKey.side_effect = FileNotFoundError()
        appdata = Path(os.environ["LOCALAPPDATA"])
        with patch.dict("sys.modules", {"winreg": registry}), patch("workbench.runtime.is_native_candidate", return_value=True):
            self.assertEqual(default_data_directory(), appdata / NATIVE_CANDIDATE_ID)
            self.assertEqual(workspace_preference_path(), appdata / (NATIVE_CANDIDATE_ID + "-location") / "workspace.json")
        registry.OpenKey.assert_called_once_with(registry.HKEY_CURRENT_USER, rf"Software\{NATIVE_CANDIDATE_ID}")

    @unittest.skipUnless(os.name == "nt", "Windows path semantics")
    def test_only_missing_key_or_value_preserves_existing_user_default(self):
        expected = Path(os.environ["LOCALAPPDATA"]) / APP_ID
        for operation in ("OpenKey", "QueryValueEx"):
            registry = self.registry("")
            getattr(registry, operation).side_effect = FileNotFoundError()
            with self.subTest(operation=operation), patch.dict("sys.modules", {"winreg": registry}):
                self.assertEqual(default_data_directory(), expected)

    @unittest.skipUnless(os.name == "nt", "Windows path semantics")
    def test_existing_but_unreadable_key_or_value_stops_default_resolution(self):
        for operation in ("OpenKey", "QueryValueEx"):
            for error in (PermissionError(), OSError("generated registry failure")):
                registry = self.registry(r"D:\data")
                getattr(registry, operation).side_effect = error
                with self.subTest(operation=operation, error=type(error).__name__), \
                     patch.dict("sys.modules", {"winreg": registry}), self.assertRaises(DataDirectoryError) as raised:
                    default_data_directory()
                self.assertEqual(raised.exception.code, "data_directory_unreadable")
                self.assertIn("无法读取已保存数据位置", str(raised.exception))

    @unittest.skipUnless(os.name == "nt", "Windows path semantics")
    def test_empty_non_string_relative_and_invalid_paths_stop_resolution(self):
        values = ["", "  ", 42, b"D:\\data", [r"D:\data"], "relative", r"D:relative", r"\rooted",
                  "D:\\bad\0path", r"D:\bad?name", r"D:\bad|name", r"D:\NUL", "D:\\trailing. "]
        for value in values:
            with self.subTest(value=repr(value)), patch.dict("sys.modules", {"winreg": self.registry(value)}), \
                 self.assertRaises(DataDirectoryError) as raised:
                default_data_directory()
            self.assertEqual(raised.exception.code, "data_directory_invalid")

    @unittest.skipUnless(os.name == "nt", "Windows path semantics")
    def test_non_string_registry_type_stops_resolution(self):
        with patch.dict("sys.modules", {"winreg": self.registry(r"D:\data", 3)}), self.assertRaises(DataDirectoryError):
            default_data_directory()

    @unittest.skipUnless(os.name == "nt", "Windows path semantics")
    def test_expandable_registry_value_is_expanded_before_validation(self):
        registry = self.registry(r"%XUZUO_TEST_DRIVE%\序作数据", 2)
        registry.ExpandEnvironmentStrings.side_effect = lambda text: r"D:\序作数据"
        with patch.dict("sys.modules", {"winreg": registry}):
            self.assertEqual(default_data_directory(), Path(r"D:\序作数据"))

    @unittest.skipUnless(os.name == "nt", "Windows path semantics")
    def test_explicit_command_line_directory_takes_precedence(self):
        registry = self.registry(r"D:\configured")
        registry.OpenKey.side_effect = PermissionError()
        with patch.dict("sys.modules", {"winreg": registry}):
            args = launcher.arguments(["--headless", "--data-dir", r"D:\explicit"])
        self.assertEqual(args.data_dir, Path(r"D:\explicit"))
        registry.OpenKey.assert_not_called()

    @unittest.skipUnless(os.name == "nt", "Windows path semantics")
    def test_missing_registry_module_stops_resolution(self):
        with patch.dict("sys.modules", {"winreg": None}), self.assertRaises(DataDirectoryError) as raised:
            default_data_directory()
        self.assertEqual(raised.exception.code, "registry_unavailable")

    @unittest.skipUnless(os.name == "nt", "Windows path semantics")
    def test_expansion_failure_is_not_misclassified_as_a_missing_preference(self):
        for error in (FileNotFoundError(), PermissionError(), ValueError("generated expansion failure")):
            registry = self.registry(r"%TASK_DRIVE%\data", 2)
            registry.ExpandEnvironmentStrings.side_effect = error
            with self.subTest(error=type(error).__name__), patch.dict("sys.modules", {"winreg": registry}), \
                 self.assertRaises(DataDirectoryError):
                default_data_directory()

    def test_argument_parsing_defers_default_resolution(self):
        with patch("launcher.default_data_directory", side_effect=AssertionError("must not read defaults during parse")):
            args = launcher.arguments(["--headless"])
        self.assertIsNone(args.data_dir)

    def test_help_and_version_do_not_read_the_registry(self):
        for argument in ("--help", "--version"):
            with self.subTest(argument=argument), \
                 patch("launcher.default_data_directory", side_effect=AssertionError("help must not read registry")) as default, \
                 redirect_stdout(io.StringIO()), self.assertRaises(SystemExit) as exited:
                launcher.main([argument])
            self.assertEqual(exited.exception.code, 0)
            default.assert_not_called()

    @unittest.skipUnless(os.name == "nt", "Windows registry and native error handling")
    def test_main_does_not_create_a_fallback_workspace_for_unreadable_saved_location(self):
        root = Path(__file__).resolve().parents[1] / "output/tests"
        root.mkdir(parents=True, exist_ok=True)
        with tempfile.TemporaryDirectory(prefix="directory-error-", dir=root) as temporary:
            fallback = Path(temporary) / "uncreated-local-appdata"
            registry = self.registry(r"D:\configured")
            registry.QueryValueEx.side_effect = PermissionError("generated registry refusal")
            with patch.dict("sys.modules", {"winreg": registry}), \
                 patch.dict(os.environ, {"LOCALAPPDATA": str(fallback), "QT_QPA_PLATFORM": ""}), \
                 patch("launcher.InstanceLease") as lease, patch("launcher.create_server") as server, \
                 patch("launcher.configure_logging") as logs, patch("launcher.emit") as emit, \
                 patch("ctypes.windll.user32.MessageBoxW") as dialog:
                self.assertEqual(launcher.main([]), 1)
            lease.assert_not_called()
            server.assert_not_called()
            logs.assert_not_called()
            self.assertFalse(fallback.exists())
            self.assertIn("无法读取已保存数据位置", emit.call_args.kwargs["message"])
            self.assertEqual(emit.call_args.kwargs["code"], "data_directory_unreadable")
            self.assertIn("无法读取已保存数据位置", dialog.call_args.args[1])

    def test_explicit_recovery_directory_bypasses_failed_default_read(self):
        explicit = Path(__file__).resolve().parents[1] / "output/tests/recovery-not-created"
        with patch("launcher.default_data_directory", side_effect=DataDirectoryError("data_directory_unreadable")) as default, \
             patch("launcher.request_stop", return_value=False) as stop, patch("launcher.emit"):
            self.assertEqual(launcher.main(["--headless", "--stop", "--data-dir", str(explicit)]), 0)
        default.assert_not_called()
        stop.assert_called_once_with(explicit.resolve())

    def test_headless_directory_error_does_not_open_a_native_window(self):
        with patch("launcher.default_data_directory", side_effect=DataDirectoryError("registry_unavailable")), \
             patch("launcher.emit") as emit, patch.dict(os.environ, {"QT_QPA_PLATFORM": ""}), \
             patch("ctypes.windll", create=True) as windows:
            self.assertEqual(launcher.main(["--headless"]), 1)
        windows.user32.MessageBoxW.assert_not_called()
        self.assertEqual(emit.call_args.kwargs["code"], "registry_unavailable")

    def test_unexpected_default_failure_keeps_the_generic_safe_message(self):
        with patch("launcher.default_data_directory", side_effect=RuntimeError("generated private exception text")), \
             patch("launcher.emit") as emit:
            self.assertEqual(launcher.main(["--headless"]), 1)
        self.assertNotIn("generated private", emit.call_args.kwargs["message"])
        self.assertIn("工作台未能启动", emit.call_args.kwargs["message"])

    def test_other_platforms_keep_the_existing_default_without_registry_access(self):
        registry = self.registry("ignored")
        platform = SimpleNamespace(name="posix", environ={"LOCALAPPDATA": str(Path.cwd() / "output/fake-local")})
        with patch("workbench.runtime.os", platform), patch.dict("sys.modules", {"winreg": registry}):
            self.assertEqual(default_data_directory(), Path(platform.environ["LOCALAPPDATA"]) / APP_ID)
        registry.OpenKey.assert_not_called()


if __name__ == "__main__":
    unittest.main()
