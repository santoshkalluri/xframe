"""The owner's list (part 4): view any task's work later, hidden folders in the home folder,
/simple answers and length, /auto. Stand-ins only."""

import json
import os
import sqlite3
import subprocess
import unittest
from pathlib import Path
from unittest import mock

from helpers import Sandbox

import sessions
from controller import run as runner
from controller.store import Store
from test_app import plain_screen, until
from test_phase2 import one_task, run_try
from test_step16 import run
import test_phase2_screen as jobs


async def say_command(pilot, app, text):
    app.composer.set_value(text)
    await pilot.press("enter")
    await pilot.pause(0.5)


class ViewLater(unittest.TestCase):
    def test_an_accepted_task_can_be_viewed_from_the_jobs_list_every_try(self):
        with jobs.box_for() as box:
            async def scenario(pilot, app):
                await jobs.plan(pilot, app)
                await pilot.press("enter")
                await jobs.card(pilot, app, "review", 1)
                await pilot.press("r")
                await pilot.pause(0.2)
                app.composer.set_value("again please")
                await pilot.press("enter")
                await until(pilot, lambda: app.jobs.tries_used(1) == 2, timeout=20)
                await jobs.card(pilot, app, "review", 1)
                await pilot.press("a")                                # accepted: its card is gone
                await jobs.card(pilot, app, "review", 2)
                await pilot.press("escape")
                await pilot.pause(0.3)
                await app.door_picked(("job", 1))
                await pilot.pause(0.3)
                rows = [c.cells[0][0] for c in app.chooser.matches]
                await app.job_action(("view", 1))
                await pilot.pause(0.3)
                tries = [c.cells[0][0] for c in app.chooser.matches]
                await pilot.press("down", "enter")                    # the first try
                await pilot.pause(0.6)
                return rows, tries, plain_screen(app)
            rows, tries, screen = run(box, scenario, size=(146, 44))
            self.assertEqual(rows[0], "the card that waits · task 2")
            self.assertIn("view the work · task 1 · build the login form", rows)
            self.assertEqual(tries, ["try 2", "try 1"])
            self.assertIn("task 1 · try 1 · build the login form", screen)
            self.assertIn("what Codex said (a claim, not checked)", screen)


def git(*args, cwd):
    subprocess.run(["git", *args], cwd=cwd, check=True, capture_output=True)


class HomeHiddenFolders(unittest.TestCase):
    def check(self, home):
        with Sandbox() as box:
            git("init", "-q", cwd=box.workspace)
            for n in range(8):
                (box.workspace / f"f{n}.txt").write_text("x")
            git("add", "-A", cwd=box.workspace)                           # tracked: over the cap, quiet in git
            git("-c", "user.email=x@y", "-c", "user.name=x", "commit", "-q", "-m", "start", cwd=box.workspace)
            store, job, task = one_task(box)

            async def work(runner_, event):
                from agents import base as ev
                if isinstance(event, ev.Tool) and not (box.workspace / "hello-world").exists():
                    (box.workspace / "hello-world").mkdir()
                    (box.workspace / "hello-world" / "hello.py").write_text("print('hello world')\n")
                    (box.workspace / ".codex").mkdir()
                    (box.workspace / ".codex" / "log").write_text("another program\n")
            with mock.patch.object(runner, "FOLDER_FILES", 5), \
                    mock.patch.object(Path, "home", return_value=box.workspace if home else box.dir):
                tried, _ = run_try(store, task, work)
            rows = sorted(e["location"] for e in store.evidence(tried.attempt_id) if e["kind"] == "file")
            notes = " ".join(e["summary"] for e in store.evidence(tried.attempt_id) if e["kind"] == "note")
            return rows, notes

    def test_in_the_home_folder_hidden_top_folders_are_left_out_and_said_once(self):
        rows, notes = self.check(home=True)
        self.assertIn("hello-world", rows)
        self.assertNotIn(".codex", rows)
        self.assertIn("Hidden folders at the top of your home folder are left out", notes)

    def test_in_any_other_folder_nothing_is_left_out(self):
        rows, notes = self.check(home=False)
        self.assertIn(".codex", rows)
        self.assertNotIn("Hidden folders", notes)


class SimpleAndAuto(unittest.TestCase):
    def test_simple_answers_in_two_words_and_takes_a_long_line(self):
        with Sandbox() as box:
            os.environ.pop("XFRAME_NO_SIMPLE")
            long_line = "Be clear. " * 190                              # 1900 characters
            async def scenario(pilot, app):
                await say_command(pilot, app, "/simple off")
                off = plain_screen(app)
                await say_command(pilot, app, "/simple on")
                on = plain_screen(app)
                await say_command(pilot, app, f"/simple {long_line}")
                stored = sessions.setting(app.ws.db, "simple.line")
                await say_command(pilot, app, "/simple")
                return off, on, stored, plain_screen(app)
            off, on, stored, shown = run(box, scenario, size=(146, 40))
            self.assertIn("simple off", off)
            self.assertNotIn("Talk like a normal person", off)
            self.assertIn("simple on", on)
            self.assertNotIn("Talk like a normal person", on)
            self.assertEqual(stored, long_line.strip())                    # not cut at 600
            self.assertIn("xframe adds this line", shown)                  # /simple alone shows it

    def test_auto_shows_and_sets_the_number_of_passes(self):
        with Sandbox() as box:
            async def scenario(pilot, app):
                await say_command(pilot, app, "/auto")
                first = plain_screen(app)
                await say_command(pilot, app, "/auto 20")
                await say_command(pilot, app, "/auto 99")
                refused = plain_screen(app)
                await say_command(pilot, app, "/shortcuts")
                return first, refused, plain_screen(app), sessions.setting(app.ws.db, "auto.passes")
            first, refused, keys, saved = run(box, scenario, size=(146, 50))
            self.assertIn("at most 6 times", first)
            self.assertEqual(saved, "20")
            self.assertIn("/auto takes a number from 1 to 50", refused)
            self.assertIn("at most 20", keys)


if __name__ == "__main__":
    unittest.main()
