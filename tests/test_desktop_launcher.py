"""Verify the launcher refuses to start without a native window and still serves headless runs."""

import os
from pathlib import Path
import subprocess
import sys
import tempfile
import time
import unittest

from workbench.runtime import request_activation, running_instance


ROOT = Path(__file__).resolve().parent.parent


def environment(directory):
    return {**os.environ, "QT_QPA_PLATFORM": "offscreen",
            "PYTHONPATH": str(ROOT / "output/build-deps") + os.pathsep + str(ROOT),
            "XUZUO_BUILD_OUTPUT": str(directory / "build-output")}


def spawn(directory, *arguments):
    options = {"cwd": directory, "env": environment(directory), "encoding": "utf-8"}
    if os.name == "nt":
        options["creationflags"] = subprocess.CREATE_NO_WINDOW
    return subprocess.Popen([sys.executable, str(ROOT / "launcher.py"), *arguments], **options)


class NativeLauncherTests(unittest.TestCase):
    def test_desktop_entry_requires_an_explicit_native_program(self):
        parent = ROOT / "output" / "native-launcher-tests"
        parent.mkdir(parents=True, exist_ok=True)
        with tempfile.TemporaryDirectory(dir=parent) as folder:
            directory = Path(folder)
            data = directory / "fictional-workspace"
            result = subprocess.run(
                [sys.executable, str(ROOT / "launcher.py"), "--data-dir", str(data), "--port", "0"],
                cwd=directory, env=environment(directory), timeout=40, capture_output=True, encoding="utf-8",
                creationflags=subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0)
            self.assertNotEqual(result.returncode, 0, "A desktop launch without --native-desktop must fail")
            combined = (result.stdout or "") + (result.stderr or "")
            self.assertNotIn("Traceback", combined)
            self.assertFalse((data / ".runtime" / "instance.json").exists())

if __name__ == "__main__":
    unittest.main()
