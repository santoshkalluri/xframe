"""A task card that arrives by itself (a try ended, a restart found one) is said in the chat but
never opens its choices: he may be chatting, and "a", "r", "v" are his words then. He opens them
with /tasks or alt+t. A plan card opens as before, unless he went on with something else while
it was made. Stand-in agents only."""

import json
import sqlite3
import unittest

from helpers import Sandbox

from controller.store import Store
from test_app import plain_screen, until
from test_phase2_screen import box_for, card, plan
from test_step16 import run, send, to

SLOW = {"build the login form": {"write": "form.html", "mode": "slow"}}


def waiting(box, task=1):
    store = Store(sqlite3.connect(box.db_path))
    return lambda: store.task(task)["state"] == "awaiting_review"


async def first_try(pilot, app, box, during=None):
    """Start the plan's first task, do `during` while it runs, wait for its end."""
    await plan(pilot, app)
    await pilot.press("enter")
    await until(pilot, lambda: app.job_run is not None, timeout=10)
    if during is not None:
        await during()
    await until(pilot, lambda: waiting(box)() and app.job_run is None, timeout=40)
    await pilot.pause(0.4)


class NeverOpensByItself(unittest.TestCase):
    def test_his_case_he_chats_while_the_try_runs_and_a_typed_a_stays_his_text(self):
        with box_for(script=SLOW, FAKE_DELAY="0.02") as box:
            async def scenario(pilot, app):
                async def chat():
                    await to(pilot, app, "claude")
                    finished = app.turns_finished
                    await send(pilot, app, "how is it going")
                    await until(pilot, lambda: app.turns_finished > finished, timeout=30)   # his reply ended
                await first_try(pilot, app, box, chat)
                opened = app.chooser.is_open
                await pilot.press("a")                               # he goes on typing
                typed = app.composer.text
                await pilot.press("space", "o", "k", "enter")
                await until(pilot, lambda: not app.running, timeout=30)
                await pilot.pause(0.3)
                return opened, typed, plain_screen(app), Store(sqlite3.connect(box.db_path)).task(1)["state"]
            opened, typed, screen, state = run(box, scenario, size=(146, 44))
            self.assertFalse(opened)                                  # no chooser took his keys
            self.assertEqual(typed, "a")                              # the "a" is text, not an accept
            self.assertEqual(state, "awaiting_review")                # nothing was accepted
            self.assertIn("✅ task 1 ended · xframe's check passed · Alt+T: accept or reject", screen)   # said
            sent = [c for c in box.turn_calls() if c["agent"] == "claude"]
            self.assertEqual(len(sent), 2)                            # "a ok" went to the agent he talks to
            self.assertIn("a ok", screen)

    def test_idle_too_the_choices_wait_for_tasks_or_alt_t(self):
        with box_for() as box:
            async def scenario(pilot, app):
                await first_try(pilot, app, box)
                idle = app.chooser.is_open
                await pilot.press("alt+t")
                await pilot.pause(0.5)
                by_key = app.chooser.picker.kind if app.chooser.is_open else None
                await pilot.press("escape")
                await pilot.pause(0.3)
                await send(pilot, app, "/tasks")
                await pilot.pause(0.5)
                return idle, by_key, app.chooser.picker.kind if app.chooser.is_open else None
            self.assertEqual(run(box, scenario, size=(146, 44)), (False, "job-review", "job-review"))

    def test_text_in_the_input_stays(self):
        with box_for(script=SLOW, FAKE_DELAY="0.02") as box:
            async def scenario(pilot, app):
                async def half_written():
                    app.composer.set_value("half a sentence")
                await first_try(pilot, app, box, half_written)
                return app.chooser.is_open, app.composer.text
            self.assertEqual(run(box, scenario, size=(146, 44)), (False, "half a sentence"))

    def test_a_list_he_has_open_is_not_replaced(self):
        with box_for(script=SLOW, FAKE_DELAY="0.02") as box:
            async def scenario(pilot, app):
                async def open_list():
                    app.open_chooser(app.jobs_picker())               # he is looking at the jobs
                await first_try(pilot, app, box, open_list)
                return app.chooser.picker.kind if app.chooser.is_open else None
            self.assertEqual(run(box, scenario, size=(146, 44)), "jobs")

    def test_after_his_accept_the_next_card_does_not_open_by_itself_either(self):
        with box_for() as box:
            async def scenario(pilot, app):
                await plan(pilot, app)
                await pilot.press("enter")
                await card(pilot, app, "review", 1)                  # alt+t: he opens it
                await pilot.press("a")
                store = Store(sqlite3.connect(box.db_path))
                await until(pilot, lambda: store.task(2)["state"] in ("awaiting_review", "failed")
                            and app.job_run is None, timeout=40)
                await pilot.pause(0.4)
                return app.chooser.is_open, plain_screen(app)
            opened, screen = run(box, scenario, size=(146, 44))
            self.assertFalse(opened)
            self.assertRegex(screen, r"task 2 ended · .* · Alt\+T: accept or reject")


class PlanCard(unittest.TestCase):
    def test_a_plan_that_arrives_while_he_types_waits_and_alt_t_opens_it(self):
        with box_for(FAKE_DELAY="0.05") as box:
            async def scenario(pilot, app):
                await to(pilot, app, "codex")
                app.composer.set_value("/tasks add a login page")
                await pilot.press("enter")
                await pilot.press("h", "i")                           # typing while the plan is made
                await until(pilot, lambda: app.plan_wait is not None, timeout=30)
                await pilot.pause(0.4)
                quiet = (app.chooser.is_open, app.composer.text, plain_screen(app))
                app.composer.set_value("")
                await pilot.press("alt+t")
                await pilot.pause(0.4)
                return quiet, app.chooser.picker.kind if app.chooser.is_open else None
            (opened, text, screen), later = run(box, scenario, size=(146, 44))
            self.assertFalse(opened)
            self.assertEqual(text, "hi")
            self.assertIn("Plan ready: 3 tasks.", screen)                 # one line, not the card
            self.assertIn("Alt+T: see the plan and start it", screen)
            self.assertNotIn('plan for "add a login page"', screen)
            self.assertEqual(later, "job-plan")

    def test_typing_then_deleting_it_still_counts_as_busy(self):
        with box_for(FAKE_DELAY="0.05") as box:
            async def scenario(pilot, app):
                await to(pilot, app, "codex")
                app.composer.set_value("/tasks add a login page")
                await pilot.press("enter")
                await pilot.press("h", "i", "backspace", "backspace")   # typed, then took it back
                await until(pilot, lambda: app.plan_wait is not None, timeout=30)
                await pilot.pause(0.4)
                return app.composer.text, app.chooser.is_open
            self.assertEqual(run(box, scenario, size=(146, 44)), ("", False))

    def test_a_plan_he_waits_for_opens_as_before(self):
        with box_for() as box:
            async def scenario(pilot, app):
                await plan(pilot, app)                                 # his own /tasks line, then he waits
                return app.chooser.picker.kind if app.chooser.is_open else None
            self.assertEqual(run(box, scenario, size=(146, 44)), "job-plan")


if __name__ == "__main__":
    unittest.main()
