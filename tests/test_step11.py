"""Step 11: the opening (boot lines from the real checks, a banner that decodes, a different
banner each launch, a facts block, a tip)."""

import asyncio
import os
import random
import re
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from helpers import Sandbox

from test_app import ready, until  # noqa: E402
from ui import banners  # noqa: E402

TIP = "ctrl+t opens the agent's own terminal on the same chat"


def welcome_text(app):
    return app.welcome.render().plain


def run_app(box, scenario, animated=True, size=(120, 34)):
    from ui.app import XframeApp

    async def main():
        if animated:
            os.environ.pop("XFRAME_NO_ANIMATION", None)
        else:
            os.environ["XFRAME_NO_ANIMATION"] = "1"
        with mock.patch.object(banners, "tip", lambda rng=None: TIP):
            app = XframeApp(box.db, box.workspace)
            async with app.run_test(size=size) as pilot:
                await ready(pilot, app)
                return await scenario(pilot, app)
    return asyncio.run(main())


class Opening(unittest.TestCase):
    def test_any_key_skips_and_is_kept(self):
        with Sandbox(XFRAME_BANNER="led") as box:
            async def scenario(pilot, app):
                playing = app.welcome.intro is not None
                await pilot.press("h", "i")
                await pilot.pause(0.1)
                return playing, app.welcome.intro, app.composer.text
            playing, intro, typed = run_app(box, scenario)
            self.assertTrue(playing, "the opening was not playing when the keys came")
            self.assertIsNone(intro)                          # skipped at once
            self.assertEqual(typed, "hi")                     # and the keys are in the input

    def test_the_end_is_exactly_the_static_welcome(self):
        for name in banners.NAMES:
            with self.subTest(banner=name):
                async def settled(pilot, app):
                    await until(pilot, lambda: app.welcome.intro is None and all(
                        s.state != "checking" for s in app.welcome.facts["agents"]), timeout=30)
                    await pilot.pause(0.3)
                    return welcome_text(app)
                with Sandbox(XFRAME_BANNER=name) as box:
                    animated = run_app(box, settled)
                with Sandbox(XFRAME_BANNER=name) as box:
                    static = run_app(box, settled, animated=False)
                self.assertEqual(re.sub(r"xframe-test-\w+", "X", animated), re.sub(r"xframe-test-\w+", "X", static))
                self.assertIn("AGENT ORCHESTRATION FRAMEWORK", static)
                self.assertIn(f"tip        {TIP}", static)

    def test_boot_lines_are_the_real_checks(self):
        with Sandbox(XFRAME_BANNER="solid", FAKE_CODEX_LOGIN="out") as box:
            async def scenario(pilot, app):
                current = app.welcome.intro
                await until(pilot, lambda: len(current.boot) >= 3, timeout=30)
                return list(current.boot)
            boot = run_app(box, scenario)
            self.assertEqual(boot[0], ("[+]", "state", "ready", "ok"))
            by_name = {name: (mark, words) for mark, name, words, _ in boot}
            self.assertEqual(by_name["Claude Code"], ("[+]", "2.1.331 · ready"))
            self.assertEqual(by_name["Codex"][0], "[!]")
            self.assertIn("not logged in", by_name["Codex"][1])


class Banners(unittest.TestCase):
    def test_never_the_same_twice_in_a_row(self):
        with tempfile.TemporaryDirectory() as folder:
            state = Path(folder)
            rng = random.Random(1)
            picks = [banners.pick(state, rng) for _ in range(200)]
            self.assertTrue(all(a != b for a, b in zip(picks, picks[1:])))
            self.assertEqual(set(picks), set(banners.NAMES))            # every design shows up
            with mock.patch.dict(os.environ, {"XFRAME_BANNER": "framed"}):
                self.assertEqual({banners.pick(state, rng) for _ in range(5)}, {"framed"})

    def test_every_design_fits_its_screen(self):
        self.assertGreaterEqual(len(banners.NAMES), 6)
        for name in banners.NAMES:
            self.assertLessEqual(banners.width(banners.art(name, "normal")) + 2, 80, name)
            self.assertLessEqual(banners.width(banners.art(name, "wide")) + 2, 120, name)
            self.assertLessEqual(len(banners.art(name, "wide")), 9, name)


class Tips(unittest.TestCase):
    def test_every_tip_names_a_real_command_or_key(self):
        from ui.app import ALIASES, COMMANDS, HIDDEN, agent_commands
        with Sandbox() as box:
            async def scenario(pilot, app):
                return app.help_text()[0]
            help_text = run_app(box, scenario, animated=False)
        commands = {name for name, _, _ in COMMANDS} | set(ALIASES) | set(agent_commands()) | set(HIDDEN)
        keys = {"ctrl+t", "ctrl+j", "esc", "ctrl+c", "ctrl+d", "enter", "backspace", "//text"}
        self.assertGreaterEqual(len(banners.TIPS), 12)
        for tip in banners.TIPS:
            named = re.findall(r"(?<![\w/])/[a-z]+", tip)
            pressed = [k for k in keys if k in tip]
            self.assertTrue(named or pressed, tip)
            for command in named:
                self.assertIn(command, commands, tip)
            for key in pressed:
                if key not in ("backspace",):
                    self.assertIn(key, help_text, tip)              # the key is one /help lists


if __name__ == "__main__":
    unittest.main()
