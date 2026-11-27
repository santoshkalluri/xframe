"""Voice in a one-line question (the plan's "What should change?" here): a held Space puts the
spoken words in the input as in a message, Enter answers with them, a tapped Space is a space and
Esc still cancels. Stand-ins only (the fake claude's voice session)."""
import asyncio
import unittest

from test_app import plain_screen, until
from test_phase2_screen import plan
from test_step16 import run
from test_step24 import SENTENCE, hold_space, voice_box, voice_ready


async def edit_question(pilot, app):
    await voice_ready(pilot, app)
    await plan(pilot, app)
    await until(pilot, lambda: app.chooser.is_open and app.chooser.picker.kind == "job-plan", timeout=10)
    await pilot.press("e")                                        # edit: the one-line question
    await pilot.pause(0.3)


class VoiceInAQuestion(unittest.TestCase):
    def test_a_hold_fills_the_question_and_enter_answers_with_the_words(self):
        with voice_box(FAKE_DELAY="0.005") as box:
            async def scenario(pilot, app):
                await edit_question(pilot, app)
                asked = app.ask.kind if app.ask else None
                await hold_space(pilot, app)
                during = plain_screen(app)
                await until(pilot, lambda: app.dictation.state == "idle", timeout=10)
                await pilot.pause(0.6)
                text, still = app.composer.text, app.ask.kind if app.ask else None
                calls = len(box.turn_calls())
                await pilot.press("enter")
                await until(pilot, lambda: len(box.turn_calls()) > calls and app.plan_wait is not None
                            and not app.running, timeout=30)
                await pilot.pause(0.3)
                return asked, during, text, still, box.turn_calls()[calls:], app.ask
            asked, during, text, still, calls, after = run(box, scenario, size=(146, 50))
        self.assertEqual(asked, "job-edit")
        self.assertRegex(during, r"● listening \d+s")                   # the chip, as in a message
        self.assertIn("Speak now", during)                                # and the hint in the empty input
        self.assertEqual((text, still), (SENTENCE, "job-edit"))           # no stray spaces; the question open
        self.assertTrue(any(SENTENCE in c["argv"][-1] for c in calls), calls)   # Enter answered with the words
        self.assertIsNone(after)

    def test_a_tapped_space_in_a_question_is_a_space_and_esc_cancels(self):
        with voice_box(FAKE_DELAY="0.005") as box:
            async def scenario(pilot, app):
                await edit_question(pilot, app)
                await pilot.press("a", "space")
                await asyncio.sleep(1.0)                                  # no repeat came
                await pilot.press("b")
                await pilot.pause(0.5)
                text, chip = app.composer.text, app.voice_chip
                await pilot.press("escape")
                await pilot.pause(0.4)
                return text, chip, app.ask, app.chooser.picker.kind if app.chooser.is_open else None
            text, chip, ask, menu = run(box, scenario, size=(146, 50))
        self.assertEqual((text, chip), ("a b", ""))
        self.assertIsNone(ask)
        self.assertEqual(menu, "job-plan")                                # Esc: the plan's menu again


if __name__ == "__main__":
    unittest.main()
