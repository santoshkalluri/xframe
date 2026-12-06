"""Plan readings match the agent's CLI while the database keeps percent used."""
import asyncio
import os
import re
import subprocess
import sys
import time
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
sys.path.insert(0, str(Path(__file__).resolve().parent))

import usage
from agents.base import Status
from agents.codex import usage_from
from helpers import ROOT, Sandbox
from test_app import plain_screen, ready, send, until
from ui.app import XframeApp
from ui.items import footer_pieces, footer_usage, usage_bar, usage_entries
from ui.theme import Glyphs, meta_style


def reading(agent, used, *, status="allowed"):
    return Status(agent, {"codex": "Codex", "claude": "Claude Code"}[agent], True, "", [], [{
        "window": "7d", "percent": used, "resets_at": time.time() + 3600, "status": status,
        "plan": "pro", "observed": time.time(), "reset": False,
    }])


class FooterTest(unittest.TestCase):
    def test_every_shortening_step(self):
        status = [reading("claude", 61), reading("codex", 61)]
        glyphs = Glyphs(True)
        disk = {"used": 96, "free": 74e9, "change": 1.2e9}
        for extra, steps in ((None, [
            (True, True, False, False, True),
            (True, True, False, False, False),
            (True, False, False, False, False),
            (False, False, False, False, False),
            (False, False, False, True, False),
        ]), (disk, [
            (True, True, True, False, True),
            (True, True, True, False, True),
            (True, True, True, False, True),
            (True, True, True, False, True),
            (True, True, True, False, False),
            (True, True, False, False, False),
            (True, False, False, False, False),
            (False, False, False, False, False),
            (False, False, False, True, False),
        ])):
            forms = []
            if extra:
                status[0].usage.append(dict(status[0].usage[0], window="5h", reset=True))
                shortest = len("  Claude Code week 61%  5 hours reset · Codex week 39% left")
            else:
                shortest = len("  Claude Code  week 61% · Codex  week 39% left")
            for width in range(240, shortest - 1, -1):
                line = footer_usage(status, glyphs, width, disk=extra, simple=True).plain
                self.assertIn("39% left", line)
                self.assertLessEqual(len(line), width)
                normalized = " ".join(line.split())
                if normalized not in forms:
                    forms.append(normalized)
            self.assertEqual([
                ("▰" in line, "resets" in line, "disk" in line, " · Codex" in line, "simple on" in line)
                for line in forms
            ], steps)
            if extra:
                self.assertRegex(forms[0], r"resets \w{3} \d\d:\d\d")
                self.assertNotRegex(forms[1], r"\d\d:\d\d")
                self.assertIn("1.2 GB gone", forms[1])
                self.assertNotIn("gone", forms[2])
                self.assertIn("disk ▰", forms[2])
                self.assertIn("disk 74 GB free", forms[3])
            else:
                self.assertIn("Claude Code week ▰▰▰▰▰▰▱▱▱▱ 61% used", forms[0])
                self.assertTrue(forms[-1].startswith("Claude Code week 61% · Codex"))

    def test_codex_rounds_the_remaining_percent(self):
        for used, expected in ((61, "39% left"), (0, "100% left"),
                               (99.5, "0% left"), (98.5, "2% left"), (100, "limit reached")):
            with self.subTest(used=used):
                self.assertEqual(footer_pieces(reading("codex", used), Glyphs(True), 2).plain,
                                 f"Codex  week {expected}")

    def test_remaining_bar_and_used_colours(self):
        glyphs = Glyphs(True)
        for used, filled, report_filled, label, colour in (
            (5, 10, 19, "95%", "green"),
            (20, 8, 16, "80%", "green"),
            (39, 6, 12, "61%", "green"),
            (61, 4, 8, "39%", "green"),
            (80, 2, 4, "20%", "yellow"),
            (95, 1, 1, "5%", "red"),
            (100, 0, 0, "limit reached", "red"),
        ):
            with self.subTest(used=used):
                status = reading("codex", used)
                item = footer_pieces(status, glyphs, 1)
                self.assertIn(f"week {'▰' * filled}{'▱' * (10 - filled)} {label}", item.plain)
                for part in (label, "▰" if filled else "▱"):
                    start = item.plain.index(part)
                    self.assertIn(meta_style(colour), [
                        span.style for span in item.spans if span.start <= start < span.end
                    ])
                _, percent, level, _ = usage_entries(status, glyphs)[0]
                report_bar = usage_bar(glyphs, percent, level, 20, small=True, left=True)
                self.assertEqual(report_bar.plain, "▰" * report_filled + "▱" * (20 - report_filled))
                self.assertIn(meta_style(colour), [span.style for span in report_bar.spans if span.start == 0])
        limited = footer_pieces(reading("codex", 61, status="limited"), glyphs, 1)
        self.assertEqual(limited.plain, "Codex  week ▱▱▱▱▱▱▱▱▱▱ limit reached")
        self.assertIn(meta_style("red"), [span.style for span in limited.spans])
        claude = footer_pieces(reading("claude", 61), glyphs, 1)
        self.assertEqual(claude.plain, "Claude Code  week ▰▰▰▰▰▰▱▱▱▱ 61% used")


class UsageTest(unittest.TestCase):
    def test_usage_command_and_old_reading(self):
        with Sandbox(FAKE_CODEX_USED="61") as box:
            async def scenario():
                app = XframeApp(box.db, box.workspace)
                async with app.run_test(size=(146, 36)) as pilot:
                    await ready(pilot, app)
                    await until(pilot, lambda: bool(usage.latest(box.db, "codex")))
                    usage.store(box.db, "claude", reading("claude", 1).usage, "stream")
                    app.composer.set_value("/usage")
                    await pilot.press("enter")
                    await until(pilot, lambda: "as each agent reports it" in plain_screen(app))
                    screen = plain_screen(app)
                    self.assertRegex(screen, r"Codex\s+week\s+▰{8}▱{12}\s+39% left")
                    self.assertRegex(screen, r"Claude Code\s+week\s+\S+\s+1% used")
                    self.assertEqual(usage.latest(box.db, "codex")[0]["percent"], 61)
                    with box.db:
                        box.db.execute("UPDATE usage SET resets_at=? WHERE agent='codex'", (time.time() - 60,))
                    self.assertIn("it was 39% left before", app.usage_report()[0])
            asyncio.run(scenario())

    def test_full_screen_warning_and_limit_notices(self):
        warning = "Weekly limit: 20% left"
        with Sandbox(FAKE_CODEX_RATE="limited", FAKE_CODEX_LIMIT_WARNING=warning) as box:
            async def scenario():
                app = XframeApp(box.db, box.workspace)
                async with app.run_test(size=(146, 36)) as pilot:
                    await ready(pilot, app)
                    await until(pilot, lambda: bool(usage.latest(box.db, "codex")))
                    app.ws.set_agent("codex")
                    await send(pilot, app, "go [fake:limit]")
                    await until(pilot, lambda: "Codex" in plain_screen(app).splitlines()[-1])
                    screen = plain_screen(app)
                    self.assertIn(warning, screen)
                    self.assertRegex(screen, r"Codex's weekly usage limit is reached; it resets \w{3} \d\d:\d\d")
                    self.assertIn("Codex  week ▱▱▱▱▱▱▱▱▱▱ limit reached", screen.splitlines()[-1])
            asyncio.run(scenario())

    def test_credits_report_and_clear(self):
        with Sandbox(FAKE_CODEX_USED="61") as box:
            async def scenario():
                app = XframeApp(box.db, box.workspace)
                async with app.run_test(size=(146, 36)) as pilot:
                    await ready(pilot, app)
                    await until(pilot, lambda: bool(usage.latest(box.db, "codex")))
                    self.assertIn("credits 12,500", app.usage_report()[0])
                    self.assertNotIn("12,500", plain_screen(app).splitlines()[-1])
                    for shape, expected in (("unlimited", "credits unlimited"), ("none", None),
                                            ("balance", "credits 12,500"), ("hidden", None)):
                        with patch.dict(os.environ, FAKE_CODEX_CREDITS=shape):
                            self.assertTrue(await app.ws.refresh_usage("codex"))
                        lines = app.usage_report()[0].plain.splitlines()
                        credit_lines = [line.strip() for line in lines if "credits " in line]
                        self.assertEqual(credit_lines, [expected] if expected else [])
                    with box.db:
                        box.db.execute("DELETE FROM usage WHERE agent='codex'")
                    snapshot = {"credits": {"hasCredits": True, "unlimited": False, "balance": "12500.0000000000"}}
                    observations = usage_from(snapshot)
                    self.assertTrue(observations)
                    self.assertTrue(usage.store(box.db, "codex", observations, "stream"))
                    self.assertEqual(usage.latest(box.db, "codex"), [])
                    self.assertIn("credits 12,500", app.usage_report()[0])
            asyncio.run(scenario())

    def test_warning_and_limit_notice_in_plain_mode(self):
        with Sandbox(FAKE_CODEX_USED="80") as box:
            result = subprocess.run(
                [sys.executable, "-c", "import cli, sys; from pathlib import Path; "
                 "db, problem = cli.open_workspace_db(Path(sys.argv[1])); "
                 "assert db, problem; cli.interactive(db); db.close()", str(box.db_path)],
                input="/usage\n/codex\ngo [fake:limit]\n/exit\n",
                cwd=box.workspace, env={**os.environ, "XFRAME_PLAIN": "1", "PYTHONPATH": str(ROOT)},
                text=True, capture_output=True, timeout=25, check=True,
            )
            self.assertIn("agent: Codex", result.stdout)
            before, after = result.stdout.split("agent: Codex", 1)
            self.assertRegex(before, r"Codex\s+week 20% left")
            self.assertIn("credits 12,500", before)
            self.assertRegex(after, r"Codex's weekly usage limit is reached; it resets \w{3} \d\d:\d\d")
            self.assertNotIn("80% used", result.stdout)


if __name__ == "__main__":
    unittest.main()
