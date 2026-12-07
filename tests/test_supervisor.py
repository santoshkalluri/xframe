"""The supervisor looks before it plans, accepts or rejects tasks itself (xframe's facts are the
hard limit), the chat stays quiet while the job runs, and the owner gets one message for the whole
job. Stand-in agents only."""

import json
import sqlite3
import unittest

from helpers import Sandbox

from controller.store import Store
from test_app import plain_screen, until
from test_step16 import run, send, to
from test_team import start_team

ONE = [{"task": "build the login form", "agent": "codex", "model": "gpt-6.2-sol", "why": "small edit",
        "after": [], "check": "test -f form.html"}]
TWO = ONE + [{"task": "write the readme", "agent": "codex", "model": "gpt-6.2-sol", "why": "small edit",
              "after": [1], "check": "test -f README.md"}]
WRITES = {"build the login form": {"write": "form.html", "report": "yes,yes,yes"},
          "write the readme": {"write": "README.md", "report": "yes,yes,yes"}}
ACCEPT = "accept|Done boss ✅ It works. I say accept.|none"
REJECT = "reject|The title is missing. I say reject.|add the title"


def team(plan=ONE, script=WRITES, **env):
    env.setdefault("FAKE_DELAY", "0.005")
    env.setdefault("FAKE_ADVICE", ACCEPT)
    return Sandbox(FAKE_JOB_SCRIPT=json.dumps(script), FAKE_TEAM_PLAN=json.dumps(plan), **env)


def store_of(box):
    return Store(sqlite3.connect(box.db_path))


async def started(pilot, app):
    await start_team(pilot, app)
    await pilot.press("enter")                                    # start


async def ends(pilot, app, words="Alt+T: accept or reject", timeout=60):
    await until(pilot, lambda: words in plain_screen(app) and app.job_run is None, timeout=timeout)
    await pilot.pause(0.5)


def kind(app):
    return app.chooser.picker.kind if app.chooser.is_open else None


class LooksFirst(unittest.TestCase):
    def test_the_plan_card_says_what_it_looked_at_and_what_it_changed(self):
        for look, writes, line in (("3", "", "made after looking at the folder: 3 steps in"),
                                   ("0", "", "the supervisor opened nothing before planning"),
                                   ("2", "notes.txt", "the supervisor changed files while planning: notes.txt")):
            with team(FAKE_PLAN_LOOK=look) as box:
                if writes:
                    import os
                    os.environ["FAKE_PLAN_WRITES"] = str(box.workspace / writes)

                async def scenario(pilot, app):
                    await start_team(pilot, app)
                    return plain_screen(app)
                self.assertIn(line, run(box, scenario, size=(146, 50)), look)

    def test_the_prompt_asks_it_to_look_and_not_split(self):
        with team() as box:
            async def scenario(pilot, app):
                await start_team(pilot, app)
            run(box, scenario, size=(146, 50))
            asked = next(c["argv"][-1] for c in box.turn_calls() if c["argv"][-1].startswith("Plan this job"))
            self.assertIn("First look at the folder: list it and read what you need", asked)
            self.assertIn("If one worker can do the job in one go, answer with ONE task.", asked)
            self.assertIn("creating a folder, for example", asked)

    def test_a_claude_supervisor_counts_each_tool_once(self):
        with team(FAKE_PLAN_LOOK="3") as box:
            async def scenario(pilot, app):
                await to(pilot, app, "claude")
                app.composer.set_value("/team add a login page")
                await pilot.press("enter")
                await pilot.pause(0.3)
                await pilot.press("enter")                            # the supervisor: Claude Code (selected)
                await pilot.pause(0.3)
                await pilot.press("enter")
                await until(pilot, lambda: app.plan_wait is not None, timeout=30)
                await pilot.pause(0.4)
                return plain_screen(app)
            screen = run(box, scenario, size=(146, 50))
            rows = sqlite3.connect(box.db_path).execute(
                "SELECT json_extract(payload, '$.id') FROM turn_events WHERE kind='tool_start'").fetchall()
            self.assertEqual(len(rows), 6)                    # Claude logs each tool twice under one id
            self.assertEqual(len(set(rows)), 3)
            self.assertRegex(screen, r"● the supervisor looked at the folder for \d+ s · 3 steps")
            self.assertIn("made after looking at the folder: 3 steps in", screen)   # the card: the same number

    def test_a_one_task_plan_that_waits_says_one_agent_is_enough(self):
        with team(FAKE_DELAY="0.03") as box:
            async def scenario(pilot, app):
                await to(pilot, app, "codex")
                app.composer.set_value("/team add a login page")
                await pilot.press("enter")
                await pilot.pause(0.3)
                await pilot.press("enter")
                await pilot.pause(0.3)
                await pilot.press("enter")
                await to(pilot, app, "claude")
                await send(pilot, app, "hello")                   # busy: the one line
                await until(pilot, lambda: app.plan_wait is not None and not app.running, timeout=30)
                await pilot.pause(0.3)
                return plain_screen(app)
            self.assertIn("● Supervisor   Plan ready: one task. One agent is enough.", run(box, scenario, (146, 44)))


class SupervisorDecides(unittest.TestCase):
    def test_accept_goes_on_by_itself_and_the_chat_stays_quiet(self):
        with team(TWO) as box:
            async def scenario(pilot, app):
                await started(pilot, app)
                await ends(pilot, app)
                quiet, menu = plain_screen(app), kind(app)
                await pilot.press("alt+t")
                await until(pilot, lambda: kind(app) == "job-end")
                return quiet, menu, plain_screen(app)
            screen, menu, review = run(box, scenario, size=(146, 50))
            store = Store(box.db)
            self.assertEqual([store.accepted_by(t["id"]) for t in store.tasks(1)], ["supervisor", "supervisor"])
            self.assertEqual(store.job(1)["state"], "active")        # not closed: it waits for him
            self.assertIsNone(menu)                                    # nothing opened by itself
            self.assertRegex(screen, r"● team job · 2 tasks · worked for \d+ s")      # its one line
            self.assertEqual(screen.count("accepted by the supervisor"), 2)           # the panel
            self.assertNotIn("accepted task", screen)                                # nothing per task in the chat
            self.assertNotIn("I did the task.", screen)              # no worker stream in the chat
            self.assertIn("I did the task.", review)                 # the owner can read the result before accepting
            self.assertEqual(screen.count("Alt+T: accept or reject"), 1)            # the end message only

    def test_an_accept_of_a_failed_check_is_blocked_and_goes_back(self):
        script = {"build the login form": {"write": "form.html", "on_try": 2, "report": "yes,yes,yes"}}
        with team(script=script) as box:
            async def scenario(pilot, app):
                await started(pilot, app)
                await ends(pilot, app)
                return plain_screen(app)
            screen = run(box, scenario, size=(146, 50))
            store = store_of(box)
            self.assertNotIn("blocked the accept of task 1", screen)                  # not in the chat
            self.assertIn("▪ xframe blocked 1 accept: the check failed → back to the worker", screen)   # the panel
            self.assertEqual((store.blocked_accepts(1), store.tries_used(1), store.accepted_by(1)), (1, 2, "supervisor"))
            prompts = [json.loads(p)["text"] for (p,) in sqlite3.connect(box.db_path).execute(
                "SELECT payload FROM turn_events WHERE kind='user'")]
            self.assertTrue(any("was rejected by xframe: xframe blocked the accept: the check failed" in p
                                for p in prompts))

    def test_an_accept_after_a_changed_test_file_is_blocked(self):
        plan = [dict(ONE[0], check="test -f form.html && test -f tests/test_form.py")]
        script = {"build the login form": {"write": ["form.html", "tests/test_form.py"], "report": "yes,yes,yes"}}
        with team(plan, script) as box:
            (box.workspace / "tests").mkdir()
            (box.workspace / "tests" / "test_form.py").write_text("assert True\n")

            async def scenario(pilot, app):
                await started(pilot, app)
                await ends(pilot, app)
                return plain_screen(app)
            screen = run(box, scenario, size=(146, 50))
            self.assertIn("a test file the check uses was changed", screen)
            store = store_of(box)
            self.assertEqual((store.blocked_accepts(1), store.tries_used(1), store.accepted_by(1)), (3, 3, None))
            for attempt in store.attempts(1):
                self.assertFalse(any(e["kind"] == "check" for e in store.evidence(attempt["id"])))

    def test_reject_then_accept(self):
        with team(FAKE_ADVICE=REJECT, FAKE_ADVICE_LATER=ACCEPT) as box:
            async def scenario(pilot, app):
                await started(pilot, app)
                await ends(pilot, app)
                return plain_screen(app)
            screen = run(box, scenario, size=(146, 50))
            store = store_of(box)
            self.assertNotIn("sent task 1 back", screen)                              # not in the chat
            self.assertEqual((store.tries_used(1), store.accepted_by(1)), (2, "supervisor"))
            self.assertEqual([r["note"] for r in store.reviews(1) if r["decision"] == "reject"], ["add the title"])
            self.assertIn("sent back 1×", screen)                       # the panel

    def test_tries_used_up_without_an_accept_he_is_asked(self):
        with team(FAKE_ADVICE=REJECT) as box:
            async def scenario(pilot, app):
                await started(pilot, app)
                await ends(pilot, app)
                screen = plain_screen(app)
                await pilot.press("alt+t")
                await pilot.pause(0.4)
                return screen, kind(app), [c.cells[0][0] for c in app.chooser.matches]
            screen, menu, rows = run(box, scenario, size=(146, 50))
            self.assertIn("● Supervisor   Boss, one thing needs you. Task 1 is still not right after 3 tries", screen)
            self.assertEqual(menu, "job-review")
            self.assertEqual(rows[:3], ["accept anyway", "reject: no tries left, it is marked failed",
                                        "details (check it yourself)"])
            self.assertEqual(store_of(box).task(1)["state"], "awaiting_review")

    def test_advice_that_cannot_be_read_asks_him(self):
        with team(FAKE_ADVICE="bad") as box:
            async def scenario(pilot, app):
                await started(pilot, app)
                await ends(pilot, app)
                screen = plain_screen(app)
                await pilot.press("alt+t")
                await pilot.pause(0.4)
                return screen, kind(app)
            screen, menu = run(box, scenario, size=(146, 50))
            self.assertIn("▪ xframe       one thing needs you: the supervisor's advice on task 1 could not be read",
                          screen)
            self.assertEqual(menu, "job-review")

    def test_no_check_waits_for_owner_and_owner_accept_stays_unverified(self):
        with team([dict(ONE[0], check="")]) as box:
            async def scenario(pilot, app):
                await started(pilot, app)
                await ends(pilot, app)
                self.assertEqual(app.jobs.task(1)["state"], "awaiting_review")
                self.assertIsNone(app.jobs.accepted_by(1))
                review = plain_screen(app)
                self.assertIn("I did the task.", review)
                self.assertLess(review.index("I did the task."), review.index("Alt+T: accept or reject"))
                self.assertNotIn("xframe-report", review)
                await pilot.press("alt+t")
                await until(pilot, lambda: kind(app) == "job-review")
                await pilot.press("a")
                await until(pilot, lambda: "1 unverified" in plain_screen(app))
                return plain_screen(app)
            screen = run(box, scenario, size=(146, 50))
            self.assertIn("0 checks passed, 1 unverified", screen)
            self.assertEqual(store_of(box).accepted_by(1), "you")


class OneMessage(unittest.TestCase):
    def test_a_one_task_job_reuses_its_report_with_no_extra_turn(self):
        with team() as box:
            async def scenario(pilot, app):
                await started(pilot, app)
                await ends(pilot, app)
                return plain_screen(app)
            screen = run(box, scenario, size=(146, 50))
            self.assertIn("● Supervisor   Done boss ✅ It works. I say accept.", screen)
            self.assertIn("I did the task.", screen)
            self.assertRegex(screen, r"▪ xframe       1 task accepted · 1 check passed · 1 try · 0 accepts blocked · "
                                     r"1 file changed · \d+k tokens")
            self.assertFalse([c for c in box.turn_calls() if c["argv"][-1].startswith("Sum up this job.")])

    def test_several_tasks_get_one_end_turn(self):
        with team(TWO) as box:
            async def scenario(pilot, app):
                await started(pilot, app)
                await ends(pilot, app)
                return plain_screen(app)
            screen = run(box, scenario, size=(146, 50))
            self.assertIn("● Supervisor   Done boss ✅ The whole job is done and the checks passed. I say accept.", screen)
            self.assertIn("▪ xframe       2 tasks accepted · 2 checks passed · 2 tries", screen)
            ends_asked = [c["argv"][-1] for c in box.turn_calls() if c["argv"][-1].startswith("Sum up this job.")]
            self.assertEqual(len(ends_asked), 1)
            self.assertIn("task 1: build the login form · accepted by the supervisor", ends_asked[0])

    def test_an_end_turn_that_fails_leaves_xframes_line_alone(self):
        for said in ("empty", "wait"):
            with team(TWO, FAKE_END=said) as box:
                async def scenario(pilot, app):
                    app.advice_seconds = 1
                    await started(pilot, app)
                    await ends(pilot, app)
                    return plain_screen(app)
                screen = run(box, scenario, size=(146, 50))
                self.assertIn("the supervisor gave no summary", " ".join(screen.split()), said)
                self.assertNotIn("The whole job is done", screen, said)

    def test_accept_ends_the_job_and_keeps_his_own_entry(self):
        with team() as box:
            async def scenario(pilot, app):
                await started(pilot, app)
                await ends(pilot, app)
                await pilot.press("alt+t")
                await pilot.pause(0.3)
                rows = [c.cells[0][0] for c in app.chooser.matches]
                said = app.chooser.matches[0].cells[2][0]
                await pilot.press("a")
                await pilot.pause(0.6)
                return rows, said, plain_screen(app), "codex" in app.panes
            rows, said, screen, supervisor = run(box, scenario, size=(146, 50))
            self.assertEqual(rows, ["accept", "reject: tell the supervisor what to fix", "details (check it yourself)"])
            self.assertEqual(said, "the job is done")             # his own entry: nothing is closed
            self.assertIn("✓ job done · accepted by you.", screen)
            self.assertTrue(supervisor)                       # his Codex entry was there before the job: it stays
            self.assertNotIn("closed here", screen)
            self.assertEqual(Store(box.db).job(1)["state"], "done")

    def test_a_job_level_reject_adds_tasks_and_ends_again(self):
        with team() as box:
            async def scenario(pilot, app):
                await started(pilot, app)
                await ends(pilot, app)
                await pilot.press("alt+t")
                await pilot.pause(0.3)
                await pilot.press("r")
                await pilot.pause(0.2)
                app.composer.set_value("also a bye page")
                await pilot.press("enter")
                await until(pilot, lambda: kind(app) == "job-plan", timeout=30)
                self.assertEqual(len(app.jobs.tasks(1)), 1)
                self.assertIn("check: true", plain_screen(app))
                await pilot.press("enter")
                await until(pilot, lambda: app.jobs.task(2)["state"] == "completed" and app.job_run is None, timeout=60)
                await ends(pilot, app, "Sum up" if False else "2 tasks accepted")
                return plain_screen(app)
            screen = run(box, scenario, size=(146, 50))
            self.assertIn("▪ xframe       2 tasks accepted", screen)                     # the end message again
            store = store_of(box)
            self.assertEqual([t["state"] for t in store.tasks(1)], ["completed", "completed"])
            self.assertEqual(store.job(1)["state"], "active")

    def test_details_and_esc_on_the_end_menu(self):
        with team() as box:
            async def scenario(pilot, app):
                await started(pilot, app)
                await ends(pilot, app)
                await pilot.press("alt+t")
                await pilot.pause(0.3)
                await pilot.press("v")
                await pilot.pause(0.3)
                tries = kind(app)
                await pilot.press("enter")
                await pilot.pause(0.5)
                view = plain_screen(app)
                await pilot.press("escape")
                await pilot.press("alt+t")
                await pilot.pause(0.3)
                await pilot.press("r")
                await pilot.pause(0.2)
                await pilot.press("escape")                      # Esc on "What is wrong?": the menu again
                await pilot.pause(0.3)
                return tries, view, kind(app)
            tries, view, back = run(box, scenario, size=(146, 60))
            self.assertEqual(tries, "job-tries")
            self.assertIn("task 1 · try 1 · build the login form", view)
            self.assertEqual(back, "job-end")


class QuietWhileHeChats(unittest.TestCase):
    def test_he_chats_while_it_runs_and_the_end_waits_through_alt_r_and_esc(self):
        script = {"build the login form": {"write": "form.html", "report": "yes,yes,yes", "mode": "slow"}}
        with team(script=script, FAKE_DELAY="0.02") as box:
            async def scenario(pilot, app):
                await started(pilot, app)
                await until(pilot, lambda: app.job_run is not None, timeout=20)
                await to(pilot, app, "claude")
                finished = app.turns_finished
                await send(pilot, app, "hello")
                await until(pilot, lambda: app.turns_finished > finished, timeout=30)
                during = plain_screen(app)
                await ends(pilot, app, "Alt+T: see it")        # he is with Claude: the end is one line
                await pilot.press("alt+t")
                await pilot.pause(0.3)
                first = kind(app)
                await pilot.press("escape")
                await pilot.press("alt+r")
                await pilot.pause(0.3)
                await pilot.press("escape")
                await pilot.pause(0.2)
                await pilot.press("escape")
                await until(pilot, lambda: not app.running, timeout=30)
                await pilot.press("alt+t")
                await pilot.pause(0.4)
                return during, first, kind(app)
            during, first, again = run(box, scenario, size=(146, 50))
            self.assertRegex(during, r"(◐ team job · task 1 of 1 · try 1 · Codex · gpt-6.2-sol working \dm \d\ds|"
                                     r"● team job · 1 task · worked for \d+ s)")      # its one line
            self.assertNotIn("I did the task.", during)
            self.assertEqual((first, again), ("job-end", "job-end"))


class Restart(unittest.TestCase):
    def test_an_accepted_task_stays_accepted_and_the_end_message_comes_back(self):
        with team(TWO) as box:
            async def scenario(pilot, app):
                await started(pilot, app)
                await ends(pilot, app)
            run(box, scenario, size=(146, 50))

            async def again(pilot, app):
                await until(pilot, lambda: "Alt+T: accept or reject" in plain_screen(app), timeout=10)
                await pilot.pause(0.5)
                screen, menu = plain_screen(app), kind(app)
                await pilot.press("alt+t")
                await until(pilot, lambda: kind(app) == "job-end")
                self.assertIn("I did the task.", plain_screen(app))
                return screen, menu
            screen, menu = run(box, again, size=(146, 50))
            self.assertIn("▪ xframe       2 tasks accepted", screen)
            self.assertIn("The whole job is done", screen)                   # its stored words, no new turn
            self.assertIn("accepted by the supervisor", screen)
            self.assertIsNone(menu)
            self.assertEqual(len([c for c in box.turn_calls() if c["argv"][-1].startswith("Sum up this job.")]), 1)

    def test_a_restart_in_the_middle_keeps_what_the_supervisor_accepted(self):
        script = {"build the login form": {"write": "form.html", "report": "yes,yes,yes"},
                  "write the readme": {"mode": "hang"}}
        with team(TWO, script) as box:
            async def scenario(pilot, app):
                await started(pilot, app)
                await until(pilot, lambda: app.jobs.task(1)["state"] == "completed" and app.job_run is not None
                            and app.job_run.task_id == 2, timeout=40)
                await until(pilot, lambda: [c for c in box.calls() if c["agent"] == "grandchild"], timeout=20)
            run(box, scenario, size=(146, 50))                              # xframe closed mid-try

            async def again(pilot, app):
                await until(pilot, lambda: "Alt+T: start it again or close this job" in plain_screen(app), timeout=10)
                await pilot.pause(0.4)
                return plain_screen(app)
            screen = run(box, again, size=(146, 50))
            store = store_of(box)
            self.assertEqual(store.accepted_by(1), "supervisor")
            self.assertIn("accepted by the supervisor", screen)
            self.assertIn("! task 2 was cut off", screen)


THREE = TWO + [{"task": "write the notes", "agent": "codex", "model": "gpt-6.2-sol", "why": "small edit",
                "after": [2], "check": "test -f NOTES.md"}]
WRITES3 = dict(WRITES, **{"write the notes": {"write": "NOTES.md", "report": "yes,yes,yes"}})


def said(widget):
    text = getattr(widget, "text", None)
    return text.plain if hasattr(text, "plain") else ""


class OneLineInTheChat(unittest.TestCase):
    def test_the_plan_turn_is_one_line_whichever_entry_is_selected(self):
        with team(FAKE_PLAN_LOOK="9", FAKE_DELAY="0.12") as box:
            async def scenario(pilot, app):
                await to(pilot, app, "claude")
                finished = app.turns_finished
                await send(pilot, app, "hello")                       # two agents in use: others' turns fold
                await until(pilot, lambda: app.turns_finished > finished, timeout=30)
                await to(pilot, app, "codex")
                app.composer.set_value("/team add a login page")
                await pilot.press("enter")
                await pilot.pause(0.3)
                await pilot.press("enter")                            # the supervisor: Codex (the selected entry)
                await pilot.pause(0.3)
                await pilot.press("enter")                            # all workers
                await until(pilot, lambda: "the supervisor is looking at the folder first" in plain_screen(app),
                            timeout=20)
                await to(pilot, app, "claude")                        # another entry selected while it looks
                await until(pilot, lambda: len(app.panes["codex"].look_steps) >= 3, timeout=20)
                during = plain_screen(app)
                await until(pilot, lambda: app.plan_wait is not None, timeout=30)
                await pilot.pause(0.4)
                return during, plain_screen(app)
            during, after = run(box, scenario, size=(146, 32))
            self.assertRegex(during, r"◐ the supervisor is looking at the folder first … · \d steps · \d+ s")
            self.assertRegex(after, r"● the supervisor looked at the folder for \d+ s · 9 steps")
            for screen in (during, after):
                self.assertNotIn("ls -la", screen)                    # no tool rows
                self.assertNotIn("Shell", screen)

    def test_a_three_task_job_is_one_line_and_the_end_message_between_his_messages(self):
        from ui.items import Line
        with team(THREE, WRITES3) as box:
            async def scenario(pilot, app):
                await started(pilot, app)
                await until(pilot, lambda: app.job_run is not None, timeout=20)
                await to(pilot, app, "claude")
                finished = app.turns_finished
                await send(pilot, app, "first")
                await until(pilot, lambda: app.turns_finished > finished, timeout=30)
                await ends(pilot, app, "Alt+T: see it")        # he is with Claude: the end is one line
                finished = app.turns_finished
                await send(pilot, app, "second")
                await until(pilot, lambda: app.turns_finished > finished and not app.running, timeout=30)
                await pilot.pause(0.4)
                kids = [w for w in app.transcript.children if w.display]
                from ui.items import ReplyBlock, UserMessage
                his = {w for w in kids if isinstance(w, (UserMessage, ReplyBlock)) and w.agent == "claude"}
                bands = [w for w in kids if w in his and isinstance(w, UserMessage)]
                start = next(i for i, w in enumerate(kids) if "You approved the list" in said(w))
                between = [w for w in kids[start + 1:kids.index(bands[-1])] if w not in his]
                return ([said(w) for w in between], between[0] is app.job_lines.get(1),
                        kids.index(bands[0]) < kids.index(bands[-1]), isinstance(between[0], Line))
            between, is_job_line, ordered, _ = run(box, scenario, size=(146, 60))
            self.assertTrue(is_job_line and ordered)
            self.assertEqual(len(between), 3, between)                # the job line + the end's one line + its hint
            self.assertRegex(between[0], r"^● team job · 3 tasks · worked for \d+ s$")
            self.assertEqual(between[1], "● Supervisor   Job done: 3 tasks.")
            self.assertEqual(between[2], "Alt+T: see it")

    def test_the_panel_names_why_xframe_blocked(self):
        script = {"build the login form": {"write": "form.html", "on_try": 2, "report": "yes,yes,yes"}}
        with team(script=script) as box:
            async def scenario(pilot, app):
                await started(pilot, app)
                await ends(pilot, app)
                one = app.panel_text(146).plain
                attempt = app.jobs.newest_attempt(1)["id"]
                app.jobs.block_accept(1, attempt, "a test file the check uses was changed")
                app.jobs.block_accept(1, attempt, "the check failed")
                return one, app.panel_text(146).plain
            one, three = run(box, scenario, size=(146, 50))
            self.assertIn("▪ xframe blocked 1 accept: the check failed → back to the worker", one)
            self.assertIn("▪ xframe blocked 3 accepts: the check failed (2), a test file the check uses was changed "
                          "(1) → back to the worker", three)

    def test_a_busy_supervisor_makes_the_advice_wait_not_him(self):
        script = {"build the login form": {"write": "form.html", "report": "yes,yes,yes", "mode": "slow"}}
        with team(script=script, FAKE_DELAY="0.03") as box:
            import os
            gate = box.workspace.parent / "gate"
            os.environ["FAKE_GATE"] = str(gate)

            async def scenario(pilot, app):
                await started(pilot, app)
                await send(pilot, app, "[fake:gate] how is it going?")   # to Codex: the supervisor's own entry
                await until(pilot, lambda: "waiting for the supervisor (busy in your chat)" in plain_screen(app),
                            timeout=30)
                during = plain_screen(app)
                asked_during = [c for c in box.turn_calls() if c["argv"][-1].startswith("Advise on this try.")]
                gate.write_text("go\n")
                await ends(pilot, app, "Alt+T: see it")        # he chatted with it just now: one line
                return during, asked_during, plain_screen(app)
            during, asked_during, after = run(box, scenario, size=(146, 32))
            self.assertRegex(during, r"◐ team job · task 1 of 1 · try 1 · waiting for the supervisor \(busy in your chat\)")
            self.assertEqual(asked_during, [])                     # nothing was asked of it while it answered him
            self.assertNotIn("waits for you", during)                # the panel: not his turn either
            for screen in (during, after):
                self.assertNotRegex(screen, r"(?i)\bone thing needs you\b")
            store = store_of(box)
            self.assertEqual(store.accepted_by(1), "supervisor")
            self.assertIn("● Supervisor   Job done: 1 task.", after)

    def test_only_an_entry_xframe_opened_is_closed_at_the_end(self):
        async def accept_job(pilot, app, chat=False):
            await ends(pilot, app)
            if chat:                                             # he talks to the supervisor's entry
                finished = app.turns_finished
                await send(pilot, app, "thanks")
                await until(pilot, lambda: app.turns_finished > finished and not app.running, timeout=30)
            await pilot.press("alt+t")
            await pilot.pause(0.3)
            said = app.chooser.matches[0].cells[2][0]
            await pilot.press("a")
            await until(pilot, lambda: "job done" in plain_screen(app), timeout=20)
            await pilot.pause(0.6)
            return said

        async def made_supervisor(pilot, app, chat):
            await to(pilot, app, "codex")
            finished = app.turns_finished
            await send(pilot, app, "hi")                         # his Codex entry is in use before the job
            await until(pilot, lambda: app.turns_finished > finished and not app.running, timeout=30)
            app.composer.set_value("/team add a login page")
            await pilot.press("enter")
            await pilot.pause(0.3)
            app.chooser.index = next(i for i, c in enumerate(app.chooser.matches) if c.value == ("codex", "gpt-6.2-sol"))
            await pilot.press("enter")                           # Codex · gpt-6.2-sol: no entry has it yet
            await pilot.pause(0.3)
            await pilot.press("enter")
            await until(pilot, lambda: app.plan_wait is not None, timeout=30)
            await pilot.pause(0.4)
            made = [k for k, p in app.panes.items() if p.ws.entry_model == "gpt-6.2-sol"]
            await pilot.press("enter")
            said = await accept_job(pilot, app, chat)
            return made, list(app.panes), plain_screen(app), said

        for chat in (False, True):
            with team() as box:
                async def scenario(pilot, app):
                    return await made_supervisor(pilot, app, chat)
                made, panes, screen, said = run(box, scenario, size=(146, 50))
                self.assertEqual(len(made), 1)
                self.assertEqual(said, "the job is done" if chat else "the job is done; the supervisor is closed")
                self.assertIn("codex", panes)                     # his own Codex entry stays either way
                if chat:
                    self.assertIn(made[0], panes)                 # he chatted with it: his now, it stays
                    self.assertNotIn("closed here", screen)
                else:
                    self.assertNotIn(made[0], panes)              # xframe opened it for the job: closed
                    self.assertIn("closed here: the team job is done, so its supervisor is closed", screen)


class NormalJobUnchanged(unittest.TestCase):
    def test_a_tasks_job_still_waits_for_his_accept_and_shows_the_worker(self):
        from test_phase2_screen import box_for, plan
        with box_for() as box:
            async def scenario(pilot, app):
                await plan(pilot, app)
                await pilot.press("enter")
                await until(pilot, lambda: app.jobs.task(1)["state"] == "awaiting_review" and app.job_run is None,
                            timeout=30)
                await pilot.pause(0.4)
                return plain_screen(app)
            screen = run(box, scenario, size=(146, 50))
            self.assertIn("✅ task 1 ended · xframe's check passed · Alt+T: accept or reject", screen)
            self.assertIn("note.txt contained PLUM-204.", screen)          # the worker's own reply, as before
            self.assertIsNone(Store(box.db).accepted_by(1))


def folder_of(box):
    from textsafe import path_from_key
    return path_from_key(store_of(box).job(1)["workspace"])


def flat(screen):
    from test_team import joined
    return joined(screen)


class EveryTaskACheck(unittest.TestCase):
    def test_the_plan_prompts_ask_for_a_check_for_every_task(self):
        from controller import plan as planning
        from test_team import WORKERS
        asked = planning.team_plan_prompt("make a site", WORKERS, "/f")
        added = planning.team_add_prompt("make a site", "more", ["task one"], WORKERS, "/f")
        for prompt in (asked, added):
            self.assertIn("Give every task a check: xframe runs it after the task.", prompt)
            self.assertIn("test -s site/index.html", prompt)
            self.assertIn("python3 -m pytest -q tests/test_x.py", prompt)
            self.assertIn("grep -q hello hello.txt", prompt)
            self.assertIn("Leave the check empty only when no command can show the task is done.", prompt)

    def test_a_task_without_a_check_is_warned_on_the_card(self):
        from ui.theme import WARN
        with team([ONE[0], dict(TWO[1], check="")]) as box:
            async def scenario(pilot, app):
                await start_team(pilot, app)
                card = app.plan_card()
                warned = [card.plain[s.start:s.end] for s in card.spans if s.style == WARN]
                return plain_screen(app), warned
            screen, warned = run(box, scenario, size=(146, 50))
            self.assertIn("check: test -f form.html", screen)
            self.assertIn("check: none · xframe will not test this task", screen)
            self.assertEqual(screen.count("xframe will not test this task"), 1)     # only the task with none
            self.assertIn("none · xframe will not test this task", warned)

    def test_the_plan_ready_line_counts_the_tasks_without_a_check(self):
        for plan, line in (([ONE[0], dict(TWO[1], check="")], "● Supervisor   Plan ready: 2 tasks. 1 without a check."),
                           ([dict(ONE[0], check="")], "● Supervisor   Plan ready: one task. One agent is enough. "
                                                      "It has no check."),
                           (TWO, "● Supervisor   Plan ready: 2 tasks.\n")):
            with team(plan, FAKE_DELAY="0.03") as box:
                async def scenario(pilot, app):
                    await to(pilot, app, "codex")
                    app.composer.set_value("/team add a login page")
                    await pilot.press("enter")
                    await pilot.pause(0.3)
                    await pilot.press("enter")
                    await pilot.pause(0.3)
                    await pilot.press("enter")
                    await to(pilot, app, "claude")
                    await send(pilot, app, "hello")                   # busy: the one line
                    await until(pilot, lambda: app.plan_wait is not None and not app.running, timeout=30)
                    await pilot.pause(0.3)
                    return "\n".join(row.rstrip() for row in plain_screen(app).splitlines()) + "\n"
                screen = run(box, scenario, (146, 44))
                self.assertIn(line, screen, line)
                self.assertNotIn("check: ", screen, line)            # the line, not the card


class EndSaysWhereTheFilesAre(unittest.TestCase):
    def end_screen(self, script, plan=ONE):
        with team(plan, script) as box:
            async def scenario(pilot, app):
                await started(pilot, app)
                await ends(pilot, app)
                return plain_screen(app)
            return flat(run(box, scenario, size=(146, 50))), folder_of(box)

    def test_one_file(self):
        screen, folder = self.end_screen(WRITES)
        self.assertIn(f"1 file changed · ", screen)
        self.assertIn(f"▪ xframe files in {folder}: form.html Worker · Codex · gpt-6.2-sol "
                      "I did the task. Alt+T: accept or reject", screen)

    def test_more_than_four_files_are_sorted_and_counted_and_python_cache_is_left_out(self):
        script = {"build the login form": {"write": ["form.html", "site/index.html", "app.css", "b.js", "a.js",
                                                     "__pycache__/x.cpython-312.pyc"], "report": "yes,yes,yes"}}
        screen, folder = self.end_screen(script)
        self.assertIn(f"▪ xframe files in {folder}: a.js, app.css, b.js, form.html and 1 more ", screen)
        self.assertIn("I did the task. Alt+T: accept or reject", screen)
        self.assertNotIn(".pyc", screen)

    def test_no_file_no_line(self):
        screen, _ = self.end_screen({"build the login form": {"report": "yes,yes,yes"}}, [dict(ONE[0], check="true")])
        self.assertIn("0 files changed", screen)
        self.assertNotIn("files in", screen)

    def test_a_folder_in_the_record_is_shown_with_a_slash(self):
        with team() as box:
            async def scenario(pilot, app):
                await started(pilot, app)
                await ends(pilot, app)
                attempt = app.jobs.newest_attempt(1)["id"]          # as run.describe records an untracked folder
                app.jobs.add_evidence(attempt, "file", "xframe_saw", "folder: new or changed (git does not track it; "
                                      "its files are not listed)", location="about-codex-site")
                return app.end_facts(app.jobs.job(1))[2]
            line = run(box, scenario, size=(146, 50))
            self.assertEqual(line, f"files in {folder_of(box)}: about-codex-site/, form.html")

    def test_unknown_files_are_never_named(self):
        from ui.team import files_line
        self.assertEqual(files_line("/h", set(), True), "files in /h: unknown")
        self.assertEqual(files_line("/h", {"a.txt"}, True), "files in /h: a.txt (some files unknown)")
        self.assertIsNone(files_line("/h", {"__pycache__/a.pyc", "b.pyc"}, False))

    def test_the_line_is_said_again_on_alt_t_and_after_a_restart(self):
        with team(TWO) as box:
            async def scenario(pilot, app):
                await started(pilot, app)
                await ends(pilot, app)
                await to(pilot, app, "claude")
                finished = app.turns_finished
                await send(pilot, app, "hello")                       # the end message is no longer last
                await until(pilot, lambda: app.turns_finished > finished and not app.running, timeout=30)
                await to(pilot, app, "codex")
                await pilot.press("alt+t")
                await pilot.pause(0.5)
                return plain_screen(app), kind(app)
            screen, menu = run(box, scenario, size=(146, 80))
            folder = folder_of(box)
            line = f"▪ xframe files in {folder}: README.md, form.html"
            self.assertEqual(menu, "job-end")
            self.assertEqual(flat(screen).count(line), 2)                # said at the end, and again on alt+t

            async def again(pilot, app):
                await until(pilot, lambda: "Alt+T: accept or reject" in plain_screen(app), timeout=10)
                await pilot.pause(0.5)
                return plain_screen(app)
            self.assertIn(line, flat(run(box, again, size=(146, 50))))


LONG_STEP = "a/very/long/folder/name/that/goes/on/and/on/and/on/and/on/step{n}.txt"
CLAUDE_FIRST = [dict(TWO[0], agent="claude", model="sonnet"), TWO[1]]


def step_rows(app, width=146):
    """The panel's step rows (under a task row), as he sees them."""
    return [line.strip() for line in app.panel_with_steps(width).plain.split("\n") if line.startswith(" " * 10)]


async def watch_key(pilot, app):
    """alt+t, then w: returns the first row's words before w."""
    await pilot.press("alt+t")
    await pilot.pause(0.4)
    first = [cell[0] for cell in app.chooser.matches[0].cells] if app.chooser.is_open else None
    await pilot.press("w")
    await pilot.pause(0.4)
    return first


class WatchTheWorker(unittest.TestCase):
    def test_the_job_line_names_the_step_on_one_line_and_not_after_the_try(self):
        from textual.widgets import Static
        for width in (100, 146):
            with team(FAKE_WORK_STEPS="3", FAKE_STEP_GAP="0.8", FAKE_STEP_NAME=LONG_STEP) as box:
                async def scenario(pilot, app):
                    await started(pilot, app)
                    await until(pilot, lambda: app.try_steps, timeout=30)
                    await pilot.pause(0.4)
                    line = app.job_lines[1]
                    during = (line.text.plain, line.query_one(".main", Static).size.height, plain_screen(app))
                    await until(pilot, lambda: app.jobs.task(1)["state"] != "running", timeout=30)
                    await pilot.pause(0.3)
                    return during, line.text.plain
                (text, height, screen), after = run(box, scenario, size=(width, 40))
                self.assertRegex(text, r"working \dm \d\ds · Shell cat a/very/.*…$", width)
                self.assertEqual(height, 1, width)                         # one line, never wrapped
                self.assertIn(text, screen, width)
                self.assertNotIn("Shell", after, width)                    # gone when the try ends
        with team(FAKE_WORK_STEPS="0") as box:                             # no step yet: nothing added
            async def plain(pilot, app):
                await started(pilot, app)
                await until(pilot, lambda: app.jobs.task(1)["state"] == "running", timeout=30)
                return app.job_lines[1].text.plain
            self.assertRegex(run(box, plain, size=(146, 40)), r"working \dm \d\ds$")

    def test_off_by_default_w_turns_it_on_and_off_and_it_stays_on_for_the_next_task(self):
        with team(CLAUDE_FIRST, WRITES, FAKE_WORK_STEPS="4", FAKE_STEP_GAP="0.7") as box:
            async def scenario(pilot, app):
                seen = {}
                await started(pilot, app)
                await until(pilot, lambda: app.try_steps, timeout=30)
                seen["off"] = step_rows(app)
                chat = len(app.transcript.children)
                seen["row"] = await watch_key(pilot, app)
                seen["menu"] = kind(app)
                seen["on"] = step_rows(app)
                await until(pilot, lambda: len(app.try_steps) >= 3, timeout=30)
                await pilot.pause(0.2)
                seen["later"] = step_rows(app)
                seen["screen"] = plain_screen(app)
                seen["chat"] = len(app.transcript.children) - chat
                seen["stop row"] = await watch_key(pilot, app)
                seen["stopped"] = step_rows(app)
                await watch_key(pilot, app)                            # on again, for the next task
                await until(pilot, lambda: app.jobs.task(2)["state"] == "running" and app.try_steps, timeout=60)
                await pilot.pause(0.3)
                seen["next"] = app.panel_with_steps(146).plain
                return seen
            seen = run(box, scenario, size=(146, 50))
        self.assertEqual(seen["off"], [])                                  # off by default
        self.assertEqual(seen["row"], ["watch the worker", "w", "its steps, live, in the panel", ""])
        self.assertIsNone(seen["menu"])                                    # w closed the menu
        self.assertTrue(seen["on"])                                        # the steps so far, at once
        self.assertEqual(seen["later"][:2], ["✓ Read  step0.txt", "✓ Read  step1.txt"])   # live
        later = " ".join(seen["later"])
        for n in range(len(seen["later"])):                                # Claude's doubled starts: one row each
            self.assertEqual(later.count(f"step{n}.txt"), 1, seen["later"])
        self.assertIn("          ✓ Read  step0.txt", seen["screen"])     # in the panel, on the screen
        self.assertEqual(seen["chat"], 0)                                  # nothing new in the chat
        self.assertEqual(seen["stop row"][:2], ["stop watching", "w"])
        self.assertEqual(seen["stopped"], [])
        rows = seen["next"].split("\n")
        at = next(i for i, line in enumerate(rows) if line.startswith("   ◐ 2  "))
        self.assertRegex(rows[at + 1], r"^ {10}[✓◐] Shell  cat step0\.txt")     # task 2's own steps

    def test_the_panel_never_pushes_the_input_off(self):
        many = [dict(ONE[0], task=f"task number {n}", check="true") for n in range(1, 8)]
        reports = dict(WRITES3, **{f"task number {n}": {"report": "yes,yes,yes"} for n in range(1, 8)})
        for plan, shown in ((THREE, 5), (many, 3)):
            with team(plan, reports, FAKE_WORK_STEPS="7", FAKE_STEP_GAP="0.3") as box:
                async def scenario(pilot, app):
                    await started(pilot, app)
                    await until(pilot, lambda: app.try_steps, timeout=30)
                    await watch_key(pilot, app)
                    await until(pilot, lambda: len(app.try_steps) >= 6, timeout=30)
                    await pilot.pause(0.3)
                    return step_rows(app), plain_screen(app)
                rows, screen = run(box, scenario, size=(146, 32))
                self.assertEqual(len(rows), shown, rows)                   # fewer on a tall panel, never under 2
                self.assertIn("❯ Message Codex", screen)                   # the input is still there
                self.assertIn("◐ team job · task 1 of", screen)           # and the chat's job line


STOPPED_MENU = [["start it again", "s", "try 2 of 3"], ["details", "v", ""], ["leave the card", "l"],
                ["close this job: it will not ask again", "c", "nothing is deleted"]]


def long_try(**env):
    return team(TWO, WRITES, FAKE_WORK_STEPS="40", FAKE_STEP_GAP="0.5", **env)


async def cut_off(pilot, app):
    """Until the try is cut off and its message is in; then alt+t: (the menu, its rows)."""
    await until(pilot, lambda: app.job_run is None and app.jobs.task(1)["state"] == "interrupted", timeout=20)
    await until(pilot, lambda: "Alt+T: start it again or close this job" in plain_screen(app), timeout=10)
    await pilot.pause(1.2)                                       # the clock would have ticked by now
    await pilot.press("alt+t")
    await pilot.pause(0.4)
    return kind(app), [[c[0] for c in ch.cells] for ch in app.chooser.matches]


class StopTheTask(unittest.TestCase):
    def test_after_esc_the_job_line_says_stopped_and_try_2_runs_again(self):
        with long_try() as box:
            async def scenario(pilot, app):
                await started(pilot, app)
                await until(pilot, lambda: app.try_steps, timeout=30)
                await pilot.pause(0.6)
                before = app.job_lines[1].text.plain
                await pilot.press("escape")
                menu, rows = await cut_off(pilot, app)
                stopped = app.job_lines[1].text.plain
                await pilot.press("s")                               # start it again
                await until(pilot, lambda: app.job_run is not None and app.try_steps, timeout=30)
                await pilot.pause(0.6)
                return before, stopped, menu, rows, app.job_lines[1].text.plain
            before, stopped, menu, rows, again = run(box, scenario, size=(146, 40))
        self.assertIn("· Shell cat step", before)
        self.assertEqual(stopped, "◐ team job · task 1 of 2 · try 1 · stopped")      # no step, no clock
        self.assertEqual((menu, rows), ("job-stopped", STOPPED_MENU))
        self.assertRegex(again, r"^◐ team job · task 1 of 2 · try 2 · Codex · gpt-6.2-sol working \dm \d\ds · Shell")

    def test_the_stop_row_cuts_the_try_off_as_esc_does(self):
        with long_try() as box:
            async def scenario(pilot, app):
                await started(pilot, app)
                await until(pilot, lambda: app.try_steps, timeout=30)
                await pilot.press("alt+t")
                await pilot.pause(0.4)
                listed = [[c[0] for c in ch.cells] for ch in app.chooser.matches]
                job_row = next(i for i, ch in enumerate(app.chooser.matches) if ch.value == ("job", 1))
                for _ in range(job_row):
                    await pilot.press("down")
                await pilot.press("enter")                           # the job's own menu
                await pilot.pause(0.4)
                own = (kind(app), [[c[0] for c in ch.cells] for ch in app.chooser.matches][:2])
                await pilot.press("s")
                menu, rows = await cut_off(pilot, app)
                return listed, own, menu, rows, plain_screen(app), app.jobs.newest_attempt(1)["outcome"]
            listed, own, menu, rows, screen, outcome = run(box, scenario, size=(146, 40))
        stop = ["stop the task", "s", "the worker is cut off; you can start it again or close the job"]
        self.assertEqual(listed[1], stop + [""])                     # the jobs list: under "watch the worker"
        self.assertEqual(own, ("job-actions", [listed[0][:3], stop]))
        self.assertEqual(outcome, "interrupted")
        self.assertIn("! task 1 was cut off · build the login form", screen)
        self.assertEqual((menu, rows), ("job-stopped", STOPPED_MENU))

    def test_the_hint_says_esc_stops_the_task_only_when_it_does(self):
        with long_try() as box:
            async def scenario(pilot, app):
                seen = {}
                await started(pilot, app)
                await until(pilot, lambda: app.try_steps, timeout=30)
                await pilot.pause(0.3)
                seen["try"] = plain_screen(app)
                app.composer.set_value("half a message")
                await pilot.pause(0.3)
                seen["typed"] = plain_screen(app)
                seen["esc typed"] = app.esc_stops_task()                # Esc would not stop it now
                app.composer.set_value("")
                await to(pilot, app, "claude")
                await send(pilot, app, "look [fake:working]")          # his chat reply runs (a tool that hangs)
                await until(pilot, lambda: app.running, timeout=20)
                await pilot.pause(0.3)
                seen["reply"] = plain_screen(app)
                seen["esc reply"] = app.esc_stops_task()                # Esc would stop his reply instead
                return seen
            seen = run(box, scenario, size=(146, 40))
        self.assertIn("esc stop the task", seen["try"].splitlines()[-2])
        self.assertNotIn("esc stop the task", seen["typed"])
        self.assertNotIn("esc stop the task", seen["reply"])
        self.assertIn("esc interrupt", seen["reply"])
        self.assertEqual((seen["esc typed"], seen["esc reply"]), (False, False))


CLOSED = "Job closed by you. Nothing was deleted. It will not ask again."


class StopTheWholeJob(unittest.TestCase):
    def closed_facts(self, box, app):
        store = store_of(box)
        return {"job": store.job(1)["state"], "tasks": [t["state"] for t in store.tasks(1)],
                "task 2 tries": len(store.attempts(2)), "accepted": store.accepted_by(1),
                "line": app.job_lines[1].text.plain, "screen": plain_screen(app), "menu": kind(app),
                "advice asked": len([c for c in box.turn_calls() if c["argv"][-1].startswith("Advise on this try.")])}

    def assert_closed(self, seen):
        self.assertEqual((seen["job"], seen["tasks"], seen["task 2 tries"], seen["accepted"]),
                         ("cancelled", ["cancelled", "cancelled"], 0, None))       # nothing else started
        self.assertEqual(seen["line"], "● team job · 2 tasks · closed by you")
        self.assertEqual(seen["screen"].count(CLOSED), 1)
        self.assertNotIn("Alt+T: start it again", seen["screen"])                  # no card left waiting
        self.assertNotIn("Alt+T: accept or reject", seen["screen"])               # no end message
        self.assertIsNone(seen["menu"])

    def test_the_row_stops_the_try_and_closes_the_job_in_one_step(self):
        with long_try() as box:
            async def scenario(pilot, app):
                await started(pilot, app)
                await until(pilot, lambda: app.try_steps, timeout=30)
                await pilot.press("alt+t")
                await pilot.pause(0.4)
                third = [c[0] for c in app.chooser.matches[2].cells]
                await pilot.press("x")
                await until(pilot, lambda: app.jobs.job(1)["state"] == "cancelled", timeout=20)
                await pilot.pause(2.0)                               # nothing comes after it
                return third, self.closed_facts(box, app)
            third, seen = run(box, scenario, size=(146, 40))
        self.assertEqual(third, ["stop the whole job", "x",
                                 "the worker is cut off and the job is closed; nothing is deleted", ""])
        self.assert_closed(seen)
        self.assertEqual(seen["advice asked"], 0)

    def test_while_the_advice_turn_runs_the_late_answer_is_not_used(self):
        with team(TWO, WRITES, FAKE_WORK_STEPS="3", FAKE_STEP_GAP="0.4", FAKE_ADVICE_DELAY="3") as box:
            async def scenario(pilot, app):
                await started(pilot, app)
                await until(pilot, lambda: app.try_steps, timeout=30)
                await pilot.press("alt+t")                           # the menu, opened while the worker ran
                await pilot.pause(0.3)
                await until(pilot, lambda: app.job_run is None and app.advice_waiting, timeout=30)
                running = (kind(app), bool(app.advice_waiting))
                await pilot.press("x")                               # the supervisor's advice turn runs now
                await until(pilot, lambda: app.jobs.job(1)["state"] == "cancelled", timeout=20)
                await pilot.pause(4.5)                               # past the moment its answer would come
                return running, self.closed_facts(box, app)
            running, seen = run(box, scenario, size=(146, 40))
        self.assertEqual(running, ("jobs", True))
        self.assert_closed(seen)                                     # its accept was not used: no task 2

    def test_a_plain_close_after_a_cut_off_updates_the_job_line(self):
        with long_try() as box:
            async def scenario(pilot, app):
                await started(pilot, app)
                await until(pilot, lambda: app.try_steps, timeout=30)
                await pilot.press("escape")
                await cut_off(pilot, app)
                await pilot.press("c")                               # close this job
                await until(pilot, lambda: app.jobs.job(1)["state"] == "cancelled", timeout=20)
                await pilot.pause(0.5)
                return app.job_lines[1].text.plain
            self.assertEqual(run(box, scenario, size=(146, 40)), "● team job · 2 tasks · closed by you")


if __name__ == "__main__":
    unittest.main()
