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
                return plain_screen(app), kind(app)
            screen, menu = run(box, scenario, size=(146, 50))
            store = store_of(box)
            self.assertEqual([store.accepted_by(t["id"]) for t in store.tasks(1)], ["supervisor", "supervisor"])
            self.assertEqual(store.job(1)["state"], "active")        # not closed: it waits for him
            self.assertIsNone(menu)                                    # nothing opened by itself
            self.assertRegex(screen, r"● team job · 2 tasks · worked for \d+ s")      # its one line
            self.assertEqual(screen.count("accepted by the supervisor"), 2)           # the panel
            self.assertNotIn("accepted task", screen)                                # nothing per task in the chat
            self.assertNotIn("I did the task.", screen)              # no worker stream in the chat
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
            self.assertIn("▪ xframe blocked 1 accept: a test file the check uses was changed → back to the worker",
                          screen)
            store = store_of(box)                      # try 2 left the test as try 1 had made it: accepted
            self.assertEqual((store.blocked_accepts(1), store.tries_used(1), store.accepted_by(1)), (1, 2, "supervisor"))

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

    def test_no_check_is_accepted_and_said_not_checked(self):
        with team([dict(ONE[0], check="")]) as box:
            async def scenario(pilot, app):
                await started(pilot, app)
                await ends(pilot, app)
                return plain_screen(app)
            screen = run(box, scenario, size=(146, 50))
            self.assertIn("0 checks passed, 1 not checked", screen)
            self.assertEqual(store_of(box).accepted_by(1), "supervisor")


class OneMessage(unittest.TestCase):
    def test_a_one_task_job_reuses_its_report_with_no_extra_turn(self):
        with team() as box:
            async def scenario(pilot, app):
                await started(pilot, app)
                await ends(pilot, app)
                return plain_screen(app)
            screen = run(box, scenario, size=(146, 50))
            self.assertIn("● Supervisor   Done boss ✅ It works. I say accept.", screen)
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
            self.assertEqual(store_of(box).job(1)["state"], "done")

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
                await until(pilot, lambda: len(app.jobs.tasks(1)) == 2, timeout=30)
                await until(pilot, lambda: app.jobs.task(2)["state"] == "completed" and app.job_run is None, timeout=60)
                await ends(pilot, app, "Sum up" if False else "2 tasks accepted")
                return plain_screen(app)
            screen = run(box, scenario, size=(146, 50))
            self.assertIn("added 1 task for your words", screen)
            self.assertIn("2  do what the owner asked: also a bye page · check: true", screen)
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
                return plain_screen(app), kind(app)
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
                his = {w for ex in app.exchanges if ex.agent == "claude" for w in (ex.band, ex.block, ex.fold)}
                bands = [ex.band for ex in app.exchanges if ex.agent == "claude"]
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
                self.assertNotIn("needs you", screen)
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
            self.assertIsNone(store_of(box).accepted_by(1))


if __name__ == "__main__":
    unittest.main()
