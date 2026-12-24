"""The opening animation: plays once, skips on any key without losing it, stays out of the way."""

import asyncio
import os
import time
import unittest

from helpers import Sandbox
from test_app import plain_screen, until

from ui.app import XframeApp  # noqa: E402


def run(box, size, scenario):
    async def main():
        app = XframeApp(box.db, box.workspace)
        async with app.run_test(size=size) as pilot:
            return await scenario(pilot, app)
    return asyncio.run(main())


class IntroTest(unittest.TestCase):
    def setUp(self):
        self.saved = os.environ.pop("XFRAME_NO_ANIMATION", None)

    def tearDown(self):
        if self.saved is not None:
            os.environ["XFRAME_NO_ANIMATION"] = self.saved

    def sandbox(self, **env):
        return Sandbox(**{"COLORTERM": "truecolor", **env})       # the logo plays only in truecolor

    def enter(self, box):
        context = box.__enter__()
        os.environ.pop("XFRAME_NO_ANIMATION", None)
        return context

    def test_plays_once_reveals_progressively_and_ends_quickly(self):
        box = self.sandbox()
        self.enter(box)
        try:
            async def scenario(pilot, app):
                started = time.monotonic()
                self.assertIsNotNone(app.welcome.intro)
                await pilot.pause(0.15)
                early = plain_screen(app)
                await until(pilot, lambda: app.welcome.intro is None, timeout=3)
                took = time.monotonic() - started
                final = plain_screen(app)
                app.composer.set_value("/new")
                await pilot.press("enter")
                await pilot.resize_terminal(100, 30)
                await pilot.pause(0.2)
                return early, final, took, app.welcome.intro
            early, final, took, after = run(box, (120, 34), scenario)
        finally:
            box.__exit__(None, None, None)
        self.assertNotEqual(early, final)                             # a frame of the logo, then the still
        self.assertIn("Claude Code and Codex. One window. One chat.", final)
        self.assertEqual(early.count("\n"), final.count("\n"))         # same height: nothing jumps
        self.assertLess(took, 2.6)                                      # 39 frames at 24 a second, and a hold
        self.assertIsNone(after)                                        # /new and resize do not replay it

    def test_any_key_skips_and_the_key_reaches_the_input(self):
        box = self.sandbox()
        self.enter(box)
        try:
            async def scenario(pilot, app):
                await pilot.pause(0.1)
                running = app.welcome.intro is not None
                await pilot.press("h", "i")
                return running, app.welcome.intro, app.composer.text, plain_screen(app)
            running, intro, text, screen = run(box, (120, 34), scenario)
        finally:
            box.__exit__(None, None, None)
        self.assertTrue(running)
        self.assertIsNone(intro)
        self.assertEqual(text, "hi")
        self.assertIn("Claude Code and Codex. One window. One chat.", screen)

    def test_off_where_it_would_look_wrong_or_is_unwanted(self):
        cases = [({"XFRAME_NO_ANIMATION": "1"}, (120, 34)), ({"NO_COLOR": "1"}, (120, 34)),
                 ({"XFRAME_ASCII": "1"}, (120, 34)), ({}, (50, 14))]
        for env, size in cases:
            with self.subTest(env=env, size=size):
                box = self.sandbox(**env)
                self.enter(box)
                for key, value in env.items():
                    os.environ[key] = value
                try:
                    async def scenario(pilot, app):
                        return app.welcome.intro, plain_screen(app)
                    intro, screen = run(box, size, scenario)
                finally:
                    box.__exit__(None, None, None)
                self.assertIsNone(intro)
                self.assertIn("here", screen)               # final frame right away

    def test_resize_during_the_animation(self):
        box = self.sandbox()
        self.enter(box)
        try:
            async def scenario(pilot, app):
                await pilot.pause(0.1)
                await pilot.resize_terminal(100, 30)          # another logo size: its still, at once
                await pilot.pause(0.05)
                still = app.welcome.intro is not None
                wide = plain_screen(app)
                await pilot.resize_terminal(50, 14)           # too small: final compact frame
                await pilot.pause(0.1)
                small = plain_screen(app)
                stopped = app.welcome.intro is None
                await pilot.resize_terminal(120, 34)
                await pilot.pause(0.1)
                return still, wide, small, stopped, plain_screen(app)
            still, wide, small, stopped, back = run(box, (120, 34), scenario)
        finally:
            box.__exit__(None, None, None)
        self.assertTrue(stopped)
        self.assertIn("FRAME", small)
        self.assertIn("Claude Code and Codex. One window. One chat.", back)
        from rich.text import Text
        self.assertTrue(all(Text(line).cell_len <= 100 for line in wide.split("\n")))
        self.assertTrue(all(Text(line).cell_len <= 50 for line in small.split("\n")))

    def test_probing_runs_during_the_animation(self):
        box = self.sandbox()
        self.enter(box)
        try:
            async def scenario(pilot, app):
                checking = lambda: any(a.state == "checking" for a in app.welcome.agents)  # noqa: E731
                during = app.welcome.intro is not None and checking()
                await until(pilot, lambda: not checking(), timeout=5)
                return during, app.welcome.intro is not None
            during, still_playing = run(box, (120, 34), scenario)
        finally:
            box.__exit__(None, None, None)
        self.assertTrue(during)          # first launch: nothing cached, the probe is running
        self.assertTrue(still_playing)   # and it finished before the animation did


if __name__ == "__main__":
    unittest.main()
