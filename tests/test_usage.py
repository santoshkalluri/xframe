"""Plan usage: parsed from real event shapes, stored with its age, shown only when reported."""

import asyncio
import json
import re
import unittest

from helpers import ROOT, Sandbox
from test_app import plain_screen, ready, screen_text, send, until

from agents import claude, codex  # noqa: E402
from ui.app import XframeApp  # noqa: E402

FIXTURES = ROOT / "tests" / "fixtures"


def run_app(box, size, scenario):
    async def main():
        app = XframeApp(box.db, box.workspace)
        async with app.run_test(size=size) as pilot:
            await ready(pilot, app)
            await pilot.pause(0.3)
            return await scenario(pilot, app)
    return asyncio.run(main())


def colour_of(raw, text):
    """The SGR codes right before text in an ANSI screen dump."""
    match = re.search(r"\x1b\[([0-9;]*)m" + re.escape(text), raw)
    return match.group(1) if match else ""


class ParseTest(unittest.TestCase):
    def test_real_shapes(self):
        line = next(l for l in (FIXTURES / "claude_turn.jsonl").read_text().splitlines()
                    if "rate_limit_event" in l)
        from_claude = claude.usage_from(json.loads(line)["rate_limit_info"])
        self.assertEqual([(o["window"], o["percent"], o["status"]) for o in from_claude], [("7d", 1.0, "allowed")])
        from_codex = codex.usage_from(json.loads((FIXTURES / "codex_rate_limits_read.json").read_text())
                                 ["result"]["rateLimits"])
        self.assertEqual([(o["window"], o["percent"], o["plan"]) for o in from_codex], [("7d", 18.0, "pro")])

    def test_malformed_input_is_skipped(self):
        for bad in (None, "x", [], {"unifiedWindows": "x"}, {"unifiedWindows": {"seven_day": {"utilization": "a"}}},
                    {"unifiedWindows": {"seven_day": None}}, {"status": "allowed"}):
            self.assertEqual(claude.usage_from(bad), [])
        for bad in (None, 5, {"primary": "x"}, {"primary": {"usedPercent": None}}, {"secondary": [1]}):
            self.assertEqual(codex.usage_from(bad), [])
        self.assertEqual(codex.usage_from({"primary": {"usedPercent": 3}})[0]["window"], "primary")


class ShowTest(unittest.TestCase):
    def test_claude_number_after_a_turn_and_its_age_after_restart(self):
        with Sandbox(FAKE_CODEX_RATE="error") as box:
            async def first(pilot, app):
                before = plain_screen(app)
                await send(pilot, app, "hello")
                return before, plain_screen(app)
            before, after = run_app(box, (130, 34), first)
            # Step 10: never seen, nothing made up: the reason instead of a number.
            self.assertNotIn("% used", before)
            self.assertIn("Claude Code  ▱▱▱▱▱▱▱▱▱▱ no reading yet", before)
            self.assertIn("Claude Code  week ▰▱▱▱▱▱▱▱▱▱ 1% used", after.splitlines()[-1])
            with box.db:
                box.db.execute("UPDATE usage SET observed=observed-3*3600 WHERE agent='claude' AND window='7d'")

            async def later(pilot, app):
                app.composer.set_value("/usage")
                await pilot.press("enter")
                await until(pilot, lambda: "as each agent reports it" in plain_screen(app))
                return plain_screen(app)
            restarted = run_app(box, (146, 40), later)
            self.assertIn("Claude Code 2.1.331", restarted)
            self.assertIn("Claude Code  week ▰▱▱▱▱▱▱▱▱▱ 1% used", restarted.splitlines()[-1])
            self.assertRegex(restarted, r"Claude Code\s+week\s+▰▱{19}\s+1% used[^\n]*\bseen 3h ago\b")

    def test_codex_is_read_at_start_without_a_turn(self):
        with Sandbox(FAKE_CODEX_RATE="fivehour") as box:
            async def scenario(pilot, app):
                await until(pilot, lambda: "82% left" in plain_screen(app), timeout=10)
                app.ws.set_agent("codex")
                app.refresh_status()
                await pilot.pause(0.1)
                app.composer.set_value("/usage")
                await pilot.press("enter")
                await pilot.pause(0.2)
                return plain_screen(app)
            screen = run_app(box, (140, 40), scenario)
            self.assertIn("Codex 0.167.0 · gpt-6.2-astra · high effort", screen)
            self.assertRegex(screen, r"Codex\s+week\s+\S+\s+82% left")
            self.assertRegex(screen, r"5 hours\s+\S+\s+58% left")
            self.assertIn("plan pro", screen)
            self.assertIn("from Codex itself", screen)
            self.assertIn("not known yet, Claude reports it after its first turn", screen)   # nothing seen yet
            self.assertEqual(box.turn_calls(), [])                 # no turn was spent to learn it

    def test_thresholds(self):
        # The level colours: green under 50%, yellow from 50%, red from 80% (ui.theme.fill_style).
        # (no colours reported here: the terminal's own green, yellow and red slots)
        for util, expected in (("0.3", "32"), ("0.5", "33"), ("0.83", "31"), ("0.96", "31")):
            with self.subTest(util=util), Sandbox(FAKE_CODEX_RATE="error", FAKE_CLAUDE_UTIL=util) as box:
                async def scenario(pilot, app):
                    await send(pilot, app, "hello")
                    return screen_text(app)
                raw = run_app(box, (130, 34), scenario)
                percent = f"{float(util) * 100:.0f}%"
                codes = colour_of(raw, percent)
                self.assertIn(expected, codes.split(";"), codes)

    def test_limit_reached_is_said_plainly_with_the_reset_time(self):
        with Sandbox(FAKE_CODEX_RATE="limited") as box:
            async def scenario(pilot, app):
                await send(pilot, app, "go [fake:limit]")
                claude = plain_screen(app)
                app.ws.set_agent("codex")
                await send(pilot, app, "go [fake:limit]")
                return claude, plain_screen(app)
            claude, codex = run_app(box, (140, 40), scenario)
            self.assertRegex(claude, r"Claude Code's weekly usage limit is reached; it resets \w{3} \d\d:\d\d")
            self.assertRegex(codex, r"Codex's weekly usage limit is reached; it resets \w{3} \d\d:\d\d")
            self.assertIn("limit reached", codex.splitlines()[-1])

    def test_bad_usage_events_and_bad_app_server_answers_do_not_crash(self):
        with Sandbox(FAKE_CODEX_RATE="garbage") as box:
            async def scenario(pilot, app):
                await send(pilot, app, "go [fake:badusage]")
                return plain_screen(app)
            screen = run_app(box, (130, 34), scenario)
            self.assertIn("Odd usage events were skipped.", screen)
            rows = box.db.execute("SELECT agent, window, percent, resets_at FROM usage").fetchall()
            self.assertEqual([tuple(r) for r in rows], [("claude", "5h", 50.0, None)])


if __name__ == "__main__":
    unittest.main()
