"""C3: every piece of text is readable on real themes, checked by number (tools/contrast_check.py:
WCAG contrast of each character's colour as the terminal draws it against what is behind it)."""

import json
from pathlib import Path
import subprocess
import sys
import unittest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "tools"))

from palettes import PALETTES  # noqa: E402


def check(name, *flags):
    out = subprocess.run([sys.executable, str(ROOT / "tools/contrast_check.py"), name, *flags],
                         capture_output=True, text=True, timeout=300)
    lines = [line for line in out.stdout.splitlines() if line.startswith("{")]
    if not lines:
        raise AssertionError(f"contrast check for {name} did not finish: {out.stderr[-2000:]}")
    return json.loads(lines[-1])


class ReadableOnEveryTheme(unittest.TestCase):
    def test_terminal_reports_its_colours(self):
        """Every text, rule and mark: at least 3:1; normal text at least min(4.5, the theme's own)."""
        for name in PALETTES:
            with self.subTest(palette=name):
                result = check(name)
                self.assertGreater(result["pieces"], 300)          # the screens really were drawn
                self.assertEqual(result["failures"], [], result["worst"])

    def test_terminal_reports_nothing(self):
        """Then XFRAME knows no colour: all text but the theme's own red, green and yellow (whose
        contrast is the theme's choice) is in the normal text colour, readable everywhere."""
        for name in PALETTES:
            with self.subTest(palette=name):
                result = check(name, "--unreported")
                ours = [f for f in result["failures"] if "color(" not in f[2] and not any(
                    word in f[2] for word in ("red", "green", "yellow"))]
                self.assertEqual(ours, [], result["worst"])


if __name__ == "__main__":
    unittest.main()
