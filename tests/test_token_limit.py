"""Worker token limits with the repository's fake CLIs and disposable databases."""

import asyncio
from contextlib import closing
import os
import sqlite3
import subprocess
import sys
import time
import unittest
from unittest.mock import patch

from helpers import ROOT, Sandbox, alive
from test_app import plain_screen, until
from test_step16 import run

import agents
from agents import profiles
import sessions
from agents.base import Done
from controller.run import TryRun
from controller.schedule import next_task
from controller.store import Refused, Store, open_store


def job_with_worker(box, mode="tokensteps", *, agent="codex", cap=30, folder=None):
    store = Store(box.db)
    sessions.set_setting(box.db, "jobs.tries_per_task", 1)
    job = store.create_job("Worker token exercise", folder or box.workspace,
                           [{"description": f"Do the work [fake:{mode}]", "agent": agent,
                             "check": "touch checked"}],
                           team={"supervisor": ["claude", ""], "workers": "all"})
    store.approve_job(job, by="owner")
    if cap is not None:
        store.set_worker_limit(job, cap)
    return store, job, store.tasks(job)[0]["id"]


async def work(store, task):
    runner = TryRun(store, task)
    async for _ in runner.events():
        pass
    return store.attempt(runner.attempt_id)


def limit_hits(store, job):
    return [event for event in store.events(job) if event["kind"] == "worker.limit.hit"]


class WorkerTokenLimit(unittest.TestCase):
    def assert_stopped(self, store, job, task, tokens=30):
        attempt = store.newest_attempt(task)
        self.assertEqual(store.task(task)["state"], "interrupted", "Worker ran past its token limit")
        self.assertIsNotNone(attempt["finished"])
        self.assertEqual(attempt["tokens"], tokens)
        self.assertEqual(store.job_tokens(job), (tokens, 0))
        self.assertEqual(len(limit_hits(store, job)), 1)
        self.assertEqual(store.tries_used(task), 0)
        return attempt

    def test_live_stop_kills_the_worker_and_its_helper_and_saves_a_note(self):
        with Sandbox() as box:
            store, job, task = job_with_worker(box)

            async def exercise(pilot, app):
                await app.job_next(job)
                await until(pilot, lambda: store.newest_attempt(task) is not None and app.job_run is None)
                await pilot.pause(.2)
                return " ".join(plain_screen(app).split())

            screen = run(box, exercise)
            attempt = self.assert_stopped(store, job, task)
            self.assertFalse((box.workspace / "worker-finished").exists())
            self.assertFalse((box.workspace / "checked").exists())
            worker = box.turn_calls()[0]
            helpers = [c["pid"] for c in box.calls() if c["agent"] == "leftover"]
            self.assertTrue(helpers)
            self.assertFalse(any(alive(pid) for pid in [worker["pid"], *helpers]))
            self.assertIn("stopped at the worker token limit", screen)
            self.assertEqual(screen.count("Raise the limit or set it to 0"), 1)
            self.assertIn("30 tokens", screen)
            turn = box.db.execute("SELECT outcome FROM turns WHERE id=?", (attempt["turn_id"],)).fetchone()
            self.assertEqual(turn[0], "interrupted")

    def test_raise_limit_and_continue_in_the_same_session_with_one_try_allowed(self):
        with Sandbox() as box:
            store, job, task = job_with_worker(box)
            first = asyncio.run(work(store, task))
            self.assert_stopped(store, job, task)
            with self.assertRaisesRegex(Refused, "30 tokens recorded"):
                store.again(task, by="owner")
            self.assertEqual(store.task(task)["state"], "interrupted")
            store.set_worker_limit(job, 60)
            store.again(task, by="owner")
            self.assertEqual(next_task(box.db, job), task)
            second = asyncio.run(work(store, task))
            self.assertEqual(second["tokens"], 30, "The completed try's tokens must count during the next try")
            self.assertEqual(store.tries_used(task), 0)
            store.set_worker_limit(job, 200)
            store.again(task, by="owner")
            last = asyncio.run(work(store, task))
            self.assertEqual((last["outcome"], last["tokens"]), ("ended", 42))
            self.assertEqual(store.tries_used(task), 1)
            self.assertEqual({c["argv"][1] for c in box.turn_calls()}, {first["native_id"]})
            self.assertEqual(last["native_id"], first["native_id"])
            self.assertTrue((box.workspace / "checked").exists())

    def test_zero_allows_a_stopped_worker_to_continue(self):
        with Sandbox() as box:
            store, job, task = job_with_worker(box)
            asyncio.run(work(store, task))
            self.assert_stopped(store, job, task)
            store.set_worker_limit(job, 0)
            store.again(task, by="owner")
            attempt = asyncio.run(work(store, task))
            self.assertEqual((attempt["outcome"], attempt["tokens"]), ("ended", 42))
            self.assertEqual(len(limit_hits(store, job)), 1)

    def test_no_limit_and_two_jobs_only_stop_the_one_over_its_limit(self):
        with Sandbox() as box:
            store, job, task = job_with_worker(box)
            other = box.dir / "other"
            other.mkdir()
            with (box.codex_home / "config.toml").open("a") as config:
                config.write(f'\n[projects."{other}"]\ntrust_level = "trusted"\n')
            _, open_job, open_task = job_with_worker(box, cap=None, folder=other)
            sessions.set_setting(box.db, "jobs.running_at_once", 2)

            async def both():
                return await asyncio.gather(work(store, task), work(store, open_task))

            _, free = asyncio.run(both())
            self.assertEqual((free["outcome"], free["tokens"]), ("ended", 42))
            self.assertTrue((other / "checked").exists())
            self.assertEqual(limit_hits(store, open_job), [])
            self.assert_stopped(store, job, task)

    def test_a_limit_set_in_another_window_applies_to_a_running_worker(self):
        with Sandbox(FAKE_TOKEN_PAUSE=".7") as box:
            store, job, task = job_with_worker(box, cap=None)

            async def edit_while_running():
                running = asyncio.create_task(work(store, task))
                while not box.db.execute("SELECT 1 FROM turn_events WHERE kind='context'").fetchone():
                    self.assertFalse(running.done())
                    await asyncio.sleep(.02)
                with closing(sqlite3.connect(box.db_path)) as other:
                    Store(other).set_worker_limit(job, 30)
                await running

            asyncio.run(asyncio.wait_for(edit_while_running(), 12))
            self.assert_stopped(store, job, task)

    def test_normal_completion_wins_when_crossing_and_completion_arrive_together(self):
        for mode in ("tokenrace", "tokenfinish"):
            with self.subTest(mode=mode), Sandbox() as box:
                store, job, task = job_with_worker(box, mode)
                attempt = asyncio.run(work(store, task))
                self.assertEqual((attempt["outcome"], attempt["tokens"]), ("ended", 30))
                self.assertEqual(store.task(task)["state"], "awaiting_review")
                self.assertTrue((box.workspace / "checked").exists())
                finished = [e for e in store.events(job) if e["kind"] in ("task.review", "task.interrupted")]
                self.assertEqual([e["kind"] for e in finished], ["task.review"])
                self.assertEqual(store.tries_used(task), 1)
                self.assertEqual(len(limit_hits(store, job)), int(mode == "tokenfinish"))
                notices = [e for e in store.events(job) if e["kind"] == "worker.limit.notice"]
                self.assertEqual(len(notices), 1)
                notice = store.worker_limit_notice(job, attempt["id"])
                self.assertEqual((notice["total"], notice["cap"]), (30, 30))
                self.assertEqual(notice["finished_after_stop"], mode == "tokenfinish")
        with Sandbox() as box:
            store, job, task = job_with_worker(box)
            asyncio.run(work(store, task))
            self.assert_stopped(store, job, task)

    def test_reopen_keeps_the_reason_and_the_usage(self):
        with Sandbox() as box:
            store, job, task = job_with_worker(box)
            asyncio.run(work(store, task))
            with closing(sqlite3.connect(box.db_path)) as reopened:
                reopened.row_factory = sqlite3.Row
                self.assert_stopped(open_store(reopened), job, task)
            screen = run(box, lambda pilot, app: self.wait_for_note(pilot, app))
            self.assertNotIn("closed while task", screen)

    def test_crash_while_the_keeper_cleans_up_preserves_the_stop(self):
        with Sandbox() as box:
            store, job, task = job_with_worker(box)
            command = [sys.executable, "-c", """
import asyncio
import sqlite3
import sys
from controller.store import Store
from test_token_limit import work

with sqlite3.connect(sys.argv[1]) as db:
    db.row_factory = sqlite3.Row
    asyncio.run(work(Store(db), int(sys.argv[2])))
""", str(box.db_path), str(task)]
            env = {**os.environ, "PYTHONPATH": str(ROOT / "tests")}
            with subprocess.Popen(command, cwd=ROOT, env=env, stdout=subprocess.DEVNULL,
                                  stderr=subprocess.PIPE, text=True) as child:
                try:
                    deadline = time.monotonic() + 10
                    while not limit_hits(store, job) and child.poll() is None and time.monotonic() < deadline:
                        time.sleep(.02)
                    self.assertTrue(limit_hits(store, job), "The worker never recorded a live limit stop")
                    self.assertEqual(store.newest_attempt(task)["outcome"], "running")
                finally:
                    if child.poll() is None:
                        child.kill()
                    child.communicate(timeout=10)
            pids = [c["pid"] for c in box.calls() if c["agent"] == "leftover"] + [box.turn_calls()[0]["pid"]]
            deadline = time.monotonic() + 6
            while any(alive(pid) for pid in pids) and time.monotonic() < deadline:
                time.sleep(.02)
            self.assertFalse(any(alive(pid) for pid in pids))
            with closing(sqlite3.connect(box.db_path)) as reopened:
                reopened.row_factory = sqlite3.Row
                attempt = self.assert_stopped(open_store(reopened), job, task)
                self.assertEqual(reopened.execute("SELECT outcome FROM turns WHERE id=?",
                                                 (attempt["turn_id"],)).fetchone()[0], "interrupted")

    def test_claude_stops_on_the_first_completed_message_from_the_recording(self):
        with Sandbox(FAKE_DELAY=".015") as box:
            store, job, task = job_with_worker(box, "normal", agent="claude", cap=34916)
            asyncio.run(work(store, task))
            self.assert_stopped(store, job, task, tokens=34916)
            self.assertFalse((box.workspace / "checked").exists())

    async def wait_for_note(self, pilot, app):
        await until(pilot, lambda: "stopped at the worker token limit" in plain_screen(app))
        return plain_screen(app)

    def test_exec_usage_is_only_at_the_end_and_screen_says_so(self):
        with Sandbox(FAKE_CODEX_APPSERVER="off") as box:
            store, job, task = job_with_worker(box, "normal")
            attempt = asyncio.run(work(store, task))
            self.assertEqual((attempt["outcome"], attempt["tokens"]), ("ended", 69271))
            self.assertEqual(limit_hits(store, job), [])
            self.assertEqual([e["kind"] for e in store.events(job) if e["kind"] == "worker.limit.notice"],
                             ["worker.limit.notice"])
            notice = store.worker_limit_notice(job, attempt["id"])
            self.assertEqual((notice["total"], notice["cap"]), (69271, 30))
            self.assertTrue((box.workspace / "checked").exists())
            later = store.add_task(job, "Another task", "codex")
            with self.assertRaisesRegex(Refused, "69271 tokens recorded"):
                store.start_try(later)

            async def screen(pilot, app):
                await app.job_action(("limit", job))
                await pilot.pause(.2)
                return " ".join(plain_screen(app).split())

            self.assertIn("Codex: checked while it works. In fallback mode, checked when the try ends", run(box, screen))

    def test_missing_usage_still_pauses_the_next_start(self):
        with Sandbox() as box:
            store, job, task = job_with_worker(box, "normal", cap=100000)
            attempt = store.start_try(task)
            turn_id = box.db.execute("INSERT INTO turns(native_id, agent, started, outcome) "
                                     "VALUES ('fake', 'codex', 0, 'completed')").lastrowid
            store.end_try(attempt, "ended", turn_id=turn_id)
            later = store.add_task(job, "Another task", "codex")
            with self.assertRaisesRegex(Refused, "A token count is missing"):
                store.start_try(later)


class RecordedUsage(unittest.TestCase):
    def test_live_samples_match_the_final_totals_in_recorded_turns(self):
        for agent, steps in (("claude", [34916, 70025]), ("codex", [22926, 46037, 69251])):
            for profile in (False, True):
                with self.subTest(agent=agent, profile=profile), Sandbox(FIXTURE_KEY="dummy") as box:
                    adapter = agents.get(agent)
                    if profile:
                        row, = profiles.manage(box.db, "add", "recorded", runtime=agent,
                                               endpoint="https://fixture.invalid", model="fixture",
                                               key_env="FIXTURE_KEY")
                        profiles.enable_live(box.db, row["id"])
                        profiles.load(box.db)
                        self.addCleanup(profiles.unload)
                        adapter = agents.get(row["id"])
                    folder = str(box.workspace)

                    async def replay():
                        native_id = await asyncio.to_thread(adapter.start_session, folder, "Token sample")
                        turn = adapter.send_message(native_id, True, "read note.txt", folder)
                        samples, final = [], None
                        turn.token_usage = samples.append
                        async for event in adapter.stream_events(turn):
                            if isinstance(event, Done):
                                final = event
                        return samples, final

                    original_env = adapter.process_env
                    fake_env = {k: v for k, v in os.environ.items() if k.startswith("FAKE_")}

                    def replay_env():
                        return {**(original_env() or os.environ), **fake_env}

                    with patch.object(adapter, "process_env", side_effect=replay_env):
                        samples, final = asyncio.run(replay())
                    self.assertEqual(samples, steps)
                    self.assertEqual(samples[-1], final.tokens_in + final.tokens_out)
