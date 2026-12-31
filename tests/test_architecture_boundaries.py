import ast
import re
import unittest
from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]
WORKBENCH = ROOT / "workbench"
ENTRYPOINT_BOUNDARY = {"server", "launcher", "packaging", "desktop_avalonia", "tests"}


class ArchitectureBoundaryTests(unittest.TestCase):
    def test_workbench_does_not_import_outer_layers(self):
        for path in sorted(WORKBENCH.glob("*.py")):
            tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
            for node in ast.walk(tree):
                names = []
                if isinstance(node, ast.Import):
                    names = [alias.name for alias in node.names]
                elif isinstance(node, ast.ImportFrom) and node.module:
                    names = [node.module]
                for name in names:
                    self.assertNotIn(name.split(".")[0], ENTRYPOINT_BOUNDARY,
                                     f"{path.name} imports outer layer {name}")

    def test_workbench_has_no_shell_execution(self):
        for path in sorted(WORKBENCH.glob("*.py")):
            source = path.read_text(encoding="utf-8")
            self.assertIsNone(re.search(r"\bshell\s*=\s*True\b", source),
                              f"{path.name} starts a shell command")
            self.assertIsNone(re.search(r"\b(?:eval|exec)\s*\(", source),
                              f"{path.name} evaluates dynamic code")

    def test_workbench_keeps_tls_verification_enabled(self):
        for path in sorted(WORKBENCH.glob("*.py")):
            source = path.read_text(encoding="utf-8")
            self.assertNotIn("CERT_NONE", source, f"{path.name} disabled TLS verification")
            self.assertNotIn("verify=False", source, f"{path.name} disabled TLS verification")

    def test_driver_packages_are_only_imported_by_the_driver_adapter(self):
        for path in sorted(WORKBENCH.glob("*.py")):
            if path.name == "browser_driver.py":
                continue
            source = path.read_text(encoding="utf-8")
            self.assertIsNone(re.search(r"^(?:from|import)\s+(?:playwright|patchright)\b", source, re.MULTILINE),
                              f"{path.name} imports the browser package directly")


if __name__ == "__main__":
    unittest.main()
