"""Phase 2 part 2: jobs on the screen, driven like the owner does (keys), with the stand-in agents."""

import asyncio
import json
import sqlite3
import time
import unittest

from helpers import Sandbox, alive

import sessions
from controller.store import Store
from test_app import plain_screen, until
from test_step16 import run, to

# The stand-ins' work for the default plan (tests/fakes/fakeagent.py DEFAULT_PLAN): task 1 writes
# form.html (its check passes), task 2 writes password.txt only from its second try.
SCRIPT = {"build the login form": {"write": "form.html"},
          "check the password": {"write": "password.txt", "on_try": 2}}


def box_for(**env):
    env.setdefault("FAKE_DELAY", "0.005")
    return Sandbox(FAKE_JOB_SCRIPT=json.dumps(env.pop("script", SCRIPT)), **env)


async def plan(pilot, app, text="add a login page"):
    await to(pilot, app, "codex")
    app.composer.set_value(f"/tasks {text}")
    await pilot.press("enter")
    await until(pilot, lambda: app.plan_wait is not None or app.turns_finished, timeout=30)
    await until(pilot, lambda: not app.running, timeout=30)
    await pilot.pause(0.3)


async def card(pilot, app, kind, task_id, timeout=40):
    """A task's card with its choices open. A card that arrives by itself never opens them (he may
    be chatting): once its try has ended, he opens them himself with alt+t, as here."""
    states = ("awaiting_review",) if kind == "review" else ("interrupted", "failed")
    await until(pilot, lambda: app.job_run is None and app.jobs.task(task_id)["state"] in states
                and not app.advice_waiting and not app.advice_pending, timeout=timeout)   # (a team's advice is in)
    await pilot.pause(0.2)
    if not (app.chooser.is_open and app.job_card == (kind, task_id)):
        await pilot.press("alt+t")
    await until(pilot, lambda: app.chooser.is_open and app.job_card == (kind, task_id), timeout=10)
    await pilot.pause(0.4)


class PlanCard(unittest.TestCase):
    def test_the_plan_is_a_card_and_enter_starts_it(self):
        with box_for() as box:
            async def scenario(pilot, app):
                await plan(pilot, app)
                shown = plain_screen(app)
                created_before = Store(box.db).jobs()
                await pilot.press("enter")
                await card(pilot, app, "review", 1)
                return shown, created_before, plain_screen(app), app.conversation_title()
            shown, before, after, title = run(box, scenario, size=(146, 40))
            self.assertIn("/tasks add a login page", shown)                  # the band: what was typed
            self.assertNotIn("Plan this job", shown)                          # never the prompt
            self.assertNotIn('"agent"', shown)                                # nor the raw answer
            self.assertIn('plan for "add a login page"', shown)
            self.assertRegex(shown, r"3  write the tests\s+\(after 1, 2\)\s+Claude Code\s+check: true")
            self.assertIn("Starting it also allows the 3 check commands.", shown)
            self.assertIn("the plan is thrown away; nothing is created", shown)    # its menu's "drop" row
            self.assertEqual(before, [])                                      # nothing until Enter
            self.assertIn("You approved the list and its 3 check commands.", after)
            self.assertIn("● Codex · task 1 · try 1", after)
            self.assertIn("✅ task 1 ended · xframe's check passed · Alt+T: accept or reject", after)   # one line
            self.assertRegex(after, r"─ job · add a login page ─+ 0 of 3 accepted ─")
            self.assertRegex(after, r"· 2  check the password\s+Codex\s+waits its turn")
            self.assertRegex(after, r"· 3  write the tests\s+Claude Code\s+locked until 1, 2 are accepted")
            self.assertEqual(title, "/tasks add a login page")
            store = Store(sqlite3.connect(box.db_path))
            self.assertEqual([t["state"] for t in store.tasks(1)], ["awaiting_review", "ready", "pending"])

    def test_esc_keeps_it_d_drops_it_and_a_bad_answer_creates_nothing(self):
        with box_for() as box:
            async def scenario(pilot, app):
                await plan(pilot, app)
                await pilot.press("escape")                       # Esc only closes the menu
                await pilot.pause(0.3)
                self.assertIsNotNone(app.plan_wait)
                self.assertNotIn("List dropped", plain_screen(app))
                await pilot.press("alt+t")
                await pilot.pause(0.3)
                await pilot.press("d")                            # only "drop" throws it away
                await pilot.pause(0.3)
                dropped = plain_screen(app)
                await plan(pilot, app, "do it [fake:badplan]")
                return dropped, plain_screen(app)
            dropped, bad = run(box, scenario, size=(146, 40))
            self.assertIn("List dropped. Nothing ran.", dropped)
            self.assertIn("That is not a task list I can use", bad)
            self.assertIn("I would start by reading app/routes.py", bad)       # the answer as it came
            self.assertEqual(Store(sqlite3.connect(box.db_path)).jobs(), [])

    def test_e_asks_one_line_and_the_same_agent_answers_with_a_new_list(self):
        with box_for() as box:
            async def scenario(pilot, app):
                await plan(pilot, app)
                await pilot.press("e")
                await pilot.pause(0.2)
                asked = app.ask.kind if app.ask else None
                finished = app.turns_finished
                app.composer.set_value("make the tests cover the whole page")
                await pilot.press("enter")
                await until(pilot, lambda: app.turns_finished > finished and app.plan_wait is not None, timeout=30)
                await pilot.pause(0.3)
                return asked, plain_screen(app)
            asked, screen = run(box, scenario, size=(146, 40))
            self.assertEqual(asked, "job-edit")
            self.assertIn("make the tests cover the whole page", screen)       # its band
            self.assertIn("write the tests for the whole login page", screen)  # the new card
            calls = [c for c in box.turn_calls() if c["agent"] == "codex"]
            self.assertEqual(len(calls), 2)                                     # the same agent, again


class TheWalk(unittest.TestCase):
    def test_accept_reject_with_a_note_try_two_and_done(self):
        with box_for() as box:
            async def scenario(pilot, app):
                await plan(pilot, app)
                await pilot.press("enter")
                await card(pilot, app, "review", 1)
                await pilot.press("a")                                     # task 2 starts by itself
                await card(pilot, app, "review", 2)
                failed = plain_screen(app)
                await pilot.press("v")
                await pilot.pause(0.6)
                viewed = plain_screen(app)
                await pilot.press("r")
                await pilot.pause(0.2)
                app.composer.set_value("the empty password crashes")
                await pilot.press("enter")
                await until(pilot, lambda: app.jobs.tries_used(2) == 2, timeout=20)
                await card(pilot, app, "review", 2)
                second = plain_screen(app)
                await pilot.press("a")
                await card(pilot, app, "review", 3)
                await pilot.press("a")
                await pilot.pause(0.8)
                return failed, viewed, second, plain_screen(app)
            failed, viewed, second, done = run(box, scenario, size=(146, 44))
            self.assertIn("⚠ task 2 ended · xframe's check FAILED · Alt+T: accept or reject", failed)
            self.assertRegex(failed, r"reject: tell it what to fix\s+r\s+try 2 of 3")
            self.assertIn("files changed (xframe saw them change while it ran", viewed)
            self.assertIn("what Codex did", viewed)
            self.assertIn("Shell cat note.txt (ok)", viewed)
            self.assertIn("what Codex said (a claim, not checked)", viewed)
            self.assertIn('task 2 rejected by you · sent to the worker: "the empty password crashes" · try 2 of 3',
                          second)
            self.assertIn("● Codex · task 2 · try 2", second)
            self.assertIn("✅ task 2 ended · xframe's check passed", second)
            self.assertRegex(second, r"waits for you   try 2 of 3")
            self.assertIn("details of try 1", second)
            self.assertIn("✓ job done · 3 of 3 accepted by you.", done)
            prompts = [json.loads(p)["text"] for (p,) in sqlite3.connect(box.db_path).execute(
                "SELECT payload FROM turn_events WHERE kind='user'")]
            self.assertTrue(any("the empty password crashes" in p for p in prompts))  # the note reached it


class CutOff(unittest.TestCase):
    def test_esc_on_a_running_try_cuts_it_off_and_s_starts_it_again(self):
        script = {"build the login form": {"mode": "hang"}}
        with box_for(script=script) as box:
            async def scenario(pilot, app):
                await plan(pilot, app)
                await pilot.press("enter")
                await until(pilot, lambda: [c for c in box.calls() if c["agent"] == "grandchild"], timeout=20)
                await pilot.press("escape")
                await card(pilot, app, "stopped", 1)
                cut = plain_screen(app)
                pids = [c["pid"] for c in box.calls() if c["agent"] == "grandchild"]
                box_script = {"build the login form": {"write": "form.html"}}
                import os
                os.environ["FAKE_JOB_SCRIPT"] = json.dumps(box_script)
                await pilot.press("s")
                await card(pilot, app, "review", 1)
                return cut, pids, plain_screen(app)
            cut, pids, again = run(box, scenario, size=(146, 40))
            self.assertIn("! task 1 was cut off · build the login form", cut)
            self.assertIn("xframe does not start it again by itself", cut)
            self.assertIn("start it again", cut)
            self.assertRegex(cut, r"! 1  build the login form\s+Codex\s+cut off, not restarted")
            time.sleep(0.3)
            self.assertFalse(any(alive(pid) for pid in pids))                   # nothing left running
            self.assertIn("Started again by you (try 2 of 3", again)
            self.assertIn("● Codex · task 1 · try 2", again)

    def test_leaving_mid_try_and_coming_back_shows_the_cut_off_card(self):
        script = {"build the login form": {"mode": "hang"}}
        with box_for(script=script) as box:
            async def first(pilot, app):
                await plan(pilot, app)
                await pilot.press("enter")
                await until(pilot, lambda: [c for c in box.calls() if c["agent"] == "grandchild"], timeout=20)
                app.composer.set_value("/exit")
                await pilot.press("enter")
                await pilot.pause(0.3)
                asked = plain_screen(app)
                app.composer.set_value("/exit")
                await pilot.press("enter")
                await pilot.pause(2.5)
                return asked
            asked = run(box, first, size=(146, 40))
            self.assertIn("ask 1 (Codex) is replying", asked)
            store = Store(sqlite3.connect(box.db_path))
            attempt = store.newest_attempt(1)
            self.assertEqual((attempt["outcome"], store.task(1)["state"]), ("interrupted", "interrupted"))
            self.assertIsNotNone(attempt["turn_id"])
            pids = [c["pid"] for c in box.calls() if c["agent"] in ("codex", "grandchild") and "pid" in c]
            time.sleep(0.3)
            self.assertFalse(any(alive(pid) for pid in pids))

            async def again(pilot, app):
                await card(pilot, app, "stopped", 1, timeout=10)
                await pilot.pause(0.4)
                return plain_screen(app)
            back = run(box, again, size=(146, 40))
            self.assertIn("! xframe was closed while task 1 was running (Codex). Nothing was restarted.", back)
            self.assertIn("! task 1 was cut off · build the login form", back)
            self.assertIn("close this job: it will not ask again", back)
            self.assertNotIn("leave it for now", back)


class ChatAndSmallScreens(unittest.TestCase):
    def test_the_chat_works_while_a_task_runs(self):
        script = {"build the login form": {"mode": "slow"}}
        with box_for(script=script, FAKE_DELAY="0.02") as box:
            async def scenario(pilot, app):
                await plan(pilot, app)
                await pilot.press("enter")
                await until(pilot, lambda: app.job_run is not None, timeout=10)
                await to(pilot, app, "claude")
                finished = app.turns_finished
                app.composer.set_value("hello while it works")
                await pilot.press("enter")
                await until(pilot, lambda: app.turns_finished > finished, timeout=30)
                during = app.job_run is not None
                await card(pilot, app, "review", 1)
                return during, plain_screen(app)
            during, screen = run(box, scenario, size=(146, 44))
            self.assertTrue(during)                                              # the try was still running
            self.assertIn("hello while it works", screen)
            self.assertIn("⚠ task 1 ended · xframe's check FAILED", screen)     # (slow: no form.html)

    def test_on_80x24_the_panel_folds_to_its_header_and_the_active_task(self):
        with box_for() as box:
            async def scenario(pilot, app):
                await plan(pilot, app)
                await pilot.press("enter")
                await card(pilot, app, "review", 1)
                await pilot.press("escape")
                await pilot.pause(0.4)
                return plain_screen(app)
            screen = run(box, scenario, size=(80, 24))
            lines = screen.splitlines()
            head = next(i for i, l in enumerate(lines) if "─ job · add a login page" in l)
            self.assertIn("◆ 1  build the login form", lines[head + 1])
            self.assertNotIn("check the password", lines[head + 2])           # folded
            self.assertTrue(any("task 1 ended · xframe's check passed" in l for l in lines[:head]))   # room kept
            self.assertIn("It keeps waiting for you", screen)


class TheDoor(unittest.TestCase):
    def test_tasks_alone_lists_jobs_then_old_cards_and_brings_a_waiting_card_back(self):
        with box_for() as box:
            import tasks as cards
            cards.initialize(box.db)
            cards.create(box.db, "an old job card", str(box.workspace), "claude")

            async def scenario(pilot, app):
                await plan(pilot, app)
                await pilot.press("enter")
                await card(pilot, app, "review", 1)
                await pilot.press("escape")
                await pilot.pause(0.3)
                app.composer.set_value("/tasks")
                await pilot.press("enter")
                await pilot.pause(0.5)
                back = (app.chooser.picker.kind if app.chooser.is_open else None, plain_screen(app))
                app.composer.set_value("x")                # something typed: letters filter the card's list
                await pilot.press("a")
                await pilot.pause(0.2)
                typed = (app.composer.text, app.jobs.task(1)["state"])
                await pilot.press("escape")
                app.composer.set_value("/tasks")
                await pilot.press("enter")
                await pilot.pause(0.4)
                await pilot.press("down", "down", "down")
                await pilot.press("enter")                 # "all jobs" on the card
                await pilot.pause(0.4)
                return back, typed, plain_screen(app)
            (kind, back), typed, door = run(box, scenario, size=(146, 44))
            self.assertEqual(kind, "job-review")                                # the card came back
            self.assertEqual(typed, ("xa", "awaiting_review"))                 # not accepted by a typed letter
            self.assertIn("+ new job", door)
            self.assertRegex(door, r"waits for you\s+add a login page\s+0 of 3 accepted")
            self.assertIn("job cards (from before jobs)", door)
            self.assertIn("an old job card", door)
            lines = door.splitlines()
            order = [next(i for i, l in enumerate(lines) if w in l) for w in
                     ("+ new job", "add a login page  ", "job cards (from before", "an old job card")]
            self.assertEqual(order, sorted(order))


class Help(unittest.TestCase):
    def test_help_has_a_jobs_part_with_the_honest_lines(self):
        with box_for() as box:
            async def scenario(pilot, app):
                return app.help_text()[0]
            text = run(box, scenario, size=(146, 40))
            for words in ("jobs", "a  r  v", "xframe adds none and removes none",
                          "not what happens inside commands or in an agent's own window",
                          "A passed check is a hint, not a verdict: you decide."):
                self.assertIn(words, text)


class Hidden(unittest.TestCase):
    def test_a_tasks_own_session_is_not_a_chat(self):
        with box_for() as box:
            async def scenario(pilot, app):
                await plan(pilot, app)
                await pilot.press("enter")
                await card(pilot, app, "review", 1)
                return [c["id"] for c in sessions.list_conversations(app.ws.db)], \
                    [r["native_id"] for r in sessions.list_sessions(app.ws.db)]
            conversations, listed = run(box, scenario, size=(146, 40))
            task_session = Store(sqlite3.connect(box.db_path)).task(1)["native_id"]
            self.assertTrue(task_session)
            self.assertNotIn(task_session, listed)
            self.assertEqual(len(conversations), 1)                     # the chat with the plan only
            self.assertFalse(any(c.startswith("job:") for c in conversations))


class StoreFixes(unittest.TestCase):
    def test_a_try_that_never_reached_the_agent_does_not_count(self):
        with Sandbox() as box:
            store = Store(box.db)
            job = store.create_job("j", box.workspace, [{"description": "a", "agent": "claude"}])
            store.approve_job(job, by="you")
            for _ in range(3):                                 # three errors before the start
                attempt = store.start_try(1)
                store.end_try(attempt, "failed", why="the folder is not trusted")
                store.again(1, by="you")
            self.assertEqual(store.tries_used(1), 0)
            attempt = store.start_try(1)                       # still allowed
            self.assertEqual(store.attempt(attempt)["number"], 4)

    def test_recovery_links_the_cut_off_try_to_its_turn(self):
        with Sandbox() as box:
            store = Store(box.db)
            job = store.create_job("j", box.workspace, [{"description": "a", "agent": "claude"}])
            store.approve_job(job, by="you")
            attempt = store.start_try(1)
            native = "11111111-2222-4333-8444-555555555555"
            store.session_started(attempt, native)
            with box.db:
                turn = box.db.execute("INSERT INTO turns(native_id, agent, started, outcome) VALUES (?, 'claude', ?, "
                                      "'running')", (native, time.time())).lastrowid
            from controller.store import recover
            recover(Store(sqlite3.connect(box.db_path)))
            self.assertEqual(Store(sqlite3.connect(box.db_path)).attempt(attempt)["turn_id"], turn)


if __name__ == "__main__":
    unittest.main()
