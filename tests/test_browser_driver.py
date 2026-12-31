"""The workbench resolves one browser driver and never imports a package directly."""

import os
import sys
from pathlib import Path
from types import ModuleType, SimpleNamespace
from unittest import TestCase
from unittest.mock import patch

from workbench import browser_driver


ROOT = Path(__file__).resolve().parents[1]


def fake_sync_api():
    module = ModuleType("playwright.sync_api")

    class Error(Exception):
        pass

    class TimeoutError(Exception):
        pass

    module.Error = Error
    module.TimeoutError = TimeoutError
    module.sync_playwright = lambda: "fake-driver"
    return module


class DriverSelectionTests(TestCase):
    def test_an_explicit_choice_is_obeyed(self):
        with patch.dict(os.environ, {"XUZUO_DRIVER": "playwright"}):
            self.assertEqual(browser_driver.selected_name(), "playwright")
        with patch.dict(os.environ, {"XUZUO_DRIVER": "patchright"}):
            self.assertEqual(browser_driver.selected_name(), "patchright")

    def test_an_unknown_choice_stops_the_service(self):
        with patch.dict(os.environ, {"XUZUO_DRIVER": "selenium"}):
            with self.assertRaises(browser_driver.DriverUnavailable) as caught:
                browser_driver.selected_name()
        self.assertIn("XUZUO_DRIVER", str(caught.exception))
        self.assertIn("selenium", str(caught.exception))

    def test_a_source_checkout_keeps_the_plain_driver(self):
        with patch.dict(os.environ, {}, clear=False):
            os.environ.pop("XUZUO_DRIVER", None)
            with patch.object(browser_driver, "_installed", return_value=True):
                self.assertEqual(browser_driver.selected_name(), "playwright")

    def test_a_packaged_build_prefers_the_patched_driver(self):
        with patch.dict(os.environ, {}, clear=False):
            os.environ.pop("XUZUO_DRIVER", None)
            packaged = SimpleNamespace(frozen=True)
            with patch.object(browser_driver, "sys", packaged), \
                    patch.object(browser_driver, "_installed", return_value=True):
                self.assertEqual(browser_driver.selected_name(), "patchright")
            with patch.object(browser_driver, "sys", packaged), \
                    patch.object(browser_driver, "_installed", return_value=False):
                self.assertEqual(browser_driver.selected_name(), "playwright")

    def test_availability_follows_the_selected_package(self):
        with patch.dict(os.environ, {"XUZUO_DRIVER": "patchright"}):
            with patch.object(browser_driver, "_installed", side_effect=lambda name: name == "playwright"):
                self.assertFalse(browser_driver.available())
                self.assertFalse(browser_driver.describe()["available"])
            with patch.object(browser_driver, "_installed", return_value=True):
                self.assertTrue(browser_driver.available())
                self.assertEqual(browser_driver.describe()["name"], "patchright")

    def test_a_missing_package_is_described_in_plain_words(self):
        with patch.dict(os.environ, {"XUZUO_DRIVER": "patchright"}):
            with patch.object(browser_driver, "_installed", return_value=False):
                described = browser_driver.describe()
        self.assertFalse(described["available"])
        self.assertIn("patchright", described["message"])


class DriverSurfaceTests(TestCase):
    def test_exception_types_belong_to_the_selected_package(self):
        module = fake_sync_api()
        with patch.dict(sys.modules, {"playwright.sync_api": module}), \
                patch.dict(os.environ, {"XUZUO_DRIVER": "playwright"}):
            self.assertIs(browser_driver.Error, module.Error)
            self.assertIs(browser_driver.TimeoutError, module.TimeoutError)
            self.assertEqual(browser_driver.sync_playwright(), "fake-driver")

    def test_the_api_module_is_resolved_on_every_call(self):
        first, second = fake_sync_api(), fake_sync_api()
        with patch.dict(os.environ, {"XUZUO_DRIVER": "playwright"}):
            with patch.dict(sys.modules, {"playwright.sync_api": first}):
                self.assertIs(browser_driver.sync_api(), first)
            with patch.dict(sys.modules, {"playwright.sync_api": second}):
                self.assertIs(browser_driver.sync_api(), second)


class SingleEntryPointTests(TestCase):
    def test_production_code_never_imports_a_driver_package_directly(self):
        offenders = []
        for path in [ROOT / "server.py", ROOT / "launcher.py", *sorted((ROOT / "workbench").glob("*.py"))]:
            if path.name == "browser_driver.py":
                continue
            text = path.read_text(encoding="utf-8")
            for marker in ("from playwright", "from patchright", "import playwright", "import patchright",
                           "find_spec(\"playwright\")", "find_spec(\"patchright\")"):
                if marker in text:
                    offenders.append(f"{path.name}: {marker}")
        self.assertEqual(offenders, [])
