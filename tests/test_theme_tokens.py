"""Guard the design-token vocabulary used by the Avalonia XAML."""

import re
import unittest
from pathlib import Path

DESKTOP = Path(__file__).resolve().parents[1] / "desktop_avalonia"
TOKENS = DESKTOP / "Theme" / "Tokens.axaml"
KEY = re.compile(r'x:Key="([A-Za-z0-9_.]+)"')
USAGE = re.compile(r"\{DynamicResource\s+([A-Za-z0-9_.]+)\s*\}")
PALETTE = re.compile(r'<ResourceDictionary x:Key="(Light|Dark)">(.*?)</ResourceDictionary>', re.S)


def palettes():
    text = TOKENS.read_text(encoding="utf-8")
    return {name: set(KEY.findall(body)) for name, body in PALETTE.findall(text)}


class ThemeTokenTests(unittest.TestCase):
    def test_every_dynamic_resource_used_by_xaml_is_defined(self):
        # A missing key leaves the property at its default, and a Border whose
        # Background resolves to null stops being hit-testable, so the hover
        # state of the control flickers on and off at render rate.
        defined = set().union(*palettes().values())
        missing = []
        for source in sorted(DESKTOP.rglob("*.axaml")):
            for number, line in enumerate(source.read_text(encoding="utf-8").splitlines(), 1):
                for key in USAGE.findall(line):
                    if key not in defined:
                        missing.append(f"{source.relative_to(DESKTOP)}:{number} uses {{{{{key}}}}}")
        self.assertEqual(missing, [], "Undefined {DynamicResource} keys:\n" + "\n".join(missing))

    def test_light_and_dark_palettes_define_the_same_keys(self):
        themes = palettes()
        self.assertEqual(themes["Light"] - themes["Dark"], set(), "Light-only tokens")
        self.assertEqual(themes["Dark"] - themes["Light"], set(), "Dark-only tokens")

    def test_hover_surfaces_exist(self):
        themes = palettes()
        for name in ("SurfaceContainerHigh", "SurfaceHigh", "SurfaceHighest"):
            for theme, keys in themes.items():
                self.assertIn(name, keys, f"{theme} palette is missing {name}")
