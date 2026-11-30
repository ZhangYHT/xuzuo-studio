"""Static contracts for retaining the configured workspace during upgrades."""

from pathlib import Path
import hashlib
import json
import runpy
from tempfile import TemporaryDirectory
import unittest


INSTALLER = Path(__file__).resolve().parents[1] / "packaging/XuzuoStudio.iss"


class InstallerWorkspaceTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.source = INSTALLER.read_text(encoding="utf-8")

    def test_every_launch_entry_uses_the_workspace_parameter_function(self):
        icons = self.source.split("[Icons]", 1)[1].split("[Run]", 1)[0]
        entries = [line for line in icons.splitlines() if line.startswith("Name:")]
        self.assertEqual(len(entries), 3)
        for entry in entries:
            self.assertIn('Parameters: "{code:WorkspaceParameters', entry)
        run = self.source.split("[Run]", 1)[1].split("[Code]", 1)[0]
        self.assertIn('Parameters: "{code:WorkspaceParameters}"', run)

    def test_stop_keeps_workspace_selection_and_appends_its_flags(self):
        self.assertIn('Parameters: "{code:WorkspaceParameters|stop}"', self.source)
        self.assertIn("if Param = 'stop' then", self.source)
        self.assertIn("Result := Result + '--headless --stop';", self.source)

    def test_existing_workspace_is_read_from_the_application_registry_key(self):
        self.assertIn("RegQueryStringValue(HKCU, 'Software\\XuzuoStudio', 'DataDirectory', DataDirectory)", self.source)
        self.assertIn("IsAbsoluteDataDirectory(DataDirectory) then", self.source)
        self.assertNotIn("and DirExists(DataDirectory)", self.source)
        self.assertIn("Pos('\"', DataDirectory) = 0", self.source)

    def test_absolute_path_validation_covers_drive_and_unc_paths(self):
        self.assertIn("Copy(Value, 2, 2) = ':\\'", self.source)
        self.assertIn("Copy(Value, 1, 2) = '\\\\'", self.source)
        self.assertIn("(Separator > 1) and (Length(Tail) > Separator)", self.source)

    def test_quoted_paths_escape_trailing_backslashes(self):
        self.assertIn("if DataDirectory[Index] <> '\\' then", self.source)
        self.assertIn("QuotedDirectory := QuotedDirectory + '\\';", self.source)
        self.assertIn("Result := '--saved-workspace --data-dir \"' + QuotedDirectory + '\"';", self.source)

    def test_installer_does_not_embed_or_replace_the_business_workspace(self):
        self.assertNotIn("D:\\XuzuoStudioData", self.source)
        self.assertNotIn("business-acceptance-", self.source)
        self.assertNotIn("RegWrite", self.source)
        self.assertNotIn("[Registry]", self.source)

    def test_inventory_rejects_non_program_paths_and_hashes_each_retired_candidate(self):
        inventory = runpy.run_path(str(INSTALLER.with_name("installer_inventory.py")))
        for path in ("native/../outside.dll", "_internal/data/workbench.sqlite3", "native/profiles/account/Cookies",
                     "_internal/link:stream", "native/CON.txt", "settings.json"):
            with self.subTest(path=path), self.assertRaises(ValueError):
                inventory["program_path"](path)
        with TemporaryDirectory() as temp:
            stage = Path(temp)
            bundle = stage / "bundle"
            (bundle / "native").mkdir(parents=True)
            (bundle / "native/current.dll").write_bytes(b"current")
            previous = stage / "previous.json"
            previous.write_text(json.dumps({"application": "XuzuoStudio", "channel": "native-release",
                "artifacts": [{"name": "XuzuoStudio.exe", "sha256": "2" * 64}],
                "native_files": [{"path": "native/retired.dll", "sha256": "3" * 64}]}), encoding="utf-8")
            current, old = stage / "current.txt", stage / "old.txt"
            inventory["generate"](bundle, current, old, previous, "native-release")
            self.assertEqual(current.read_text(encoding="utf-8-sig").splitlines(),
                             [hashlib.sha256(b"current").hexdigest() + "|native\\current.dll"])
            self.assertIn("3" * 64 + "|native\\retired.dll", old.read_text(encoding="utf-8-sig").splitlines())
            with self.assertRaises(ValueError):
                inventory["generate"](bundle, current, old, previous, "native-candidate")

    def test_candidate_uses_separate_registration_and_keeps_workers_off(self):
        self.assertIn("AppId=XuzuoStudio\n", self.source)
        self.assertIn("AppMutex=Local\\XuzuoStudio\n", self.source)
        self.assertIn("AppId=XuzuoStudioNativeCandidate\n", self.source)
        self.assertIn("AppMutex=Local\\XuzuoStudioNativeCandidate\n", self.source)
        self.assertIn("DefaultDirName={localappdata}\\Programs\\XuzuoStudioNativeCandidate", self.source)
        self.assertIn("RegQueryStringValue(HKCU, 'Software\\XuzuoStudioNativeCandidate', 'DataDirectory', DataDirectory)", self.source)
        self.assertIn('#define ShortcutName "序作 原生候选"', self.source)
        self.assertIn("XuzuoStudio-Setup-{#AppVersion}-NativeCandidate-x64", self.source)
        self.assertIn("not FileExists(ExpandConstant('{app}\\_internal\\workbench\\native-candidate.marker'))", self.source)
        candidate_shortcut = self.source.rsplit("#ifdef NativeCandidate", 1)[1]
        self.assertIn("if Param <> 'stop' then", candidate_shortcut)
        self.assertIn("'{app}\\native\\Xuzuo.Desktop.exe'", candidate_shortcut)
        self.assertIn('" --no-workers', candidate_shortcut)


if __name__ == "__main__":
    unittest.main()
