"""A reopened chat is usable at once: its newest exchanges are mounted now, the older ones go in
above them when he scrolls up to them, in the same order, and the view keeps its lines while they
go in. Stand-in agents only."""

import unittest

from helpers import Sandbox

from test_app import plain_screen, until
from test_step16 import run, send, to


def bands(app):
    from ui.items import UserMessage
    return [str(w.text) for w in app.transcript.query(UserMessage)]


class OpenChatFast(unittest.TestCase):
    def test_newest_first_then_the_older_ones_in_order_as_he_scrolls_up(self):
        from ui.app import REPLAY_FIRST
        with Sandbox(FAKE_DELAY="0.002") as box:
            async def chat(pilot, app):
                for n in range(8):
                    finished = app.turns_finished
                    await send(pilot, app, f"message number {n}")
                    await until(pilot, lambda: app.turns_finished > finished and not app.running, timeout=30)
                return app.thread.id
            conversation = run(box, chat, size=(146, 32))

            async def reopen(pilot, app):
                await app.resume_conversation(conversation)
                await pilot.pause(1.0)
                first = (bands(app), app.older is not None, plain_screen(app))
                await pilot.pause(1.0)
                idle = bands(app)                                 # nothing more goes in by itself
                app.transcript.scroll_home(animate=False)
                await until(pilot, lambda: len(bands(app)) > len(idle), timeout=10)
                await pilot.pause(0.3)
                top = app.transcript.scroll_y
                for _ in range(100):
                    if app.older is None:
                        break
                    app.transcript.scroll_home(animate=False)
                    await pilot.pause(0.1)
                return first, idle, top, bands(app)
            (shown, waiting, screen), idle, top, everything = run(box, reopen, size=(146, 32))
            self.assertTrue(REPLAY_FIRST <= len(shown) < 8, shown)         # (more only while the screen is not full)
            self.assertTrue(waiting)
            self.assertIn("message number 7", screen)                       # the newest, on screen at once
            self.assertEqual(idle, shown)
            self.assertGreater(top, 2)                                      # the view kept its lines
            self.assertEqual(everything, [f"message number {n}" for n in range(8)])   # all, in order


    def at_end_after_reopening(self, make):
        with Sandbox(FAKE_DELAY="0.002") as box:
            async def chat(pilot, app):
                for n in range(4):                                   # older turns that wait to load
                    finished = app.turns_finished
                    await send(pilot, app, f"message number {n}")
                    await until(pilot, lambda: app.turns_finished > finished and not app.running, timeout=30)
                await make(pilot, app)
                return app.thread.id
            conversation = run(box, chat, size=(146, 32))

            async def reopen(pilot, app):
                await app.resume_conversation(conversation)
                await pilot.pause(1.0)
                t = app.transcript
                opened = (t.scroll_y, t.max_scroll_y, app.older is not None, len(bands(app)))
                await pilot.pause(1.0)
                later = (t.scroll_y, t.max_scroll_y)
                finished = app.turns_finished
                await send(pilot, app, "one more")
                await until(pilot, lambda: app.turns_finished > finished and not app.running, timeout=30)
                await pilot.pause(0.5)
                return opened, later, (t.scroll_y, t.max_scroll_y)
            return run(box, reopen, size=(146, 32))

    def check_at_end(self, results):
        (y, top, waiting, _), (y2, top2), (y3, top3) = results
        self.assertTrue(waiting)                                     # older turns still wait to load
        self.assertGreater(top, 0)
        self.assertEqual(y, top)                                      # opened at its very end
        self.assertEqual(y2, top2)                                    # and stays there
        self.assertEqual(y3, top3)                                    # a new reply is followed

    def test_it_opens_at_the_end_when_its_last_turns_are_long(self):
        async def long(pilot, app):
            for text in ("a long one [fake:longtext]", "and another [fake:longtext]"):
                finished = app.turns_finished
                await send(pilot, app, text)
                await until(pilot, lambda: app.turns_finished > finished and not app.running, timeout=30)
        from ui.app import REPLAY_FIRST
        results = self.at_end_after_reopening(long)
        self.check_at_end(results)
        self.assertEqual(results[0][3], REPLAY_FIRST)                 # tall enough: no older turn went in

    def test_it_opens_at_the_end_when_two_turns_ran_side_by_side_and_were_stopped(self):
        async def side_by_side(pilot, app):
            await to(pilot, app, "codex")
            await send(pilot, app, "work on it [fake:hang]")
            await to(pilot, app, "claude")
            await send(pilot, app, "you too [fake:hang]")
            await until(pilot, lambda: app.panes["codex"].ws.turn is not None and app.panes["claude"].ws.turn
                        is not None, timeout=20)
            await pilot.press("escape")                              # Claude's stopped
            await until(pilot, lambda: not app.panes["claude"].replying, timeout=20)
            await to(pilot, app, "codex")
            await pilot.press("escape")                              # and Codex's
            await until(pilot, lambda: not app.running, timeout=20)
        self.check_at_end(self.at_end_after_reopening(side_by_side))


if __name__ == "__main__":
    unittest.main()
