"""A task is done: the supervisor reports in plain words (team), or xframe says it in one line
(normal job); the menu opens only on his key; reject passes his words to the worker; details hold
every fact; "close this job" ends a job for good. Stand-in agents only."""

import json
import shlex
import sqlite3
import sys
import unittest
from unittest.mock import patch

from helpers import FAKES

from controller.store import Store
from test_app import plain_screen, until
from test_phase2_screen import box_for, card, plan
from test_step16 import run, send
from test_team import PLAN, advice_given, start_team, team_box, view_of

ACCEPT = "accept|Done boss ✅ The login form is ready. xframe's check passed. I say accept.|none"


def ended(app, task_id=1):
    return app.job_run is None and app.jobs.task(task_id)["state"] == "awaiting_review"


async def team_try(pilot, app, settle="Alt+T: accept or reject"):
    """/team, all workers, start: the first task's try runs; wait until its end is said."""
    await start_team(pilot, app)
    await pilot.press("enter")
    await until(pilot, lambda: ended(app), timeout=30)
    await until(pilot, lambda: settle in plain_screen(app), timeout=30)
    await pilot.pause(0.4)


class SupervisorReports(unittest.TestCase):
    def test_its_short_report_is_shown_and_the_strict_lines_are_hidden_and_stored(self):
        script = {"build the login form": {"write": "form.html", "report": "yes,yes,yes"}}
        with team_box(script, [PLAN[0]], FAKE_ADVICE=ACCEPT) as box:        # one task: its report ends the job
            async def scenario(pilot, app):
                await team_try(pilot, app)
                return plain_screen(app), app.chooser.is_open, app.advice_of(app.jobs.newest_attempt(1))
            screen, opened, advice = run(box, scenario, size=(146, 44))
            self.assertIn("● Supervisor   Done boss ✅ The login form is ready. xframe's check passed. I say accept.",
                          screen)
            self.assertIn("Alt+T: accept or reject", screen)
            for hidden in ("advice: accept", "note: none", "the supervisor is looking"):
                self.assertNotIn(hidden, screen)
            self.assertNotIn("xframe:", screen)                         # the facts agree: no xframe line
            self.assertFalse(opened)                                    # the menu waits for his key
            self.assertEqual((advice["verdict"], advice["note"]), ("accept", ""))
            self.assertIn("The login form is ready.", advice["reason"])  # the report is the stored reason

    def test_the_pending_line_is_replaced_when_the_reply_comes(self):
        script = {"build the login form": {"write": "form.html", "report": "yes,yes,yes"}}
        with team_box(script, [PLAN[0]], FAKE_ADVICE=ACCEPT, FAKE_ADVICE_DELAY="1.5") as box:
            async def scenario(pilot, app):
                await start_team(pilot, app)
                await pilot.press("enter")
                await until(pilot, lambda: ended(app), timeout=30)
                await pilot.pause(0.3)
                before = plain_screen(app)
                await until(pilot, lambda: advice_given(app), timeout=30)
                await pilot.pause(0.5)
                return before, plain_screen(app)
            before, after = run(box, scenario, size=(146, 44))
            self.assertIn("◐ team job · task 1 of 1 · try 1 · the supervisor is looking at it …", before)
            self.assertNotIn("● Supervisor   Done", before)
            self.assertNotIn("the supervisor is looking", after)
            self.assertIn("● Supervisor   Done boss", after)

    def test_xframe_requires_a_decision_when_its_facts_disagree_with_an_accept(self):
        cases = (
            ({"build the login form": {"write": "form.html", "report": "yes,no,yes"}},
             "Task 1 needs your review: the check passed but the worker reported incomplete or failing work."),
            ({"build the login form": {"report": "yes,yes,yes"}},                  # no form.html: the check fails
             "accepts: the check failed → back to the worker"),
        )
        for script, reason in cases:
            with self.subTest(reason=reason), team_box(script, [PLAN[0]], FAKE_ADVICE=ACCEPT) as box:
                async def scenario(pilot, app):
                    await start_team(pilot, app)
                    await pilot.press("enter")
                    await until(pilot, lambda: "Alt+T: accept or reject" in plain_screen(app)
                                or app.jobs.task(1)["state"] == "completed", timeout=30)
                    state = app.jobs.task(1)["state"]
                    self.assertEqual(state, "awaiting_review")
                    await pilot.press("alt+t")
                    await pilot.pause(0.4)
                    return plain_screen(app), [c.cells[0][0] for c in app.chooser.matches]
                screen, rows = run(box, scenario, size=(146, 44))
                self.assertIn(reason, screen)
                self.assertEqual(rows[0], "accept anyway")

    def test_no_usable_reply_gives_xframes_own_line_and_never_blocks(self):
        line = "one thing needs you: the supervisor's advice on task 1 could not be read"
        for asked, check_ok in (("bad", True), ("bad", False), ("wait", True)):
            script = {"build the login form": {**({"write": "form.html"} if check_ok else {}), "report": "yes,yes,yes"}}
            with team_box(script, FAKE_ADVICE=asked) as box:
                async def scenario(pilot, app):
                    app.advice_seconds = 1
                    await team_try(pilot, app)
                    await pilot.press("alt+t")
                    await pilot.pause(0.4)
                    return plain_screen(app), app.chooser.picker.kind if app.chooser.is_open else None
                screen, menu = run(box, scenario, size=(146, 44))
                self.assertIn(line, " ".join(screen.split()), asked)
                self.assertNotIn("the supervisor is looking", screen, asked)
                self.assertEqual(menu, "job-review", asked)              # his call works as always

    def test_the_simple_line_goes_with_the_advice_turn_not_with_the_plan(self):
        import workspace
        script = {"build the login form": {"write": "form.html", "report": "yes,yes,yes"}}
        with team_box(script, FAKE_ADVICE=ACCEPT, XFRAME_NO_SIMPLE="") as box:
            async def scenario(pilot, app):
                workspace.sessions.set_setting(app.ws.db, "simple", "on")
                await team_try(pilot, app)
                return workspace.simple_line(app.ws.db)
            style = run(box, scenario, size=(146, 44))
            turns = [c["argv"][-1] for c in box.turn_calls() if c["argv"][0] == "app-server:turn/start"]
            advice = next(t for t in turns if t.startswith("Advise on this try."))
            plan_prompt = next(t for t in turns if t.startswith("Plan this job"))
            self.assertTrue(style)
            self.assertIn(style, advice)                                 # it is talk to the owner
            self.assertNotIn(style, plan_prompt)                         # the plan asks for JSON only
            self.assertIn("Never say you checked something you did not check.", advice)


LONG = ("accept|Done boss ✅ The login form is ready and xframe's check passed; I did not open the file myself, "
        "I am going by xframe's check and the worker's own words, which say the form has a password field ⚠️ "
        "and a submit button.|none")


class ReportLook(unittest.TestCase):
    def test_a_long_report_wraps_under_its_own_column_at_146_and_80(self):
        script = {"build the login form": {"write": "form.html", "report": "yes,yes,yes"}}
        for width in (146, 80):
            with team_box(script, [PLAN[0]], FAKE_ADVICE=LONG) as box:          # one task: its report ends the job
                async def scenario(pilot, app):
                    await team_try(pilot, app)
                    return plain_screen(app)
                screen = run(box, scenario, size=(width, 50))
                lines = screen.splitlines()
                first = next(n for n, line in enumerate(lines) if "● Supervisor   Done boss" in line)
                column = lines[first].index("Done boss")
                rest = []
                for line in lines[first + 1:]:
                    if "Alt+T: accept or reject" in line or "▪ xframe" in line or not line.strip(" │▕"):
                        break
                    rest.append(line)
                self.assertTrue(rest, width)                                   # it did wrap
                for line in rest:
                    self.assertEqual(line[:column].strip(), "", (width, line))   # nothing left of the column
                    self.assertNotEqual(line[column], " ", (width, line))        # its words start on the column
                self.assertNotIn("\ufe0f", screen, width)                        # drawn one column wide everywhere
                self.assertIn("password field ⚠", " ".join(" ".join(lines).split()), width)


class TheMenu(unittest.TestCase):
    def test_reject_passes_his_words_to_the_worker_in_its_next_try(self):
        script = {"build the login form": {"write": "form.html", "report": "yes,yes,yes"}}
        # Try 1: its advice cannot be read, so he is asked; he rejects with his words. Try 2: accepted.
        with team_box(script, [PLAN[0]], FAKE_ADVICE="bad", FAKE_ADVICE_LATER=ACCEPT) as box:
            async def scenario(pilot, app):
                await team_try(pilot, app)
                await pilot.press("alt+t")
                await pilot.pause(0.3)
                rows = [c.cells[0][0] for c in app.chooser.matches]
                await pilot.press("r")
                await pilot.pause(0.2)
                app.composer.set_value("make the title blue")
                await pilot.press("enter")
                await until(pilot, lambda: "1 task accepted" in " ".join(plain_screen(app).split()), timeout=30)
                await pilot.pause(0.4)
                return rows, plain_screen(app)
            rows, screen = run(box, scenario, size=(146, 44))
            self.assertEqual(rows[:3], ["accept", "reject: tell the supervisor what to fix", "details (check it yourself)"])
            self.assertIn('sent to the worker: "make the title blue" · try 2 of 3', screen)
            advice = [c["argv"][-1] for c in box.turn_calls() if c["argv"][-1].startswith("Advise on this try.")]
            self.assertEqual(len(advice), 2)
            self.assertNotIn("What the owner asked for", advice[0])                # try 1: nothing asked yet
            self.assertIn("the owner asked for this; it is part of the task now", advice[1])   # try 2: his words
            self.assertIn('- sent with try 2: "make the title blue"', advice[1])
            self.assertIn("No exit codes, no try numbers, no file lists.", advice[1])   # short when all is fine
            prompts = [json.loads(p)["text"] for (p,) in sqlite3.connect(box.db_path).execute(
                "SELECT payload FROM turn_events WHERE kind='user'")]
            self.assertTrue(any("make the title blue" in p for p in prompts))   # it reached the worker

    def test_details_hold_every_fact(self):
        check = f"test -s form.html && {shlex.quote(sys.executable)} tests/test_form.py"
        plan_tasks = [dict(PLAN[0], check=check), PLAN[1]]
        for changed_test in (False, True):
            changed_files = ["form.html", "tests/test_form.py"] if changed_test else ["form.html"]
            script = {"build the login form": {"write": changed_files, "report": "yes,no,yes",
                                               "machine": ["docker", "c9", "web"]}}
            with self.subTest(changed_test=changed_test), team_box(script, plan_tasks, XFRAME_NO_MACHINES="") as box:
                import os
                for tool in ("docker", "podman", "virsh", "VBoxManage"):
                    (box.bin / tool).symlink_to(FAKES / tool)
                os.environ["FAKE_MACHINES"] = str(box.dir / "machines.json")
                (box.workspace / "tests").mkdir()
                (box.workspace / "tests" / "test_form.py").write_text("print('the old test')\n")

                async def scenario(pilot, app):
                    await team_try(pilot, app)
                    await card(pilot, app, "review", 1)
                    attempt = app.jobs.newest_attempt(1)
                    return plain_screen(app), await view_of(pilot, app), app.jobs.newest_check(attempt["id"])
                said, view, recorded = run(box, scenario, size=(146, 130))
                self.assertIn("stop the docker container web", said)
                _, heading, details = view.partition("task 1 · try 1 · build the login form")
                self.assertTrue(heading, view)
                for words in ("I did the task.", "files changed", "form.html",
                              "tests run: yes · all passed: no · done: yes",
                              "the supervisor's reply", "no advice", "its answer was not in the asked form",
                              "supervisor: 41k tokens", "Codex · gpt-6.2-sol: ",
                              "disk (free space", "biggest new files in the job folder",
                              "container web (docker): still running"):
                    self.assertIn(words, details)
                if changed_test:
                    self.assertIsNone(recorded)
                    self.assertIn("check command, run by xframe   not run: a locked check file changed", details)
                    self.assertIn("! changed a test: tests/test_form.py (its own check uses it)", details)
                else:
                    self.assertIsNotNone(recorded)
                    self.assertIn(f"check command, run by xframe   {check}", details)
                    self.assertIn("exit 0", details)
                    self.assertIn("the old test", details)
                    self.assertIn("does not match: Codex says not all passed; xframe saw exit 0", details)

    def test_with_no_tries_left_reject_says_so(self):
        plan_json = json.dumps([{"task": "build the login form", "agent": "codex", "after": [], "check": "true"}])
        with box_for(FAKE_PLAN=plan_json) as box:
            async def scenario(pilot, app):
                await plan(pilot, app)
                await pilot.press("enter")
                for _ in range(2):                                       # two rejects: try 3 is the last
                    await card(pilot, app, "review", 1)
                    await pilot.press("r")
                    await pilot.pause(0.2)
                    await pilot.press("enter")
                    await until(pilot, lambda: ended(app), timeout=30)
                await card(pilot, app, "review", 1)
                rows = [c.cells[0][0] for c in app.chooser.matches]
                await pilot.press("r")
                await pilot.pause(0.2)
                asked = app.ask.placeholder if app.ask else ""
                await pilot.press("enter")
                await pilot.pause(0.5)
                return rows, asked, plain_screen(app), app.jobs.task(1)["state"]
            rows, asked, screen, state = run(box, scenario, size=(146, 44))
            self.assertEqual(rows[1], "reject: no tries left, it is marked failed")
            self.assertIn("No tries are left: it is marked failed.", asked)
            self.assertIn("✗ task 1 rejected. No tries left: it is marked failed", screen)
            self.assertEqual(state, "failed")


class NormalJobLine(unittest.TestCase):
    def test_the_three_lines(self):
        cases = (({"build the login form": {"write": "form.html"}}, "test -f form.html",
                  "✅ task 1 ended · xframe's check passed · Alt+T: accept or reject"),
                 ({"build the login form": {}}, "test -f form.html",
                  "⚠ task 1 ended · xframe's check FAILED · Alt+T: accept or reject"),
                 ({"build the login form": {"write": "form.html"}}, "",
                  "◆ task 1 ended · not checked (no check command) · Alt+T: accept or reject"))
        for script, check, line in cases:
            plan_json = json.dumps([{"task": "build the login form", "agent": "codex", "after": [], "check": check}])
            with box_for(script=script, FAKE_PLAN=plan_json) as box:
                async def scenario(pilot, app):
                    await plan(pilot, app)
                    await pilot.press("enter")
                    await until(pilot, lambda: ended(app), timeout=30)
                    await pilot.pause(0.4)
                    shown = plain_screen(app)
                    await pilot.press("alt+t")
                    await pilot.pause(0.4)
                    return shown, [c.cells[0][0] for c in app.chooser.matches]
                shown, rows = run(box, scenario, size=(146, 44))
                self.assertIn(line, shown, check)
                self.assertNotIn("a claim, not checked", shown, check)       # no rows: they are in details
                self.assertEqual(rows[1], "reject: tell it what to fix", check)


class CloseTheJob(unittest.TestCase):
    def closed(self, box):
        store = Store(sqlite3.connect(box.db_path))
        return store.job(1)["state"], [t["state"] for t in store.tasks(1)]

    def test_close_from_a_cut_off_task_closes_the_later_ones_and_nothing_asks_again(self):
        with box_for(script={"build the login form": {"mode": "hang"}}) as box:
            async def scenario(pilot, app):
                await plan(pilot, app)
                await pilot.press("enter")
                await until(pilot, lambda: [c for c in box.calls() if c["agent"] == "grandchild"], timeout=20)
                await pilot.press("escape")                              # cut off
                await card(pilot, app, "stopped", 1)
                rows = [c.cells[0][0] for c in app.chooser.matches]
                await pilot.press("c")
                await pilot.pause(0.5)
                return rows, plain_screen(app), app.panel_job
            rows, screen, panel = run(box, scenario, size=(146, 44))
            self.assertNotIn("leave it for now", rows)
            self.assertIn("close this job: it will not ask again", rows)
            self.assertIn("Job closed by you. Nothing was deleted. It will not ask again.", screen)
            self.assertIsNone(panel)
            self.assertEqual(self.closed(box), ("cancelled", ["cancelled", "cancelled", "cancelled"]))
            store = Store(sqlite3.connect(box.db_path))
            self.assertEqual(len(store.attempts(1)), 1)                  # nothing deleted

            async def again(pilot, app):                                 # a new start on the same data
                await pilot.pause(1.0)
                return plain_screen(app), app.chooser.is_open, app.panel_job
            tip = "/tasks <what to do>: an agent makes a task list, you approve it, each task waits for your yes"
            with patch("ui.banners.tip", return_value=tip):
                screen, opened, panel = run(box, again, size=(146, 44))
            self.assertIn(tip, screen)
            screen = screen.replace(tip, "", 1)
            for words in ("cut off", "Alt+T", "waits for you", "task 1"):
                self.assertNotIn(words, screen)
            self.assertFalse(opened)
            self.assertIsNone(panel)

    def test_close_from_review_and_from_failed_and_the_list_says_closed_and_details_still_work(self):
        for script, kind in (({"build the login form": {"write": "form.html"}}, "review"),
                             ({"build the login form": {"mode": "crash"}}, "stopped")):
            with box_for(script=script) as box:
                async def scenario(pilot, app):
                    await plan(pilot, app)
                    await pilot.press("enter")
                    await card(pilot, app, kind, 1)
                    await pilot.press("escape")
                    await pilot.pause(0.2)
                    await send(pilot, app, "/tasks")                     # the job's own list
                    await pilot.pause(0.3)
                    await pilot.press("escape")
                    app.open_chooser(app.jobs_picker())
                    await pilot.pause(0.2)
                    await app.job_picked("jobs", ("job", 1))
                    await pilot.pause(0.3)
                    actions = [c.cells[0][0] for c in app.chooser.matches]
                    await app.job_action(("close", 1))
                    await pilot.pause(0.4)
                    listed = [[cell[0] for cell in c.cells] for c in app.jobs_picker().choices]
                    await app.job_action(("view", 1))
                    await pilot.pause(0.5)
                    return actions, listed, plain_screen(app)
                actions, listed, view = run(box, scenario, size=(146, 60))
                self.assertIn("close this job: it will not ask again", actions, kind)
                self.assertEqual(self.closed(box)[0], "cancelled", kind)
                self.assertTrue(all(s == "cancelled" for s in self.closed(box)[1]), kind)
                self.assertTrue(any(row[0] == "closed by you" for row in listed), kind)
                self.assertIn("task 1 · try 1 · build the login form", view, kind)   # its work can still be seen

    def test_esc_on_the_menu_changes_nothing(self):
        with box_for(script={"build the login form": {"mode": "crash"}}) as box:
            async def scenario(pilot, app):
                await plan(pilot, app)
                await pilot.press("enter")
                await card(pilot, app, "stopped", 1)
                before = plain_screen(app)
                await pilot.press("escape")
                await pilot.pause(0.3)
                return before, plain_screen(app), app.chooser.is_open
            before, after, opened = run(box, scenario, size=(146, 44))
            self.assertFalse(opened)
            self.assertEqual(self.closed(box)[0], "active")
            self.assertNotIn("Left as it is", after)
            self.assertNotIn("Job closed", after)

    def test_closing_a_team_job_keeps_his_own_supervisor_entry(self):
        script = {"build the login form": {"write": "form.html", "report": "yes,yes,yes"}}
        with team_box(script, FAKE_ADVICE=ACCEPT) as box:
            async def scenario(pilot, app):
                await team_try(pilot, app)
                open_before = "codex" in app.panes
                await app.job_action(("close", 1))
                await pilot.pause(0.5)
                return open_before, "codex" in app.panes, plain_screen(app)
            before, after, screen = run(box, scenario, size=(146, 44))
            self.assertTrue(before)
            self.assertTrue(after)                    # his Codex entry was there before the job: it stays
            self.assertIn("Job closed by you. Nothing was deleted. It will not ask again.", screen)
            self.assertEqual(self.closed(box), ("cancelled", ["completed", "completed"]))   # accepted ones stay


if __name__ == "__main__":
    unittest.main()
