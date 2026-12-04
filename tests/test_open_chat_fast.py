"""A reopened chat opens at the end and can page through older turns in both directions."""

import unittest

from helpers import Sandbox

from test_app import plain_screen, until
from test_step16 import run, send, to


def bands(app):
    from ui.items import UserMessage
    return [str(w.text) for w in app.transcript.query(UserMessage)]


class OpenChatFast(unittest.TestCase):
    def test_newest_first_then_the_older_ones_in_order_as_he_scrolls_up(self):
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
                first = (bands(app), plain_screen(app))
                await pilot.pause(0.3)
                self.assertEqual(bands(app), first[0])
                visited = set(bands(app))
                for _ in range(25):
                    if app.transcript.scroll_y == 0:
                        break
                    await pilot.press("pageup")
                    await pilot.pause(0.3)
                    visited.update(bands(app))
                self.assertEqual(app.transcript.scroll_y, 0)
                top = bands(app)
                await pilot.press("ctrl+end")
                await pilot.pause(0.4)
                return first, visited, top, bands(app)
            (shown, screen), visited, top, after = run(box, reopen, size=(146, 32))
            self.assertLess(len(shown), 8)
            self.assertIn("message number 7", screen)
            self.assertEqual(visited, {f"message number {n}" for n in range(8)})
            self.assertIn("message number 0", top)
            self.assertNotIn("message number 7", top)
            self.assertEqual(after, shown)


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
                opened = (t.scroll_y, t.max_scroll_y, len(bands(app)))
                await pilot.pause(1.0)
                later = (t.scroll_y, t.max_scroll_y)
                finished = app.turns_finished
                await send(pilot, app, "one more")
                await until(pilot, lambda: app.turns_finished > finished and not app.running, timeout=30)
                await pilot.pause(0.5)
                return opened, later, (t.scroll_y, t.max_scroll_y)
            return run(box, reopen, size=(146, 32))

    def check_at_end(self, results):
        (y, top, _), (y2, top2), (y3, top3) = results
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
        results = self.at_end_after_reopening(long)
        self.check_at_end(results)
        self.assertLess(results[0][2], 6)                  # distant user bands have no mounted widgets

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
