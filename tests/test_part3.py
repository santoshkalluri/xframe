"""Phase 2 part 3: double Esc, Alt+R auto passing, /shortcuts, /model in place, /simple, and the
job actions. Stand-in agents only."""

import json
import os
import re
import sqlite3
import time
import unittest

from helpers import Sandbox

import sessions
from controller.store import Store
from test_app import plain_screen, until
from test_step16 import run, settle, to
from workspace import SIMPLE_LINE


async def say(pilot, app, text):
    finished = app.turns_finished
    app.composer.set_value(text)
    await pilot.press("enter")
    await until(pilot, lambda: app.turns_finished > finished and not app.running, timeout=30)
    await pilot.pause(0.3)


def user_events(box):
    db = sqlite3.connect(box.db_path)
    return [json.loads(p) for (p,) in db.execute("SELECT payload FROM turn_events WHERE kind='user' ORDER BY turn_id")]


class DoubleEsc(unittest.TestCase):
    def test_two_quick_taps_clear_the_input_and_never_stop_the_reply(self):
        with Sandbox() as box:
            async def scenario(pilot, app):
                await to(pilot, app, "claude")
                app.composer.set_value("wait [fake:hang]")
                await pilot.press("enter")
                await until(pilot, lambda: app.pane.ws.turn is not None, timeout=15)
                app.composer.set_value("a draft I do not want")
                await pilot.press("escape", "escape")
                await pilot.pause(0.8)
                cleared = (app.composer.text, app.pane.ws.busy)
                await pilot.press("up")
                back = app.composer.text
                await pilot.press("escape")                       # one tap with text: today's meaning, later
                await pilot.pause(0.1)
                still = app.pane.ws.busy
                await until(pilot, lambda: not app.pane.ws.busy, timeout=10)
                return cleared, back, still
            (text, busy), back, still = run(box, scenario)
            self.assertEqual((text, busy), ("", True))           # cleared; the reply was not stopped
            self.assertEqual(back, "a draft I do not want")        # Up brings it back
            self.assertTrue(still)                                 # not at once: after the short window

    def test_empty_input_esc_acts_at_once(self):
        with Sandbox() as box:
            async def scenario(pilot, app):
                await to(pilot, app, "claude")
                app.composer.set_value("wait [fake:hang]")
                await pilot.press("enter")
                await until(pilot, lambda: app.pane.ws.turn is not None, timeout=15)
                await pilot.press("escape")
                await until(pilot, lambda: not app.pane.ws.busy, timeout=5)
                return True
            self.assertTrue(run(box, scenario))


class AutoPassing(unittest.TestCase):
    def test_nothing_to_pass_says_so_and_stays_off(self):
        with Sandbox() as box:
            async def scenario(pilot, app):
                await pilot.press("alt+r")
                await pilot.pause(0.4)
                return app.auto, plain_screen(app)
            auto, screen = run(box, scenario)
            self.assertIsNone(auto)
            self.assertIn("Nothing to pass yet", screen)

    def test_replies_go_back_and_forth_until_the_limit(self):
        with Sandbox(FAKE_DELAY="0.05") as box:             # slow enough to see it while it runs
            Store(box.db)
            sessions.set_setting(box.db, "auto.passes", "3")

            async def scenario(pilot, app):
                await to(pilot, app, "claude")
                await say(pilot, app, "hello")
                await to(pilot, app, "codex")
                calls = len(box.turn_calls())
                await pilot.press("alt+r")
                await until(pilot, lambda: app.auto is not None, timeout=5)
                await pilot.pause(0.2)
                during = plain_screen(app)
                await until(pilot, lambda: app.auto is None and not app.running, timeout=60)
                await pilot.pause(0.5)
                return during, len(box.turn_calls()) - calls, plain_screen(app)
            during, passes, after = run(box, scenario, size=(146, 44))
            self.assertRegex(during, r"auto: Claude Code ⇄ Codex · [01] of 3 · esc stops")
            self.assertEqual(passes, 3)
            self.assertIn("Auto stopped after 3 passes: the safety limit of 3 passes was hit (/auto changes it).", after)
            relays = [e for e in user_events(box) if e.get("relay")]
            self.assertEqual([e["relay"] for e in relays], ["Claude Code", "Codex", "Claude Code"])

    def test_esc_stops_it_and_a_failed_reply_stops_it(self):
        with Sandbox(FAKE_DELAY="0.05") as box:
            async def scenario(pilot, app):
                await to(pilot, app, "claude")
                await say(pilot, app, "hello")
                await to(pilot, app, "codex")
                await pilot.press("alt+r")
                await until(pilot, lambda: app.auto is not None, timeout=5)
                await pilot.press("escape")
                # (its note shows once the view has followed the reply that still runs)
                await until(pilot, lambda: app.auto is None and "Auto stopped" in plain_screen(app), timeout=5)
                stopped = (app.auto, plain_screen(app))
                await until(pilot, lambda: not app.running, timeout=30)
                os.environ["FAKE_MODE"] = "exit"                      # the next reply fails
                await pilot.press("alt+r")
                await until(pilot, lambda: app.auto is None and not app.running, timeout=30)
                await pilot.pause(0.5)
                return stopped, plain_screen(app)
            (auto, first), second = run(box, scenario, size=(146, 44))
            self.assertIsNone(auto)
            self.assertIn("Auto stopped after 1 pass: you pressed esc.", first)
            self.assertIn("reply failed or was stopped", second)


class Shortcuts(unittest.TestCase):
    def test_every_key_one_per_line(self):
        with Sandbox() as box:
            async def scenario(pilot, app):
                await say_command(pilot, app, "/keys")
                return plain_screen(app)
            screen = run(box, scenario, size=(146, 44))
            for key in ("esc esc", "alt+r", "ctrl+s", "ctrl+r", "ctrl+t", "tab", "a  r  v", "s  l"):
                self.assertRegex(screen, rf"(?m)^\s*{re.escape(key)}\s{{2,}}\S")
            self.assertNotIn("Claude Code    ready", screen)                 # keys only: no agents part


async def say_command(pilot, app, text):
    app.composer.set_value(text)
    await pilot.press("enter")
    await pilot.pause(0.5)


class ModelInPlace(unittest.TestCase):
    def test_model_changes_this_chat_keeping_its_session(self):
        with Sandbox() as box:
            async def scenario(pilot, app):
                await to(pilot, app, "claude")
                await say(pilot, app, "hello")
                session, keys = app.ws.session, list(app.panes)
                await say_command(pilot, app, "/model sonnet")
                after = (app.ws.session, list(app.panes), app.ws.entry_model)
                await say(pilot, app, "again")
                return session, keys, after, plain_screen(app)
            session, keys, (same, keys_after, model), screen = run(box, scenario, size=(146, 44))
            self.assertEqual((same, keys_after, model), (session, keys, "sonnet"))
            argv = box.turn_calls()[-1]["argv"]
            self.assertEqual(argv[argv.index("--model") + 1], "sonnet")
            self.assertIn("--resume", argv)                                   # its memory: the same session
            self.assertIn("haiku 5.5", screen)                                # the old reply keeps its model
            self.assertIn("same session", screen)


class Simple(unittest.TestCase):
    def test_the_line_is_added_but_never_shown_or_stored_as_yours(self):
        with Sandbox() as box:
            os.environ.pop("XFRAME_NO_SIMPLE")

            async def scenario(pilot, app):
                await to(pilot, app, "claude")
                self.assertRegex(plain_screen(app).splitlines()[-1], r"simple off\s*$")   # off until you ask for it
                await pilot.press("ctrl+s")
                await pilot.pause(0.5)
                await say(pilot, app, "how does the login work?")
                on = plain_screen(app)
                await pilot.press("ctrl+s")
                await pilot.pause(0.5)
                await say(pilot, app, "and now?")
                off = plain_screen(app)
                await say_command(pilot, app, "/simple be serious today, no jokes")
                await say(pilot, app, "third")
                await say_command(pilot, app, "/simple reset")
                await say_command(pilot, app, "/simple")                  # part 4: only /simple alone shows it
                return on, off, plain_screen(app)
            on, off, reset = run(box, scenario, size=(146, 40))
            prompts = [c["argv"][-1] for c in box.turn_calls()]
            self.assertEqual(prompts[0], f"how does the login work?\n\n{SIMPLE_LINE}")
            self.assertEqual(prompts[1], "and now?")                          # ctrl+s: off
            self.assertEqual(prompts[2], "third\n\nbe serious today, no jokes")
            stored = user_events(box)
            self.assertEqual(stored[0]["text"], "how does the login work?")   # his own words only
            self.assertEqual(stored[0]["style"], SIMPLE_LINE)                 # the line, kept apart
            self.assertNotIn("style", stored[1])
            self.assertNotIn("Talk like a normal person", on.split("simple on")[0])
            self.assertRegex(on.splitlines()[-1], r"simple on\s*$")
            self.assertRegex(off.splitlines()[-1], r"simple off\s*$")
            self.assertIn("simple on · xframe adds this line", reset)
            self.assertIn(SIMPLE_LINE[:60], reset)

    def test_the_line_asks_for_the_answer_first_and_a_bounded_length(self):
        """2026-12-09: the first line said "keep every detail" and "one idea per line"; on the owner's real
        chats half of the replies were longer than one window. These three asks are what cut it to a third."""
        self.assertNotIn("Keep every detail", SIMPLE_LINE)
        self.assertNotIn("one idea per line", SIMPLE_LINE)
        for ask in ("understand it the first time I read it", "Answer first", "about 8 short lines at most",
                    "Never leave out a failure"):
            self.assertIn(ask, SIMPLE_LINE)
        self.assertNotIn("\n", SIMPLE_LINE)
        self.assertLess(len(SIMPLE_LINE), 700)                # it goes under every message

    def test_a_task_gets_it_and_the_plan_prompt_does_not(self):
        import test_phase2_screen as screen_tests
        with screen_tests.box_for() as box:
            os.environ.pop("XFRAME_NO_SIMPLE")
            sessions.set_setting(box.db, "simple", "on")

            async def scenario(pilot, app):
                await screen_tests.plan(pilot, app)
                await pilot.press("enter")
                await screen_tests.card(pilot, app, "review", 1)
                return True
            run(box, scenario, size=(146, 40))
            stored = user_events(box)
            self.assertTrue(stored[0].get("plan"))
            self.assertNotIn("style", stored[0])                               # the plan answers JSON only
            self.assertEqual(stored[0]["text"], "/tasks add a login page")
            self.assertIn("Your task: build the login form", stored[1]["text"])
            self.assertEqual(stored[1]["style"], SIMPLE_LINE)                  # a task's text gets it


class RejectEsc(unittest.TestCase):
    def test_esc_on_the_reject_question_brings_the_cards_choices_back(self):
        import test_phase2_screen as screen_tests
        with screen_tests.box_for() as box:
            async def scenario(pilot, app):
                store = Store(sqlite3.connect(box.db_path))
                job = store.create_job("tidy", box.workspace, [{"description": "first", "agent": "codex"}])
                store.approve_job(job, by="you")
                await app.job_next(job)
                await screen_tests.card(pilot, app, "review", 1, timeout=30)
                await pilot.pause(0.3)
                await pilot.press("r")
                await pilot.pause(0.2)
                asked = app.ask.kind if app.ask else None
                await pilot.press("escape")
                await pilot.pause(0.3)
                return asked, (app.chooser.picker.kind if app.chooser.is_open else None), store.task(1)["state"]
            asked, back, state = run(box, scenario, size=(146, 44))
            self.assertEqual(asked, "job-reject")
            self.assertEqual(back, "job-review")              # no /tasks needed
            self.assertEqual(state, "awaiting_review")        # nothing was rejected


class JobActions(unittest.TestCase):
    def test_change_cancel_add_allow_and_start_next(self):
        import test_phase2_screen as screen_tests
        with screen_tests.box_for() as box:
            async def scenario(pilot, app):
                store = Store(sqlite3.connect(box.db_path))
                job = store.create_job("tidy", box.workspace, [{"description": "first", "agent": "codex"},
                                                               {"description": "second", "agent": "codex"}])
                store.approve_job(job, by="you")
                app.panel_job = job
                await app.door_picked(("job", job))                # /tasks, the job: its actions
                await pilot.pause(0.3)
                rows = [c.cells[0][0] for c in app.chooser.matches]
                await app.job_action(("change", 2))
                app.close_chooser()                                # as picking a row does
                await app.job_picked("job-change", ("text", 2))
                app.composer.set_value("the second, reworded")
                await pilot.press("enter")
                await pilot.pause(0.2)
                await app.job_picked("job-change", ("agent", 2))
                app.close_chooser()                                # as picking a row does
                await app.job_picked("job-agent", (2, "claude"))
                await app.job_picked("job-change", ("check", 2))
                app.composer.set_value("test -f done.txt")
                await pilot.press("enter")
                await pilot.pause(0.3)
                asked = app.chooser.picker.kind if app.chooser.is_open else None
                await pilot.press("enter")                         # allow it
                await pilot.pause(0.2)
                await app.job_action(("add", job))
                app.composer.set_value("a third one")
                await pilot.press("enter")
                await pilot.pause(0.3)
                # Task 1's try has started; a running task cannot be cancelled, so wait for its try to
                # end (it used to end within the pauses above only by luck: about 1 run in 6 failed).
                await until(pilot, lambda: store.task(1)["state"] != "running", timeout=30)
                await app.job_action(("cancel", 1))
                await pilot.pause(0.2)
                await until(pilot, lambda: store.task(2)["state"] == "awaiting_review" and app.job_run is None,
                            timeout=30)                            # task 2 started next and ended
                await pilot.pause(0.3)
                return rows, asked, plain_screen(app)
            rows, asked, screen = run(box, scenario, size=(146, 44))
            self.assertIn("start the next task", rows)
            self.assertIn("change task 1 · first", rows)
            self.assertIn("cancel task 2 · second", rows)
            self.assertIn("add a task", rows)
            self.assertEqual(asked, "job-allow")
            store = Store(sqlite3.connect(box.db_path))
            first, second, third = store.tasks(1)
            self.assertEqual(first["state"], "cancelled")
            self.assertEqual((second["description"], second["agent"], second["check_command"]),
                             ("the second, reworded", "claude", "test -f done.txt"))
            self.assertTrue(store.check_is_approved(second))
            self.assertEqual(third["description"], "a third one")
            self.assertEqual(second["state"], "awaiting_review")              # started after the cancel
            self.assertIn("● Claude Code · task 2 · try 1", screen)


class Reopened(unittest.TestCase):
    def test_a_plan_turn_reopened_shows_a_short_line_and_the_welcome_lists_jobs(self):
        import test_phase2_screen as screen_tests
        with screen_tests.box_for() as box:
            async def first(pilot, app):
                await screen_tests.plan(pilot, app)
                await pilot.press("enter")
                await screen_tests.card(pilot, app, "review", 1)
                return app.thread.id
            conversation = run(box, first, size=(146, 40))

            async def again(pilot, app):
                welcome = plain_screen(app)
                await app.resume_conversation(conversation)
                await pilot.pause(0.6)
                return welcome, plain_screen(app)
            welcome, reopened = run(box, again, size=(146, 60))
            # One line: task 1 waits for his review, so the job needs him.
            self.assertRegex(welcome, r"jobs\s+0 working · 1 needs you · 0 done · 0 old cards   alt\+t: all jobs")
            self.assertNotIn("open job", welcome)
            self.assertIn("/tasks add a login page", reopened)
            self.assertIn("Task list proposed: 3 tasks", reopened)
            self.assertNotIn('"agent"', reopened)
            self.assertNotIn("Plan this job", reopened)


if __name__ == "__main__":
    unittest.main()


class HandCheckFixes(unittest.TestCase):
    def test_at_start_the_logo_is_whole_or_not_there_and_the_card_is_seen(self):
        import test_phase2_screen as screen_tests
        with screen_tests.box_for(script={"build the login form": {"write": "form.html", "mode": "hang"}}) as box:
            async def first(pilot, app):
                await screen_tests.plan(pilot, app)
                await pilot.press("enter")
                await until(pilot, lambda: [c for c in box.calls() if c["agent"] == "grandchild"], timeout=20)
                await pilot.press("escape")                        # cut off: the cut-off card
                await screen_tests.card(pilot, app, "stopped", 1)
                return True
            run(box, first, size=(146, 32))
            results = []
            for kind in ("stopped", "review"):
                async def again(pilot, app):
                    # At start the waiting card is said in the chat; its choices wait for alt+t.
                    await until(pilot, lambda: "Alt+T: " in plain_screen(app), timeout=10)
                    await pilot.pause(1.0)
                    return (app.welcome.short, app.transcript.max_scroll_y, plain_screen(app))
                results.append(run(box, again, size=(146, 32)))
                if kind == "stopped":                              # then a try that ends: the review card
                    os.environ["FAKE_JOB_SCRIPT"] = json.dumps({"build the login form": {"write": "form.html"}})

                    async def restart(pilot, app):
                        await screen_tests.card(pilot, app, "stopped", 1, timeout=10)
                        await pilot.press("s")
                        await screen_tests.card(pilot, app, "review", 1)
                        return True
                    run(box, restart, size=(146, 32))
            for short, scroll, screen in results:
                self.assertTrue(short or scroll == 0, (short, scroll))      # never a logo cut in half
                self.assertTrue("Claude Code and Codex. One window. One chat." in screen or short)
            self.assertIn("! task 1 was cut off", results[0][2])
            self.assertIn("✅ task 1 ended · xframe's check passed · Alt+T: accept or reject", results[1][2])

    def test_the_lock_names_the_task_that_failed_and_stopped_cards_can_be_viewed(self):
        import test_phase2_screen as screen_tests
        with screen_tests.box_for(script={"build the login form": {"mode": "crash"}}) as box:
            async def scenario(pilot, app):
                await screen_tests.plan(pilot, app)
                await pilot.press("enter")
                await screen_tests.card(pilot, app, "stopped", 1)
                failed = plain_screen(app)
                await pilot.press("v")
                await pilot.pause(0.6)
                return failed, plain_screen(app), app.chooser.picker.kind if app.chooser.is_open else None
            failed, viewed, back = run(box, scenario, size=(146, 44))
            self.assertIn("✗ task 1 failed · build the login form", failed)
            self.assertIn("details", failed)
            self.assertIn("close this job: it will not ask again", failed)
            self.assertRegex(failed, r"3  write the tests\s+Claude Code\s+locked: task 1 failed")
            self.assertNotIn("1, 2 failed", failed)
            self.assertIn("task 1 · try 1 · build the login form", viewed)
            self.assertIn("what Codex did", viewed)
            self.assertEqual(back, "job-stopped")                            # its choices come back
