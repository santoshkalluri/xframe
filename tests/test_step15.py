"""Step 15: one live pane per agent, the tab bar, switch mode (Tab + arrows), per-pane drafts
and waiting messages. Fakes only."""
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
    """A tapped Tab (the pane switches a quarter second later), then Esc ends the mode."""
    while app.current != key:
        before = app.current
        await pilot.press("tab")
        await until(pilot, lambda: app.current != before, timeout=3)
        await pilot.press("escape")
        await pilot.pause(0.05)


async def send(pilot, app, text):
    app.composer.set_value(text)
    await pilot.press("enter")
    await pilot.pause(0.05)


def chat_rows(app):
    """The transcript region exactly as drawn (colours included): under the tab bar, above
    the input."""
    return screen_text(app).splitlines()[2:-5]


def prompts(box, agent=None):
    return [(c["agent"], c["argv"][-1]) for c in box.turn_calls() if agent in (None, c["agent"])]


class Panes(unittest.TestCase):
    def test_a_pane_is_unchanged_after_a_switch(self):
        with Sandbox() as box:
            async def scenario(pilot, app):
                await to(pilot, app, "codex")
                await send(pilot, app, "hi")
                await until(pilot, lambda: app.turns_finished >= 1 and app.busy_since is None, timeout=20)
                await pilot.pause(0.5)
                before = chat_rows(app)
                await to(pilot, app, "claude")
                claude = plain_screen(app)
                await to(pilot, app, "codex")
                await pilot.pause(0.3)
                return before, claude, chat_rows(app)
            before, claude, after = run(box, scenario)
            self.assertEqual(before, after)                     # the very same cells, colours too
            self.assertIn("AGENT ORCHESTRATION FRAMEWORK", claude)
            self.assertNotIn("New chat with", claude)
            self.assertNotIn("Chat:", claude)

    def test_a_reply_runs_on_in_its_pane_while_another_is_shown(self):
        with Sandbox(FAKE_DELAY="0.03") as box:
            async def scenario(pilot, app):
                await to(pilot, app, "codex")
                await send(pilot, app, "explain [fake:slow]")
                await until(pilot, lambda: app.panes["codex"].busy_since is not None)
                await to(pilot, app, "claude")
                await pilot.press("escape")                     # in the Claude pane: stops nothing there
                running = plain_screen(app).splitlines()[0]
                await until(pilot, lambda: app.panes["codex"].busy_since is None, timeout=60)
                await pilot.pause(0.3)
                done = plain_screen(app).splitlines()[0]
                await to(pilot, app, "codex")
                await pilot.pause(0.3)
                return running, done, plain_screen(app), app.panes["codex"].unseen
            running, done, codex, unseen = run(box, scenario)
            self.assertRegex(running, r"[◐◓◑◒] \d")
            self.assertIn("✓ new reply", done)
            self.assertIn("PLUM-204", codex)                     # the reply is there
            self.assertNotIn("interrupted", codex)
            self.assertFalse(unseen)                             # visited: no longer new


def recorded_native(app, started):
    """Native handoff without a real terminal: the program's argv is recorded, it 'exits' 0."""
    import contextlib
    import sessions
    app.suspend = lambda: contextlib.nullcontext()
    original = sessions.run_native

    def fake_run(argv, cwd, fds):
        started.append((app.current, list(argv)))
        return 0, ""
    sessions.run_native = fake_run
    return lambda: setattr(sessions, "run_native", original)


class SwitchMode(unittest.TestCase):
    def test_a_tapped_tab_switches_once_a_quarter_second_later(self):
        with Sandbox() as box:
            async def scenario(pilot, app):
                start = app.current
                shown = []
                original = app.show_pane
                app.show_pane = lambda key: (shown.append((key, time.monotonic())), original(key))
                pressed = time.monotonic()
                await pilot.press("tab")
                await pilot.pause(0.1)
                early = app.current
                await pilot.pause(0.4)
                return start, early, app.current, shown, pressed
            start, early, later, shown, pressed = run(box, scenario)
            self.assertEqual(early, start)
            self.assertNotEqual(later, start)
            self.assertEqual(len(shown), 1)
            self.assertGreaterEqual(shown[0][1] - pressed, 0.2)

    def test_a_held_tab_switches_once(self):
        with Sandbox() as box:
            async def scenario(pilot, app):
                shown = []
                original = app.show_pane
                app.show_pane = lambda key: (shown.append(key), original(key))
                for _ in range(3):
                    await pilot.press("tab")
                    await pilot.pause(0.06)                       # a held key's repeat
                await pilot.pause(0.6)
                return shown
            self.assertEqual(len(run(box, scenario)), 1)

    def test_tab_left_at_once_opens_codex_on_its_chat_without_switching_first(self):
        with Sandbox() as box:
            async def scenario(pilot, app):
                await to(pilot, app, "codex")
                await send(pilot, app, "hi")
                await until(pilot, lambda: app.turns_finished >= 1 and app.busy_since is None, timeout=20)
                chat = app.ws.session
                await to(pilot, app, "claude")
                started = []
                restore = recorded_native(app, started)
                try:
                    await pilot.press("tab", "left")
                    await until(pilot, lambda: started, timeout=10)
                    await pilot.pause(0.5)
                finally:
                    restore()
                return chat, started, app.switch_tapped, app.current
            chat, started, tapped, current = run(box, scenario)
            self.assertFalse(tapped)                               # no plain-Tab switch happened
            pane, argv = started[0]
            self.assertEqual(pane, "codex")
            self.assertIn("codex", Path(argv[0]).name)
            self.assertIn(chat, " ".join(argv))
            self.assertEqual(current, "codex")

    def test_tab_then_right_after_the_tap_opens_claude_and_returns_on_its_pane(self):
        with Sandbox() as box:
            async def scenario(pilot, app):
                await to(pilot, app, "claude")
                started = []
                restore = recorded_native(app, started)
                try:
                    await pilot.press("tab")
                    await pilot.pause(0.5)                         # the tap switched to Codex
                    tapped_to = app.current
                    await pilot.press("right")
                    await until(pilot, lambda: started, timeout=10)
                    await pilot.pause(0.5)
                finally:
                    restore()
                return tapped_to, started, app.current
            tapped_to, started, current = run(box, scenario)
            self.assertEqual(tapped_to, "codex")
            self.assertEqual(started[0][0], "claude")
            self.assertIn("claude", Path(started[0][1][0]).name)
            self.assertEqual(current, "claude")

    def test_tab_down_steps_the_model_of_the_pane_tab_was_pressed_on(self):
        with Sandbox() as box:
            async def scenario(pilot, app):
                await to(pilot, app, "codex")
                await pilot.press("tab")
                await pilot.pause(0.5)                             # after the tap: Claude is shown
                await pilot.press("down")
                await pilot.pause(0.2)
                chosen = app.panes["codex"].ws.model()
                bar = plain_screen(app).splitlines()[0]
                current = app.current
                await pilot.press("escape")
                await send(pilot, app, "which model")
                await until(pilot, lambda: app.turns_finished >= 1 and app.busy_since is None, timeout=20)
                return chosen, bar, current
            chosen, bar, current = run(box, scenario)
            self.assertEqual(current, "codex")
            self.assertTrue(chosen)
            self.assertIn(chosen, bar)
            call = box.turn_calls()[-1]["argv"]
            self.assertEqual(call[0], "app-server:turn/start")
            self.assertEqual(call[2], chosen)                      # the model sent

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
                await pilot.pause(1.6)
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

    def test_drafts_are_per_pane(self):
        with Sandbox() as box:
            async def scenario(pilot, app):
                await to(pilot, app, "codex")
                await pilot.press("a", "b", "c")
                await to(pilot, app, "claude")
                empty = app.composer.text
                await pilot.press("z")
                await to(pilot, app, "codex")
                codex = app.composer.text
                await to(pilot, app, "claude")
                return empty, codex, app.composer.text
            self.assertEqual(run(box, scenario), ("", "abc", "z"))


class Waiting(unittest.TestCase):
    def test_messages_wait_and_go_in_order_one_after_another(self):
        with Sandbox(FAKE_DELAY="0.05") as box:
            async def scenario(pilot, app):
                await to(pilot, app, "claude")
                await send(pilot, app, "one [fake:slow]")
                await until(pilot, lambda: app.ws.busy)
                for text in ("two", "three", "four"):
                    await send(pilot, app, text)
                waiting = list(app.pane.queue)
                shown = plain_screen(app)
                await until(pilot, lambda: app.turns_finished >= 4 and not app.pane.queue
                            and app.busy_since is None, timeout=60)
                return waiting, shown
            waiting, shown = run(box, scenario)
            self.assertEqual(waiting, ["two", "three", "four"])
            self.assertIn("1 waiting  two", shown)
            self.assertIn("3 waiting  four", shown)
            self.assertEqual([p for _, p in prompts(box)], ["one [fake:slow]", "two", "three", "four"])
            turns = box.db.execute("SELECT started, finished FROM turns ORDER BY id").fetchall()
            self.assertEqual(len(turns), 4)
            for previous, following in zip(turns, turns[1:]):
                self.assertGreaterEqual(following["started"], previous["finished"])   # one after another

    def test_esc_takes_back_the_newest_first_and_never_interrupts_while_some_wait(self):
        with Sandbox() as box:
            async def scenario(pilot, app):
                await to(pilot, app, "claude")
                await send(pilot, app, "wait [fake:hang]")
                await until(pilot, lambda: app.ws.turn is not None)
                await send(pilot, app, "second")
                await send(pilot, app, "third")
                await pilot.press("escape")
                first = (list(app.pane.queue), app.composer.text, app.ws.busy)
                await pilot.press("escape")
                second = (list(app.pane.queue), app.composer.text, app.ws.busy)
                await pilot.press("escape")                      # nothing waits now: this one interrupts
                await until(pilot, lambda: not app.ws.busy, timeout=15)
                return first, second
            first, second = run(box, scenario)
            self.assertEqual(first, (["second"], "third", True))
            self.assertEqual(second, ([], "third", True))       # the input was not empty: text kept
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
                paused = (list(app.pane.queue), len(box.turn_calls()), plain_screen(app))
                await pilot.press("enter")                      # Enter sends the next
                await until(pilot, lambda: len(box.turn_calls()) == 2, timeout=15)
                return paused
            queue, calls, screen = run(box, scenario)
            self.assertEqual((queue, calls), (["after"], 1))
            self.assertIn("1 message waiting", screen)
            self.assertEqual(prompts(box)[-1][1], "after")

    def test_queues_never_cross_panes(self):
        with Sandbox(FAKE_DELAY="0.05") as box:
            async def scenario(pilot, app):
                await to(pilot, app, "codex")
                await send(pilot, app, "codex first [fake:slow]")
                await until(pilot, lambda: app.ws.busy)
                await send(pilot, app, "codex second")
                await to(pilot, app, "claude")
                bar = plain_screen(app).splitlines()[0]
                await send(pilot, app, "claude only")
                await until(pilot, lambda: app.turns_finished >= 3 and not app.panes["codex"].queue
                            and all(p.busy_since is None for p in app.panes.values()), timeout=60)
                return bar
            bar = run(box, scenario)
            self.assertIn("+1", bar)
            self.assertEqual([p for _, p in prompts(box, "codex")], ["codex first [fake:slow]", "codex second"])
            self.assertEqual([p for _, p in prompts(box, "claude")], ["claude only"])


if __name__ == "__main__":
    unittest.main()
