"""Part 5: the mouse's right and middle buttons never change a selection; Alt+R agents agree
when they are done. Stand-ins only."""

import json
import os
import sqlite3
import unittest

from helpers import Sandbox

import sessions
from test_app import plain_screen, until
from test_step16 import run, to


async def say(pilot, app, text):
    finished = app.turns_finished
    app.composer.set_value(text)
    await pilot.press("enter")
    await until(pilot, lambda: app.turns_finished > finished and not app.running, timeout=30)
    await pilot.pause(0.3)


def mouse(app, kind, x, y, button):
    """A mouse event as the terminal delivers it: through the app (the pilot skips App.on_event,
    where double clicks are counted)."""
    from textual import events
    cls = {"down": events.MouseDown, "move": events.MouseMove, "up": events.MouseUp}[kind]
    event = cls(None, x, y, 0, 0, button, False, False, False, screen_x=x, screen_y=y)
    event.set_sender(app)
    app._driver.send_message(event)


class RightAndMiddleClicks(unittest.TestCase):
    def test_a_right_click_after_selecting_a_word_keeps_exactly_that_word(self):
        with Sandbox() as box:
            async def scenario(pilot, app):
                await to(pilot, app, "claude")
                await say(pilot, app, "hello")
                lines = plain_screen(app).splitlines()
                row = next(i for i, line in enumerate(lines) if "note.txt: contains" in line)
                start = lines[row].index("value")
                mouse(app, "down", start, row, 1)                     # drag over one word
                for x in range(start + 1, start + 5):
                    await pilot.pause(0.03)
                    mouse(app, "move", x, row, 1)
                await pilot.pause(0.03)
                mouse(app, "up", start + 4, row, 1)
                await pilot.pause(0.3)
                word = app.screen.get_selected_text()
                mouse(app, "down", start + 4, row, 3)                 # right, same spot, at once
                mouse(app, "up", start + 4, row, 3)
                await pilot.pause(0.3)
                after_right = app.screen.get_selected_text()
                mouse(app, "down", start + 4, row, 2)                 # middle
                mouse(app, "up", start + 4, row, 2)
                await pilot.pause(0.3)
                after_middle = app.screen.get_selected_text()
                await pilot.press("x")
                return word, after_right, after_middle, app.composer.text
            word, right, middle, typed = run(box, scenario, size=(146, 40))
            self.assertIn("value", word)
            self.assertNotIn("note.txt", word)
            self.assertEqual(right, word)                             # not the whole line
            self.assertEqual(middle, word)
            self.assertEqual(typed, "x")                              # typing still goes into the input


if __name__ == "__main__":
    unittest.main()


class AutoAgreesToEnd(unittest.TestCase):
    def go(self, **auto):
        with Sandbox(FAKE_DELAY="0.03", **auto) as box:
            async def scenario(pilot, app):
                await to(pilot, app, "claude")
                await say(pilot, app, "hello")
                await to(pilot, app, "codex")
                await pilot.press("alt+r")
                await until(pilot, lambda: app.auto is not None, timeout=5)
                await until(pilot, lambda: app.auto is None and not app.running, timeout=90)
                await pilot.pause(0.5)
                return plain_screen(app)
            screen = run(box, scenario, size=(146, 60))
            prompts = [json.loads(p)["text"] for (p,) in sqlite3.connect(box.db_path).execute(
                "SELECT payload FROM turn_events WHERE kind='user' ORDER BY turn_id")]
            return screen, prompts

    def test_one_proposes_the_other_agrees_and_auto_stops_with_both_reasons(self):
        screen, prompts = self.go(FAKE_AUTO_CODEX="propose", FAKE_AUTO_CLAUDE="agree")
        self.assertIn("Auto stopped after 2 passes: both agree they are done. "
                      "Codex: the file and its test are done. Claude Code: nothing is left to do.",
                      " ".join(screen.split()))
        self.assertIn("→ proposes to stop: the file and its test are done", screen)
        self.assertNotIn("[done?]", screen)                                   # the tag in plain words
        self.assertNotIn("[agreed]", screen)
        auto = [p for p in prompts if "(xframe auto:" in p]
        self.assertIn("you are working on this with Claude Code", auto[0])     # the other one, by name
        self.assertIn("[done?] the file and its test are done", auto[1])       # the raw tag reaches the other

    def test_an_objection_goes_on_until_they_agree(self):
        screen, _ = self.go(FAKE_AUTO_CODEX="propose", FAKE_AUTO_CLAUDE="object,agree")
        flat = " ".join(screen.split())
        self.assertIn("README still says nothing", flat)                     # the objection, and they went on
        self.assertIn("Auto stopped after 4 passes: both agree they are done.", flat)

    def test_the_safety_limit_stops_it_and_says_so(self):
        screen, _ = self.go(FAKE_AUTO_CODEX="object", FAKE_AUTO_CLAUDE="object")
        self.assertIn("the safety limit of 6 passes was hit", " ".join(screen.split()))


class FoldedLineKeepsTabToRead(unittest.TestCase):
    def test_wide_letters_and_emojis_never_push_tab_to_read_off_the_line(self):
        with Sandbox(FAKE_DELAY="0.2") as box:
            async def scenario(pilot, app):
                await to(pilot, app, "codex")
                await say(pilot, app, "hi")                          # folding starts with two agents in use
                await to(pilot, app, "claude")
                app.composer.set_value("show me [fake:unicode]")
                await pilot.press("enter")
                await until(pilot, lambda: app.running, timeout=10)
                await to(pilot, app, "codex")                        # it finishes while Codex is selected: folded
                await until(pilot, lambda: app.turns_finished >= 2 and not app.running, timeout=60)
                await pilot.pause(0.6)
                return [l.rstrip() for l in plain_screen(app).splitlines() if "replied" in l]
            for width in (146, 100, 70):
                with self.subTest(width=width):
                    lines = run(box, scenario, size=(width, 40))
                    self.assertTrue(lines, "no folded line")
                    self.assertTrue(lines[-1].endswith("tab to read"), lines[-1])
