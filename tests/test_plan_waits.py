"""What he did in his first minute, replayed with the stand-ins: a plan (or a task card) waits
while he chats, uses Alt+R, presses Esc and Tab; it never cuts into his chat, Esc never throws it
away, and Ctrl+R / Alt+R never pass a turn xframe asked for itself (a plan, the supervisor's advice,
a job's task). Stand-in agents only."""

import json
import sqlite3
import unittest

from helpers import Sandbox

from controller.store import Store
from test_app import plain_screen, until
from test_phase2_screen import box_for, plan
from test_step16 import run, send, to
from test_team import PLAN, team_box

CARD = 'plan for "add a login page"'


def rows(app):
    return [c.cells[0][0] for c in app.chooser.matches] if app.chooser.is_open else []


def kind(app):
    return app.chooser.picker.kind if app.chooser.is_open else None


async def reply_ends(pilot, app, text):
    finished = app.turns_finished
    await send(pilot, app, text)
    await until(pilot, lambda: app.turns_finished > finished and not app.running, timeout=30)
    await pilot.pause(0.3)


class PlanWhileHeChats(unittest.TestCase):
    def test_his_first_minute(self):
        with Sandbox(FAKE_DELAY="0.03", FAKE_JOB_SCRIPT="{}", FAKE_TEAM_PLAN=json.dumps(PLAN)) as box:
            async def scenario(pilot, app):
                seen = {}
                await to(pilot, app, "codex")
                app.composer.set_value("/team add a login page")
                await pilot.press("enter")
                await pilot.pause(0.3)
                await pilot.press("enter")                        # the supervisor: Codex
                await pilot.pause(0.3)
                await pilot.press("enter")                        # let it pick from all: the plan is made now
                await to(pilot, app, "claude")                    # meanwhile he talks to the other agent
                await send(pilot, app, "hello")
                await until(pilot, lambda: app.plan_wait is not None and not app.running, timeout=30)
                await pilot.pause(0.4)
                seen["arrived"] = (plain_screen(app), kind(app))
                await reply_ends(pilot, app, "one more thing")    # he goes on chatting
                seen["chatting"] = plain_screen(app)
                await pilot.press("alt+t")                        # he opens it
                await pilot.pause(0.4)
                seen["opened"] = (plain_screen(app), rows(app))
                await pilot.press("w")
                await pilot.pause(0.3)
                await pilot.press("escape")                       # change a worker, then Esc: back to its menu
                await pilot.pause(0.3)
                seen["worker esc"] = kind(app)
                await pilot.press("e")
                await pilot.pause(0.3)
                await pilot.press("escape")                       # "what should change?", then Esc: back to its menu
                await pilot.pause(0.3)
                seen["edit esc"] = kind(app)
                await pilot.press("escape")                       # Esc on the menu: only closes it
                await pilot.pause(0.3)
                seen["esc"] = (kind(app), app.plan_wait is not None, plain_screen(app))
                await pilot.press("alt+t")
                await pilot.pause(0.4)
                seen["again"] = (rows(app), plain_screen(app).count(CARD))
                await pilot.press("escape")
                await pilot.pause(0.2)
                await to(pilot, app, "codex")
                await reply_ends(pilot, app, "hi codex")          # a chat reply of the other agent
                await to(pilot, app, "claude")
                await pilot.press("alt+r")                        # auto on
                await pilot.pause(0.3)
                seen["auto on"] = app.auto is not None
                await pilot.press("escape")                       # the status line says "esc stops"
                await pilot.pause(0.3)
                seen["auto esc"] = (app.auto is None, app.plan_wait is not None)
                await until(pilot, lambda: not app.running, timeout=30)
                await pilot.press("alt+t")
                await pilot.pause(0.4)
                seen["after auto"] = rows(app)
                await pilot.press("d")                            # only "drop" throws it away
                await pilot.pause(0.4)
                seen["dropped"] = (app.plan_wait, plain_screen(app))
                await pilot.press("alt+t")
                await pilot.pause(0.4)
                seen["after drop"] = (kind(app), rows(app))
                return seen
            seen = run(box, scenario, size=(146, 60))
            screen, menu = seen["arrived"]
            self.assertIn("● Supervisor   Plan ready: 2 tasks.", screen)      # one short line...
            self.assertIn("Alt+T: see the plan and start it", screen)
            self.assertNotIn(CARD, screen)                                     # ...not the card
            self.assertIsNone(menu)
            self.assertNotIn(CARD, seen["chatting"])
            opened, menu_rows = seen["opened"]
            self.assertIn(CARD, opened)                                        # the card, above its menu
            self.assertEqual(menu_rows, ["start", "edit", "change a worker", "drop"])
            for gone in ("Enter start", "Esc drop"):
                self.assertNotIn(gone, opened)
            self.assertIn("Enter also freezes the 2 checks", opened)
            self.assertEqual((seen["worker esc"], seen["edit esc"]), ("job-plan", "job-plan"))
            menu, waits, screen = seen["esc"]
            self.assertIsNone(menu)
            self.assertTrue(waits)                                             # Esc kept it
            self.assertNotIn("List dropped", screen)
            again_rows, cards = seen["again"]
            self.assertEqual(again_rows, ["start", "edit", "change a worker", "drop"])
            self.assertEqual(cards, 1)                                         # no second copy
            self.assertTrue(seen["auto on"])
            self.assertEqual(seen["auto esc"], (True, True))                   # Esc stopped auto, not the plan
            self.assertEqual(seen["after auto"], ["start", "edit", "change a worker", "drop"])
            gone, screen = seen["dropped"]
            self.assertIsNone(gone)
            self.assertIn("List dropped. Nothing ran.", screen)
            self.assertEqual(seen["after drop"][0], "jobs")
            self.assertNotIn("start", seen["after drop"][1])
            # Auto passed Codex's chat reply, never the plan's JSON.
            sent = [c["argv"][-1] for c in box.turn_calls() if c["agent"] == "claude"]
            self.assertFalse(any('"why"' in text or '"check"' in text for text in sent))

    def test_the_plan_is_right_above_its_menu_after_a_reply_grew_under_it(self):
        """A reply that runs while he opens the plan, and finishes (moving to the bottom): with the
        menu still open (A), and after Esc and a second Alt+T (B), the plan is right above its menu."""
        def plan_above_menu(screen):
            lines = [line.rstrip(" │▕") for line in screen.splitlines()]
            title = next(n for n, line in enumerate(lines) if "the supervisor made this list" in line)
            return "\n".join(lines[max(0, title - 10):title])

        with Sandbox(FAKE_DELAY="0.03", FAKE_JOB_SCRIPT="{}", FAKE_TEAM_PLAN=json.dumps(PLAN)) as box:
            async def scenario(pilot, app):
                await to(pilot, app, "codex")
                app.composer.set_value("/team add a login page")
                await pilot.press("enter")
                await pilot.pause(0.3)
                await pilot.press("enter")
                await pilot.pause(0.3)
                await pilot.press("enter")
                await to(pilot, app, "claude")
                await send(pilot, app, "hello")                   # busy: the plan comes as one line
                await until(pilot, lambda: app.plan_wait is not None and not app.running, timeout=30)
                await pilot.pause(0.3)
                seen = {}
                for step, esc in (("A", False), ("B", True)):
                    finished = app.turns_finished
                    await send(pilot, app, f"[fake:slow] tell me more {step}")
                    await until(pilot, lambda: "note.txt" in plain_screen(app).split(f"tell me more {step}")[-1],
                                timeout=30)                       # its reply is running, on screen
                    await pilot.press("alt+t")
                    await pilot.pause(0.4)
                    if esc:
                        await pilot.press("escape")
                    await until(pilot, lambda: app.turns_finished > finished and not app.running, timeout=60)
                    await pilot.pause(0.6)                        # it finished and moved to the bottom
                    if esc:
                        await pilot.press("alt+t")
                        await pilot.pause(0.5)
                    seen[step] = (plain_screen(app), rows(app))
                    await pilot.press("escape")
                    await pilot.pause(0.3)
                return seen
            seen = run(box, scenario, size=(146, 32))
            for step in ("A", "B"):
                screen, menu = seen[step]
                self.assertEqual(menu, ["start", "edit", "change a worker", "drop"], step)
                above = plan_above_menu(screen)
                for words in ("build the login form", "polish the form", "Enter also freezes the 2 checks"):
                    self.assertIn(words, above, step)              # the plan, right above its menu

    def test_a_plan_he_waits_for_opens_with_its_card_and_esc_keeps_it(self):
        with box_for() as box:
            async def scenario(pilot, app):
                await plan(pilot, app)
                first = (kind(app), plain_screen(app).count('plan for "add a login page"'))
                await pilot.press("escape")
                await pilot.pause(0.3)
                await pilot.press("alt+t")
                await pilot.pause(0.4)
                return first, kind(app), plain_screen(app).count('plan for "add a login page"'), app.plan_wait is not None
            (menu, cards), again, cards_after, waits = run(box, scenario, size=(146, 44))
            self.assertEqual((menu, cards), ("job-plan", 1))
            self.assertEqual((again, cards_after, waits), ("job-plan", 1, True))


class TaskCardWhileHeChats(unittest.TestCase):
    def check(self, script, state, menu):
        with box_for(script=script) as box:
            async def scenario(pilot, app):
                await plan(pilot, app)
                await pilot.press("enter")
                store = Store(sqlite3.connect(box.db_path))
                if state == "interrupted":
                    await until(pilot, lambda: [c for c in box.calls() if c["agent"] == "grandchild"], timeout=20)
                    await pilot.press("escape")                   # cut off
                await until(pilot, lambda: store.task(1)["state"] == state and app.job_run is None, timeout=30)
                await pilot.pause(0.3)
                await to(pilot, app, "claude")
                await reply_ends(pilot, app, "hello")             # he chats with the other agent
                await pilot.press("alt+r")
                await pilot.pause(0.3)
                await pilot.press("escape")
                await pilot.pause(0.2)
                await pilot.press("escape")
                await pilot.pause(0.3)
                await until(pilot, lambda: not app.running, timeout=30)
                await pilot.press("tab")
                await pilot.pause(0.3)
                app.end_switch_mode()
                await pilot.pause(0.2)
                await pilot.press("alt+t")
                await pilot.pause(0.5)
                return kind(app), store.task(1)["state"]
            self.assertEqual(run(box, scenario, size=(146, 44)), (menu, state))

    def test_a_task_that_waits_for_review(self):
        self.check({"build the login form": {"write": "form.html"}}, "awaiting_review", "job-review")

    def test_a_cut_off_task(self):
        self.check({"build the login form": {"mode": "hang"}}, "interrupted", "job-stopped")


class RelayPassesOnlyChat(unittest.TestCase):
    def test_a_plan_an_advice_and_a_task_turn_are_never_passed(self):
        script = {"build the login form": {"write": "form.html", "report": "yes,yes,yes"}}
        with team_box(script, FAKE_ADVICE="accept|Done boss, it works. I say accept.|none") as box:
            async def scenario(pilot, app):
                from test_done import team_try
                await team_try(pilot, app)                        # Codex: a plan, a task try, an advice turn
                await to(pilot, app, "claude")
                before = app.relay_candidates()
                await pilot.press("ctrl+r")
                await pilot.pause(0.3)
                attached = app.attachment
                await pilot.press("alt+r")
                await pilot.pause(0.3)
                auto = app.auto
                screen = plain_screen(app)
                await to(pilot, app, "codex")
                await reply_ends(pilot, app, "hi codex")          # a reply to his own message
                await to(pilot, app, "claude")
                after = app.relay_candidates()
                # A turn that is a job's task try is never passed either (its session is the
                # task's own, so it does not show here; this marks a chat turn as one to check).
                app.ws.db.execute("INSERT INTO attempts(task_id, number, workspace, agent, started, outcome, turn_id) "
                                  "VALUES (1, 9, 'x', 'codex', 0, 'ended', ?)", (after[0]["id"],))
                app.ws.db.commit()
                return before, attached, auto, screen, after, app.relay_candidates()
            before, attached, auto, screen, after, as_task = run(box, scenario, size=(146, 44))
            self.assertEqual(as_task, [])
            self.assertEqual(before, [])
            self.assertIsNone(attached)
            self.assertIsNone(auto)
            self.assertIn("No finished reply from another agent to attach yet.", screen)
            self.assertIn("Nothing to pass yet", screen)
            self.assertEqual(len(after), 1)                                    # only his own chat reply
            self.assertNotIn('"why"', after[0]["text"])
            self.assertNotIn("advice:", after[0]["text"])


if __name__ == "__main__":
    unittest.main()
