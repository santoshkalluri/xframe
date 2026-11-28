"""A reopened chat is usable at once: its newest exchanges are mounted now, the older ones go in
above them when he scrolls up to them, in the same order, and the view keeps its lines while they
go in. Stand-in agents only."""

import unittest

from helpers import Sandbox

from test_app import plain_screen, until
from test_step16 import run, send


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


if __name__ == "__main__":
    unittest.main()
