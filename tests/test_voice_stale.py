"""Voice gone stale: a hold the hidden session does not react to restarts it (stand-ins only)."""

import os
import time
import unittest

from helpers import Sandbox  # noqa: F401  (puts xframe on the path)
import sessions
from test_app import plain_screen, until
from test_step16 import run
from test_step24 import SENTENCE, hold_space, voice_box, voice_ready


def stale_files():
    return sorted((sessions.state_dir()).glob("voice-stale-*.txt"))


class StaleVoice(unittest.TestCase):
    def test_a_hold_with_no_answer_restarts_it_and_the_next_hold_works(self):
        with voice_box(FAKE_VOICE_STALE="1") as box:
            folder = sessions.state_dir()
            folder.mkdir(parents=True, exist_ok=True)
            for n in range(6):                                   # older records: only 5 are kept
                (folder / f"voice-stale-2020010{n}-000000.txt").write_text("old\n")

            async def scenario(pilot, app):
                await voice_ready(pilot, app)
                first = app.voice
                app.composer.set_value("please")
                os.environ.pop("FAKE_VOICE_STALE")               # the helper started next is healthy
                await hold_space(pilot, app, seconds=2.2)
                await pilot.pause(0.5)
                after = (app.composer.text, plain_screen(app), app.voice is not first)
                await voice_ready(pilot, app)
                await hold_space(pilot, app)
                await until(pilot, lambda: SENTENCE in app.composer.text, timeout=10)
                return after, app.composer.text
            (text, screen, restarted), final = run(box, scenario)
            files = stale_files()
            self.assertEqual(text, "please")                     # no Space of that hold is left
            self.assertIn("Voice had gone stale and was restarted. Hold Space again.", screen)
            self.assertTrue(restarted)
            self.assertEqual(len(files), 5)                       # the 5 newest
            self.assertIn("FAKE CLAUDE (voice)", files[-1].read_text())   # the hidden screen as it was
            self.assertIn(SENTENCE, final)                        # the new helper hears the next hold

    def test_never_more_than_once_a_minute(self):
        with voice_box(FAKE_VOICE_STALE="1") as box:
            async def scenario(pilot, app):
                await voice_ready(pilot, app)
                await hold_space(pilot, app, seconds=2.2)
                await pilot.pause(0.5)
                await voice_ready(pilot, app)
                second = app.voice
                await hold_space(pilot, app, seconds=2.2)
                await pilot.pause(0.5)
                return app.voice is second, plain_screen(app), app.composer.text
            kept, screen, text = run(box, scenario)
            self.assertTrue(kept)                                  # not restarted again
            self.assertIn("restarted less than a minute ago", screen)
            self.assertEqual(text.strip(), "")
            self.assertEqual(len(stale_files()), 2)


if __name__ == "__main__":
    unittest.main()


class StaleNoteInSight(unittest.TestCase):
    def test_with_a_card_waiting_at_start_the_line_is_seen(self):
        import test_phase2_screen as jobs
        from test_step24 import hold_space as hold
        with jobs.box_for(XFRAME_NO_VOICE="", FAKE_VOICE_STALE="1") as box:
            async def first(pilot, app):
                await jobs.plan(pilot, app)
                await pilot.press("enter")
                await jobs.card(pilot, app, "review", 1)
                return True
            run(box, first, size=(146, 32))

            async def again(pilot, app):
                # At start the waiting card is said in the chat; its choices wait for alt+t.
                await until(pilot, lambda: "task 1 waits for you · /tasks or alt+t" in plain_screen(app), timeout=10)
                await voice_ready(pilot, app)
                await pilot.press("escape")
                await pilot.pause(0.5)
                start = app.transcript.scroll_y
                await hold(pilot, app, seconds=2.2)
                await pilot.pause(0.8)
                return start, plain_screen(app)
            start, screen = run(box, again, size=(146, 32))
            self.assertGreaterEqual(start, 0)                       # never below the top
            self.assertIn("Voice had gone stale and was restarted. Hold Space again.", screen)
