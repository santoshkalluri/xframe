"""Step 15 parts that stay in the one-window design (step 16): switch mode (a tapped Tab
selects the next agent, a held Tab acts once, other keys end the mode) and the waiting
messages. The per-agent panes are gone; tests/test_step16.py covers the one window. Fakes
only."""
import asyncio
import os
import sys
import time
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
sys.path.insert(0, str(Path(__file__).resolve().parent))

from helpers import Sandbox  # noqa: E402
from test_app import plain_screen, ready, screen_text, until  # noqa: E402

SIZE = (120, 34)


def run(box, scenario, size=SIZE):
    from ui.app import XframeApp

    async def main():
        os.environ["XFRAME_NO_ANIMATION"] = "1"
        app = XframeApp(box.db, box.workspace)
        async with app.run_test(size=size) as pilot:
            await ready(pilot, app)
            await until(pilot, lambda: all(s.state != "checking" for s in app.welcome.facts["agents"]),
                        timeout=30)
            return await scenario(pilot, app)
    return asyncio.run(main())


async def to(pilot, app, key):
    """Tap Tab and use Escape to settle the preview."""
    while app.current != key:
        before = app.current
        await pilot.press("tab")
        await until(pilot, lambda: app.input_target != before, timeout=3)
        await pilot.press("escape")
        await pilot.pause(0.05)


async def send(pilot, app, text):
    app.composer.set_value(text)
    await pilot.press("enter")
    await pilot.pause(0.05)


def chat_rows(app):
    """The transcript region exactly as drawn (colours included): at the top of the screen, above
    the input."""
    return screen_text(app).splitlines()[:-5]


def prompts(box, agent=None):
    return [(c["agent"], c["argv"][-1]) for c in box.turn_calls() if agent in (None, c["agent"])]


class SwitchMode(unittest.TestCase):
    def test_a_tapped_tab_selects_at_once(self):
        with Sandbox() as box:
            async def scenario(pilot, app):
                start = app.current
                shown = []
                original = app.select
                app.select = lambda key: (shown.append(key), original(key))
                await pilot.press("tab")
                await pilot.pause(0.05)
                early = app.input_target
                await until(pilot, lambda: not app.switch_mode, timeout=3)
                return start, early, app.current, shown
            start, early, later, shown = run(box, scenario)
            self.assertNotEqual(early, start)
            self.assertEqual(later, early)
            self.assertEqual(len(shown), 1)

    def test_a_held_tab_alone_leaves_the_selection_where_it_was(self):
        import asyncio
        from textual import events
        with Sandbox() as box:
            async def scenario(pilot, app):
                start = app.current

                def tab():
                    event = events.Key("tab", "\t")
                    event.set_sender(app)
                    app._driver.send_message(event)
                tab()                                             # the press
                await asyncio.sleep(0.5)                          # the keyboard's repeat delay
                for _ in range(10):
                    tab()                                         # a held key's repeat
                    await asyncio.sleep(0.03)
                await pilot.pause(1.6)
                return start, app.current
            start, current = run(box, scenario)
            self.assertEqual(current, start)                      # held: back where it was

    def test_a_letter_after_tab_lands_in_the_input_and_the_mode_ends_alone(self):
        with Sandbox() as box:
            async def scenario(pilot, app):
                await pilot.press("tab")
                await pilot.pause(0.2)
                await pilot.press("x")
                await pilot.pause(0.1)
                typed, after_letter = app.composer.text, app.switch_mode
                await pilot.press("tab")
                lit = app.switch_mode
                await until(pilot, lambda: not app.switch_mode, timeout=3)
                return typed, after_letter, lit, app.switch_mode
            typed, after_letter, lit, later = run(box, scenario)
            self.assertEqual(typed, "x")
            self.assertFalse(after_letter)
            self.assertTrue(lit)
            self.assertFalse(later)

    def test_tab_in_the_command_list_completes(self):
        with Sandbox() as box:
            async def scenario(pilot, app):
                await pilot.press("/", "h", "e")
                await pilot.pause(0.2)
                await pilot.press("tab")
                await pilot.pause(0.1)
                return app.composer.text, app.switch_mode
            text, mode = run(box, scenario)
            self.assertEqual(text, "/help")
            self.assertFalse(mode)

class Waiting(unittest.TestCase):
    def test_messages_wait_and_go_in_order_one_after_another(self):
        # Codex refuses a send into its reply here, so every message waits for its end.
        with Sandbox(FAKE_DELAY="0.05", FAKE_NO_STEER="1") as box:
            async def scenario(pilot, app):
                await to(pilot, app, "codex")
                await send(pilot, app, "one [fake:slow]")
                await until(pilot, lambda: app.ws.busy)
                for text in ("two", "three", "four"):
                    await send(pilot, app, text)
                waiting = [text for _, text in app.queue]
                shown = plain_screen(app)
                await until(pilot, lambda: app.turns_finished >= 4 and not app.queue
                            and app.busy_since is None, timeout=60)
                return waiting, shown
            waiting, shown = run(box, scenario)
            self.assertEqual(waiting, ["two", "three", "four"])
            self.assertRegex(shown, r"waiting  Codex 1  two")
            self.assertRegex(shown, r"\n {11}Codex 3  four")
            self.assertEqual([p for _, p in prompts(box)], ["one [fake:slow]", "two", "three", "four"])
            turns = box.db.execute("SELECT started, finished FROM turns ORDER BY id").fetchall()
            self.assertEqual(len(turns), 4)
            for previous, following in zip(turns, turns[1:]):
                self.assertGreaterEqual(following["started"], previous["finished"])   # one after another

    def test_esc_takes_back_the_newest_first_and_never_interrupts_while_some_wait(self):
        # Codex refuses a send into its reply here, so both messages stay waiting.
        with Sandbox(FAKE_NO_STEER="1") as box:
            async def scenario(pilot, app):
                await to(pilot, app, "codex")
                await send(pilot, app, "wait [fake:hang]")
                await until(pilot, lambda: app.ws.turn is not None)
                await send(pilot, app, "second")
                await send(pilot, app, "third")
                await pilot.press("escape")
                first = ([t for _, t in app.queue], app.composer.text, app.ws.busy)
                await pilot.press("escape")                      # text in the input: nothing is taken
                second = ([t for _, t in app.queue], app.composer.text, app.ws.busy)
                app.composer.set_value("")
                await pilot.press("escape")                      # empty input: the next one comes back
                third = ([t for _, t in app.queue], app.composer.text)
                app.composer.set_value("")
                await pilot.press("escape")                      # nothing waits now: this one interrupts
                await until(pilot, lambda: not app.ws.busy, timeout=15)
                return first, second, third
            first, second, third = run(box, scenario)
            self.assertEqual(first, (["second"], "third", True))
            self.assertEqual(second, (["second"], "third", True))   # kept: it had nowhere to go
            self.assertEqual(third, ([], "second"))
            self.assertEqual(len(box.turn_calls()), 1)

    def test_a_reply_that_did_not_end_cleanly_pauses_the_queue(self):
        with Sandbox() as box:
            async def scenario(pilot, app):
                await to(pilot, app, "claude")
                await send(pilot, app, "wait [fake:hang]")
                await until(pilot, lambda: app.ws.turn is not None)
                await send(pilot, app, "after")
                await pilot.press("ctrl+c")                     # interrupted
                await until(pilot, lambda: not app.ws.busy and app.busy_since is None, timeout=15)
                await pilot.pause(0.5)
                paused = ([t for _, t in app.queue], len(box.turn_calls()), plain_screen(app))
                await pilot.press("enter")                      # Enter sends the next
                await until(pilot, lambda: len(box.turn_calls()) == 2, timeout=15)
                return paused
            queue, calls, screen = run(box, scenario)
            self.assertEqual((queue, calls), (["after"], 1))
            self.assertIn("1 message for Claude Code waiting", screen)
            self.assertEqual(prompts(box)[-1][1], "after")

if __name__ == "__main__":
    unittest.main()
