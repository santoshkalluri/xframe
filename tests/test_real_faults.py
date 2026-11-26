"""Four faults found with the real agents: the folder look never stalls a try, the plan card
shows whole task texts, "needs your OK" is not a failure, a failed task's card comes back at
start. Stand-ins only."""

import json
import os
import sqlite3
import subprocess
import time
import unittest
from unittest import mock

from helpers import Sandbox

from controller import run as runner
from controller.store import Store
from test_app import plain_screen, until
from test_phase2 import one_task, run_try
from test_step16 import run
import test_phase2_screen as jobs


def git(*args, cwd):
    subprocess.run(["git", *args], cwd=cwd, check=True, capture_output=True)


class FolderLook(unittest.TestCase):
    def test_only_the_job_folder_counts_inside_a_bigger_repository(self):
        with Sandbox() as box:
            git("init", "-q", cwd=box.dir)                            # the repo's top is ABOVE the job folder
            (box.dir / "elsewhere.txt").write_text("old\n")
            store, job, task = one_task(box)

            async def work(runner_, event):
                from agents import base as ev
                if isinstance(event, ev.Tool) and not (box.workspace / "hello.py").exists():
                    (box.workspace / "hello.py").write_text("print('hello')\n")        # the agent's work
                    (box.dir / "elsewhere.txt").write_text("touched by another program\n")
                    (box.dir / "newdir-outside").mkdir()
            tried, _ = run_try(store, task, work)
            rows = {e["location"]: e for e in store.evidence(tried.attempt_id) if e["kind"] == "file"}
            self.assertEqual(list(rows), ["hello.py"])                    # by name, nothing outside
            self.assertIsNotNone(rows["hello.py"]["hash"])
            self.assertFalse(any(".." in e["location"] for e in store.evidence(tried.attempt_id) if e["location"]))

    def test_over_the_cap_inside_a_repository_git_lists_the_folder_coarsely(self):
        with Sandbox() as box:
            git("init", "-q", cwd=box.dir)
            git("-c", "user.email=x@y", "-c", "user.name=x", "commit", "-q", "--allow-empty", "-m", "start", cwd=box.dir)
            for n in range(8):
                (box.workspace / f"f{n}.txt").write_text("x")
            git("add", "-A", cwd=box.dir)
            git("-c", "user.email=x@y", "-c", "user.name=x", "commit", "-q", "-m", "files", cwd=box.dir)
            store, job, task = one_task(box)

            async def work(runner_, event):
                from agents import base as ev
                if isinstance(event, ev.Tool) and not (box.workspace / "newdir").exists():
                    (box.workspace / "newdir").mkdir()
                    (box.workspace / "newdir" / "a.py").write_text("print(1)\n")
                    (box.workspace / "f3.txt").write_text("changed\n")
                    (box.dir / "outside.txt").write_text("not ours\n")
            with mock.patch.object(runner, "FOLDER_FILES", 5):
                look = runner.snapshot(box.workspace)
                self.assertTrue(look.get("coarse"))
                tried, _ = run_try(store, task, work)
            rows = {e["location"]: e["summary"] for e in store.evidence(tried.attempt_id) if e["kind"] == "file"}
            self.assertEqual(sorted(rows), ["f3.txt", "newdir"])
            self.assertTrue(rows["newdir"].startswith("folder"))
            notes = [e["summary"] for e in store.evidence(tried.attempt_id) if e["kind"] == "note"]
            self.assertTrue(any("git listed what changed" in n for n in notes))

    def test_a_git_that_hangs_never_stalls_or_breaks_the_try(self):
        with Sandbox() as box:
            (box.bin / "git").write_text("#!/bin/sh\nsleep 30\n")
            (box.bin / "git").chmod(0o755)
            for n in range(8):
                (box.workspace / f"f{n}.txt").write_text("x")
            store, job, task = one_task(box)
            started = time.monotonic()
            with mock.patch.object(runner, "SNAPSHOT_SECONDS", 1), mock.patch.object(runner, "FOLDER_FILES", 5):
                result = runner.snapshot(box.workspace)
                self.assertLess(time.monotonic() - started, 3)
                self.assertIn("could not compare the folder's files in time", result["error"])
                tried, _ = run_try(store, task)
            self.assertEqual(tried.outcome, "ended")                     # the try went on
            notes = [e["summary"] for e in store.evidence(tried.attempt_id) if e["kind"] == "note"]
            self.assertTrue(any("could not compare the folder's files in time" in n for n in notes), notes)
            self.assertEqual(store.task(task)["state"], "awaiting_review")

    def test_an_untracked_job_folder_over_the_cap_is_not_compared_never_shown_as_dot(self):
        with Sandbox() as box:
            git("init", "-q", cwd=box.dir)                            # "work" is untracked as a whole
            for n in range(8):
                (box.workspace / f"f{n}.txt").write_text("x")
            with mock.patch.object(runner, "FOLDER_FILES", 5):
                look = runner.snapshot(box.workspace)
            self.assertTrue(look.get("over"))
            self.assertEqual(look["files"], {})

    def test_a_folder_that_is_no_repository_is_walked_and_over_the_cap_not_compared(self):
        with Sandbox() as box:
            look = runner.snapshot(box.workspace)
            self.assertEqual(look["kind"], "walk")
            self.assertIn("note.txt", look["files"])
            for n in range(8):
                (box.workspace / f"f{n}.txt").write_text("x")
            with mock.patch.object(runner, "FOLDER_FILES", 5):
                self.assertTrue(runner.snapshot(box.workspace).get("over"))


LONG_PLAN = [
    {"task": "Create hello.py in the folder. When run with python3 it must print exactly hello and nothing "
             "else, followed by one newline.", "agent": "codex", "after": [], "check": "true"},
    {"task": "Create test_hello.py using only the standard-library unittest module; it runs hello.py and checks "
             "that the output is exactly hello.", "agent": "codex", "after": [1], "check": "true"},
]


class WholeTaskText(unittest.TestCase):
    def test_the_plan_card_and_the_review_card_show_every_word(self):
        with jobs.box_for(FAKE_PLAN=json.dumps(LONG_PLAN)) as box:
            async def scenario(pilot, app):
                await jobs.plan(pilot, app)
                card = plain_screen(app)
                await pilot.press("enter")
                await jobs.card(pilot, app, "review", 1)
                return card, plain_screen(app)
            card, review = run(box, scenario, size=(146, 44))
            import re
            bars = re.compile(r"[│▎▕▐▌▁▂▃▄▅▆▇█]")                    # the scrollbar and reply bars
            flat_card = " ".join(bars.sub(" ", card).split())
            flat_review = " ".join(bars.sub(" ", review).split())
            for task in LONG_PLAN:
                self.assertIn(task["task"], flat_card)
            self.assertIn("after 1", card)
            self.assertIn("task 1 ended ·", flat_review)        # the done message: short (details hold the rest)


class NeedsYou(unittest.TestCase):
    def test_an_agent_that_needs_the_owner_is_not_a_failure_of_the_work(self):
        with jobs.box_for(trusted=False) as box:
            async def scenario(pilot, app):
                store = Store(sqlite3.connect(box.db_path))
                job = store.create_job("j", box.workspace, [{"description": "make hello.py", "agent": "codex"}])
                store.approve_job(job, by="you")
                app.panel_job = job
                await app.job_next(job)
                await jobs.card(pilot, app, "stopped", 1, timeout=30)      # he opens it (alt+t)
                return plain_screen(app)
            screen = run(box, scenario, size=(146, 40))
            self.assertIn("! task 1 needs you · make hello.py", screen)
            self.assertIn("Codex has not been allowed to work in this folder yet. Open Codex in its own window", screen)
            self.assertRegex(screen, r"! 1  make hello.py\s+Codex\s+needs your OK")
            self.assertIn("start it again", screen)
            self.assertIn("close this job: it will not ask again", screen)
            self.assertNotIn("failed, error", screen)
            self.assertEqual(Store(sqlite3.connect(box.db_path)).tries_used(1), 0)   # no try used


class FailedCardAtStart(unittest.TestCase):
    def test_a_failed_task_brings_its_card_up_at_start(self):
        with jobs.box_for(script={"build the login form": {"mode": "crash"}}) as box:
            async def first(pilot, app):
                await jobs.plan(pilot, app)
                await pilot.press("enter")
                await jobs.card(pilot, app, "stopped", 1)
                return True
            run(box, first, size=(146, 32))

            async def again(pilot, app):
                await until(pilot, lambda: "Alt+T: start it again or close this job" in plain_screen(app), timeout=10)
                await pilot.pause(0.8)
                return (app.welcome.short, app.transcript.scroll_y, app.transcript.max_scroll_y, plain_screen(app),
                        app.chooser.is_open)
            short, scroll, top, screen, chooser_open = run(box, again, size=(146, 32))
            self.assertIn("✗ task 1 failed · build the login form", screen)
            self.assertIn("Alt+T: start it again or close this job", screen)
            self.assertFalse(chooser_open)                           # at start it never takes his keys
            self.assertTrue(short or top == 0)                       # the logo whole or not there
            self.assertGreaterEqual(scroll, 0)


if __name__ == "__main__":
    unittest.main()
