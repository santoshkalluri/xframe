"""Replay the stale check, folder collision, crash recovery, and welcome count."""
import asyncio
from contextlib import closing, contextmanager, nullcontext
import json
import os
import shlex
import shutil
import sqlite3
import subprocess
import sys
import time
import unittest
from unittest import mock

from helpers import ROOT, Sandbox
from controller.memory import handover
from controller.run import TryRun
from controller.store import Refused, Store
from test_app import plain_screen, until
from test_step16 import run
from test_team_status_report import Report
from ui.app import jobs_here


def approved(db, folder, tasks, team=None):
    store = Store(db)
    job = store.create_job("closeout", folder, tasks, team=team)
    store.approve_job(job, by="owner")
    return store, job


class CheckFreshness(unittest.TestCase):
    @contextmanager
    def finished(self, check="grep -qx GOOD note.txt", files=None, links=False):
        script = {"write note": {"write": "note.txt", "contents": {"note.txt": "GOOD\n"},
                                 "report": "yes,yes,yes"}}
        with Sandbox(FAKE_JOB_SCRIPT=json.dumps(script)) as box:
            for name, content in (files or {}).items():
                (box.workspace / name).write_text(content)
            if links:
                (box.workspace / "sub").mkdir()
                (box.workspace / "dir-link").symlink_to("sub", target_is_directory=True)
                (box.workspace / "file-link").symlink_to("note.txt")
                (box.workspace / "dangling-link").symlink_to("missing")
                (box.dir / "outside").write_text("original")
                (box.workspace / "outside-link").symlink_to("../outside")
            store, job = approved(box.db, box.workspace, [
                {"agent": "claude", "description": "write note", "check": check},
                {"agent": "claude", "description": "follow up", "after": [0]},
            ], team={"supervisor": ["codex", ""], "workers": "all"})
            first, second = [task["id"] for task in store.tasks(job)]
            runner = TryRun(store, first)

            async def run():
                async for _ in runner.events():
                    pass

            asyncio.run(run())
            self.assertEqual(store.task(first)["state"], "awaiting_review")
            self.assertEqual(self.checks(store, runner.attempt_id), ["exit 0"])
            yield box, store, job, first, second, runner.attempt_id

    @staticmethod
    def checks(store, attempt):
        return [r["summary"].partition("\n")[0] for r in store.evidence(attempt) if r["kind"] == "check"]

    def test_changed_file_blocks_accept_and_leaves_dependency_pending(self):
        with self.finished() as (box, store, _, first, second, attempt):
            (box.workspace / "note.txt").write_text("BAD\n")
            refusal = ""
            try:
                store.accept(first, attempt, by="supervisor")
            except Refused as exc:
                refusal = str(exc)
            states = [store.task(task)["state"] for task in (first, second)]
            checks = self.checks(store, attempt)
            print(f"changed: {states}, checks {checks}, refusal {refusal or '(none)'}")
            self.assertIn("the check failed", refusal)
            self.assertEqual(states, ["awaiting_review", "pending"])
            self.assertEqual(checks, ["exit 0", "exit 1"])

    def test_untouched_accepts_without_running_the_check_twice(self):
        with self.finished("grep -qx GOOD note.txt && touch check-created.txt") as (
                box, store, _, first, second, attempt):
            cache = box.workspace / "__pycache__"
            cache.mkdir()
            (cache / "check.pyc").touch()
            store.accept(first, attempt, by="supervisor")
            states = [store.task(task)["state"] for task in (first, second)]
            checks = self.checks(store, attempt)
            print(f"untouched: {states}, checks {checks}")
            self.assertEqual(states, ["completed", "ready"])
            self.assertEqual(checks, ["exit 0"])

    def test_changed_workspace_is_reported_before_an_owner_override(self):
        with self.finished() as (box, store, job, first, second, attempt):
            (box.workspace / "note.txt").write_text("BAD\n")
            app = Report(box.db)
            asyncio.run(app.job_action(("report", job)))
            report = "\n".join(app.said)
            self.assertIn("files changed after the check", report)
            self.assertIn("0 checks passed", report)
            self.assertIn("files changed after the check", handover(store, job))
            store.accept(first, attempt, by="owner")
            self.assertEqual(store.task(second)["state"], "ready")
            self.assertIn("files changed after the check", handover(store, job, second))
            print("status and handover flag changed files, including after the owner's override")

    def test_links_do_not_cause_a_second_check(self):
        with self.finished(links=True) as (box, store, _, first, second, attempt):
            (box.dir / "outside").write_text("changed outside the job")
            store.accept(first, attempt, by="supervisor")
            self.assertEqual(store.task(second)["state"], "ready")
            print(f"unchanged links: checks {self.checks(store, attempt)}")
            self.assertEqual(self.checks(store, attempt), ["exit 0"])

    def test_real_file_and_link_changes_both_cause_a_second_check(self):
        for change in ("file", "link"):
            with self.subTest(change=change), self.finished(links=True) as (
                    box, store, _, first, second, attempt):
                if change == "file":
                    (box.workspace / "sub" / "new-file").touch()
                else:
                    link = box.workspace / "dangling-link"
                    link.unlink()
                    link.symlink_to("still-missing")
                store.accept(first, attempt, by="supervisor")
                self.assertEqual(store.task(second)["state"], "ready")
                print(f"changed {change} with links present: checks {self.checks(store, attempt)}")
                self.assertEqual(self.checks(store, attempt), ["exit 0", "exit 0"])

    def test_successful_recheck_replaces_the_pass_and_is_historical_after_acceptance(self):
        with self.finished() as (box, store, job, first, second, attempt):
            (box.workspace / "other.txt").write_text("another file changed\n")
            store.accept(first, attempt, by="xframe")
            self.assertEqual(self.checks(store, attempt), ["exit 0", "exit 0"])
            self.assertEqual(store.newest_check(attempt)["recheck"], "yes")
            self.assertEqual(store.task(second)["state"], "ready")
            (box.workspace / "note.txt").write_text("BAD\n")
            self.assertIn("Check passed when it was accepted", handover(store, job, second))
            print("successful xframe re-check released its dependency and the handover dates the pass")

    def test_unavailable_folder_comparison_makes_xframe_run_the_check_again(self):
        with self.finished() as (_, store, _, first, second, attempt):
            with mock.patch("controller.run.FOLDER_FILES", 0):
                store.accept(first, attempt, by="xframe")
            self.assertEqual(store.task(second)["state"], "ready")
            self.assertEqual(self.checks(store, attempt), ["exit 0", "exit 0"])
            print("indeterminate folder comparison still ran the approved check before accepting")

    def test_changed_approved_test_blocks_the_recheck(self):
        with self.finished("sh check_test.sh", files={"check_test.sh": "grep -qx GOOD note.txt"}) as (
                box, store, _, first, second, attempt):
            (box.workspace / "check_test.sh").write_text("touch untrusted-check-ran\n")
            with self.assertRaisesRegex(Refused, "a test file the check uses was changed"):
                store.accept(first, attempt, by="supervisor")
            self.assertEqual(store.task(second)["state"], "pending")
            self.assertEqual(store.newest_check(attempt)["recheck"], "yes")
            self.assertFalse((box.workspace / "untrusted-check-ran").exists())
            print("changed approved test was recorded as tampered and did not run")

    def test_screen_accept_rechecks_in_a_worker_and_uses_the_failed_check_path(self):
        check = ("if grep -qx BAD note.txt; then touch ../checking; "
                 "while ! test -f ../release; do sleep .05; done; fi; grep -qx GOOD note.txt")
        with self.finished(check) as (box, store, job, first, second, attempt):
            (box.workspace / "note.txt").write_text("BAD\n")
            store.set_advice(attempt, {"verdict": "accept", "reason": "ready", "note": ""})

            async def scenario(pilot, app):
                await until(pilot, lambda: (box.dir / "checking").exists(), timeout=10)
                try:
                    with closing(sqlite3.connect(box.db_path, timeout=.1)) as writer:
                        writer.execute("BEGIN IMMEDIATE")
                        writer.rollback()
                    await asyncio.wait_for(pilot.press("z"), timeout=2)
                    self.assertIn("z", app.composer.text)
                    self.assertEqual(app.jobs.task(second)["state"], "pending")
                finally:
                    (box.dir / "release").touch()
                await until(pilot, lambda: app.jobs.blocked_accepts(job) == 1, timeout=10)
                self.assertEqual(app.jobs.reviews(first)[0]["decision"], "reject")
                self.assertEqual(self.checks(app.jobs, attempt), ["exit 0", "exit 1"])
                print("during re-check: second SQLite writer and terminal key worked; failed check sent back")

            run(box, scenario, size=(146, 32))

    def test_files_changed_while_successful_recheck_was_running_block_acceptance(self):
        check = ("grep -qx GOOD note.txt || exit; if test -f again; then touch ../checking; "
                 "while ! test -f ../release; do sleep .05; done; fi")
        with self.finished(check) as (box, store, _, first, second, attempt):
            (box.workspace / "again").touch()

            async def exercise():
                reviewing = asyncio.create_task(store.accept_async(first, attempt, by="supervisor"))
                try:
                    while not (box.dir / "checking").exists():
                        if reviewing.done():
                            await reviewing
                        await asyncio.sleep(.02)
                    (box.workspace / "note.txt").write_text("BAD\n")
                finally:
                    (box.dir / "release").touch()
                with self.assertRaisesRegex(Refused, "the files changed during the re-check"):
                    await reviewing

            asyncio.run(asyncio.wait_for(exercise(), timeout=8))
            self.assertEqual(store.task(second)["state"], "pending")
            self.assertIn("\nexit 0", store.newest_check(attempt)["summary"])
            print("file changed during successful re-check: acceptance refused")


def job_dev(db, *args):
    return [sys.executable, str(ROOT / "tools" / "job_dev.py"), "--db", str(db), *args]


@contextmanager
def active_worker(box):
    args = job_dev(box.db_path, "run", "1")
    with subprocess.Popen(args, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True) as process:
        try:
            deadline = time.monotonic() + 8
            while time.monotonic() < deadline and process.poll() is None:
                turn = box.db.execute("SELECT id FROM turns WHERE outcome='running'").fetchone()
                if turn:
                    yield process, turn[0]
                    return
                time.sleep(.02)
            raise AssertionError("stand-in worker did not open a running turn")
        finally:
            if process.poll() is None:
                process.kill()
            process.communicate(timeout=10)


class WorkerRecovery(unittest.TestCase):
    def test_bad_state_path_refuses_without_recording_or_starting_work(self):
        for kind in ("read-only directory", "regular file"):
            with self.subTest(kind=kind), Sandbox() as box:
                store, _ = approved(box.db, box.workspace, [{"agent": "claude", "description": "write note"}])
                broken = box.dir / "bad-state"
                if kind == "read-only directory":
                    broken.mkdir(mode=0o500)
                else:
                    broken.touch()
                before = list(box.db.execute("SELECT * FROM job_events"))
                result = subprocess.run(job_dev(box.db_path, "run", "1"), text=True, capture_output=True,
                                        env={**os.environ, "XFRAME_STATE_DIR": str(broken)}, timeout=10)
                print(f"{kind}: {result.stderr.strip().splitlines()[-1]}")
                self.assertEqual(result.returncode, 1)
                self.assertIn("Refused: Cannot create the job folder lock", result.stderr)
                self.assertNotIn("Traceback", result.stderr)
                self.assertEqual(store.attempts(1), [])
                self.assertEqual(store.task(1)["state"], "ready")
                self.assertEqual(list(box.db.execute("SELECT * FROM job_events")), before)
                self.assertIsNone(box.db.execute("SELECT id FROM turns").fetchone())
                self.assertEqual(box.turn_calls(), [])
    def test_only_one_database_can_start_a_try_in_the_resolved_folder(self):
        with Sandbox(FAKE_DELAY=".5") as box:
            task = {"agent": "claude", "description": "write note"}
            approved(box.db, box.workspace, [task])
            alias = box.dir / "alias"
            alias.symlink_to(box.workspace, target_is_directory=True)
            other = box.dir / "other.db"
            with closing(sqlite3.connect(other)) as db:
                store, _ = approved(db, alias, [task])
                with active_worker(box) as (first, _):
                    self.assertTrue(jobs_here(box.db, box.workspace)[0]["running"])
                    result = subprocess.run(job_dev(other, "run", "1"), text=True, capture_output=True,
                                            env={**os.environ, "FAKE_DELAY": ".002"}, timeout=10)
                    attempts = store.attempts(1)
                    print(f"collision: second exit {result.returncode}, second attempts {len(attempts)}, "
                          f"{result.stderr.strip()}")
                    self.assertIn("Another task is running in this folder", result.stderr)
                    self.assertEqual(attempts, [])
                    first.kill()
                    first.wait(timeout=5)
                result = subprocess.run(job_dev(other, "run", "1"), text=True, capture_output=True,
                                        env={**os.environ, "FAKE_DELAY": ".002"}, timeout=10)
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertEqual(store.attempts(1)[0]["outcome"], "ended")
                print("after SIGKILL: the second database ran its worker")
            result = subprocess.run(job_dev(box.db_path, "show", "1"), text=True, capture_output=True, timeout=10)
            self.assertEqual(result.returncode, 0, result.stderr)
            store = Store(box.db)
            store.again(1, by="owner")
            result = subprocess.run(job_dev(box.db_path, "run", "1"), text=True, capture_output=True,
                                    env={**os.environ, "FAKE_DELAY": ".002"}, timeout=10)
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertEqual(store.newest_attempt(1)["outcome"], "ended")
            print("after a normal exit: the first database ran again in the same folder")

    def test_sigkill_recovery_closes_linked_turn(self):
        with Sandbox(FAKE_DELAY=".5") as box:
            store, _ = approved(box.db, box.workspace, [{"agent": "claude", "description": "write note"}])
            with active_worker(box) as (_, turn_id):
                pass
            result = subprocess.run(job_dev(box.db_path, "recover"), text=True, capture_output=True, timeout=10)
            self.assertEqual(result.returncode, 0, result.stderr)
            attempt = store.attempt(1)
            turn = box.db.execute("SELECT outcome, finished FROM turns WHERE id=?", (turn_id,)).fetchone()
            print(f"recovery: try {attempt['outcome']}, linked turn {attempt['turn_id']}, "
                  f"turn {turn['outcome']}, finish {'set' if turn['finished'] else 'missing'}")
            self.assertEqual(attempt["outcome"], "interrupted")
            self.assertEqual(attempt["turn_id"], turn_id)
            self.assertEqual(turn["outcome"], "interrupted")
            self.assertGreaterEqual(turn["finished"], attempt["started"])


CRASH_MARKER = "This turn never finished: XFRAME stopped while it ran."


def recovery_window(mode, db, folder, conversation="", native_id=""):
    """Run a window with the normal app startup in a separate xframe process."""
    from pathlib import Path
    from ui.app import XframeApp

    async def open_window():
        folder_path = Path(folder)
        with closing(sqlite3.connect(db)) as connection:
            connection.row_factory = sqlite3.Row
            app = XframeApp(connection, folder_path)
            async with app.run_test(size=(146, 40)) as pilot:
                await until(pilot, lambda: app.jobs is not None)
                if mode == "observe":
                    await until(pilot, lambda: app.panel_job == 1)
                    await pilot.pause(.5)
                    print(plain_screen(app))
                    return
                if mode == "reopen":
                    if conversation.startswith("job:"):
                        # Job chats are hidden from /sessions. Open their saved transcript directly.
                        await app.clear_transcript()
                        await app.replay(conversation)
                    else:
                        app.composer.set_value("/sessions")
                        await pilot.press("enter")
                        await pilot.press(*native_id[:8], "enter")
                        await until(pilot, lambda: app.thread.id == conversation)
                    await pilot.pause(.2)
                    print(plain_screen(app))
                    return
                await app.job_next(1)
                if mode == "chat and worker":
                    await app.start_turn("[fake:gate] first chat", "codex")
                    await until(pilot, lambda: (folder_path.parent / "next").exists(), timeout=30)
                    await until(pilot, lambda: app.job_run is None and not app.running)
                    await app.job_next(1)
                    await app.start_turn("[fake:gate] second chat", "codex")
                await asyncio.Event().wait()

    if mode == "legacy advice":
        with mock.patch("ui.team.hold_record_lock", return_value=nullcontext()):   # an older window: no advice lock
            asyncio.run(open_window())
    else:
        asyncio.run(open_window())


class WindowRecovery(unittest.TestCase):
    def window(self, box, mode, *args):
        return [sys.executable, "-c",
                "import sys; from test_phase2_closeout import recovery_window; recovery_window(*sys.argv[1:])",
                mode, str(box.db_path), str(box.workspace), *args]

    @contextmanager
    def owner(self, box, mode):
        with subprocess.Popen(self.window(box, mode), stdout=subprocess.PIPE,
                              stderr=subprocess.STDOUT, text=True) as process:
            try:
                yield process
            finally:
                if process.poll() is None:
                    process.kill()
                output, _ = process.communicate(timeout=10)
                if process.returncode != -9:
                    self.fail(f"Owner window stopped early: {output}")

    def observe(self, box):
        return self.read_window(box, "observe")

    def read_window(self, box, mode, *args, state_dir=None):
        env = dict(os.environ)
        if state_dir is not None:
            env["XFRAME_STATE_DIR"] = str(state_dir)
        result = subprocess.run(self.window(box, mode, *args), env=env, text=True, capture_output=True, timeout=15)
        self.assertEqual(result.returncode, 0, result.stderr)
        return result.stdout

    def turns(self, box, outcome=None):
        return [tuple(row) for row in box.db.execute("SELECT id, agent, outcome, finished FROM turns ORDER BY id")
                if outcome is None or row["outcome"] == outcome]

    def wait_for(self, check):
        deadline = time.monotonic() + 12
        while time.monotonic() < deadline:
            result = check()
            if result:
                return result
            time.sleep(.05)
        self.fail("The window did not reach the expected state")

    def test_other_window_leaves_live_chat_and_worker_then_recovers_both_after_sigkill(self):
        with Sandbox() as box:
            gate = box.dir / "gate"
            os.environ["FAKE_GATE"] = str(gate)
            store, _ = approved(box.db, box.workspace, [
                {"agent": "claude", "description": "[fake:gate] first job task"},
                {"agent": "claude", "description": "[fake:gate] second job task", "after": [0]},
            ])
            with self.owner(box, "chat and worker"):
                self.wait_for(lambda: len(self.turns(box, "running")) == 2)
                self.observe(box)
                self.assertCountEqual([row[1] for row in self.turns(box, "running")], ["codex", "claude"])
                self.assertEqual(store.attempt(1)["outcome"], "running")
                gate.touch()
                self.wait_for(lambda: len(self.turns(box, "completed")) == 2 and store.attempt(1)["outcome"] == "ended")
                print("window 2: both live turns stayed running and then finished normally")
                store.accept(1, 1, by="owner")
                gate.unlink()
                (box.dir / "next").touch()
                self.wait_for(lambda: len(self.turns(box, "running")) == 2)
                second_pair = self.turns(box, "running")
            self.observe(box)
            recovered = [row for row in self.turns(box) if row[0] in {turn[0] for turn in second_pair}]
            print(f"window 3 after SIGKILL: {[(r[1], r[2], r[3] is not None) for r in recovered]}")
            self.assertEqual([row[2] for row in recovered], ["interrupted", "interrupted"])
            self.assertTrue(all(row[3] for row in recovered))
            self.assertEqual(store.attempt(2)["outcome"], "interrupted")
            self.assertEqual(len(self.turns(box, "completed")), 2)

    def test_other_window_leaves_live_advice_then_recovers_it_and_shows_who_is_needed(self):
        for mode in ("advice", "legacy advice"):
            with self.subTest(mode=mode):
                self.check_advice_recovery(mode)

    def check_advice_recovery(self, mode):
        script = {"write note": {"report": "yes,yes,yes"}}
        with Sandbox(FAKE_JOB_SCRIPT=json.dumps(script), FAKE_ADVICE="wait") as box:
            store, _ = approved(box.db, box.workspace, [
                {"agent": "claude", "description": "write note", "check": "true"},
            ], team={"supervisor": ["codex", ""], "workers": "all"})
            with self.owner(box, mode):
                self.wait_for(lambda: self.turns(box, "running")
                              and self.turns(box, "running")[0][1] == "codex")
                self.observe(box)
                self.assertEqual(json.loads(store.attempt(1)["advice"]), {"asking": True})
                self.assertEqual(len(self.turns(box, "running")), 1)
            screen = self.observe(box)
            advice = json.loads(store.attempt(1)["advice"])
            turn = next(row for row in self.turns(box) if row[1] == "codex")
            print(f"{mode} after SIGKILL: {turn[2]}, finish {'set' if turn[3] else 'missing'}, {advice}")
            print(next(line.strip() for line in screen.splitlines() if line.strip().startswith("jobs ")))
            self.assertEqual(turn[2], "interrupted")
            self.assertIsNotNone(turn[3])
            self.assertEqual(advice, {"none": "xframe was closed before it came", "tokens": None})
            self.assertIn("1 needs you", screen)
            self.assertIn("waits for you", screen)

    @contextmanager
    def live_turns(self, mode):
        scripts = json.dumps({"write note": {"report": "yes,yes,yes"}})
        advice = mode.endswith("advice")
        with Sandbox(FAKE_JOB_SCRIPT=scripts, FAKE_ADVICE="wait") as box:
            os.environ["FAKE_GATE"] = str(box.dir / "gate")
            if advice:
                approved(box.db, box.workspace, [{"agent": "claude", "description": "write note", "check": "true"}],
                         team={"supervisor": ["codex", ""], "workers": "all"})
            else:
                approved(box.db, box.workspace, [{"agent": "claude", "description": "[fake:gate] job task"}])
            with self.owner(box, mode) as process:
                def recorded():
                    rows = box.db.execute(
                        "SELECT t.id, t.agent, t.conversation, t.native_id FROM turns t "
                        "JOIN turn_events e ON e.turn_id=t.id AND e.kind='user' "
                        "WHERE t.outcome='running' ORDER BY t.id").fetchall()
                    if {row["agent"] for row in rows} == ({"codex"} if advice else {"claude", "codex"}):
                        return rows
                yield box, process, self.wait_for(recorded)

    def test_reopening_a_cut_off_turn_shows_the_crash_marker(self):
        for mode in ("chat and worker", "advice"):
            with self.live_turns(mode) as (box, process, turns):
                process.kill()
                process.wait(timeout=5)
                for turn in turns:
                    with self.subTest(mode=mode, agent=turn["agent"]):
                        screen = self.read_window(box, "reopen", turn["conversation"], turn["native_id"])
                        row = box.db.execute("SELECT outcome, finished FROM turns WHERE id=?", (turn["id"],)).fetchone()
                        marker = next((line.strip() for line in screen.splitlines() if CRASH_MARKER in line), "missing")
                        print(f"{mode} / {turn['agent']}: {row['outcome']}, finish "
                              f"{'set' if row['finished'] else 'missing'}, marker: {marker}")
                        self.assertEqual(row["outcome"], "interrupted")
                        self.assertIsNotNone(row["finished"])
                        self.assertIn(CRASH_MARKER, screen, f"{mode} / {turn['agent']}: saved chat has no crash marker")
        with Sandbox() as box:
            os.environ["FAKE_GATE"] = str(box.dir / "gate")

            async def stop(pilot, app):
                await app.start_turn("[fake:gate] stop with Esc", "claude")
                await until(pilot, lambda: app.panes["claude"].ws.turn and app.panes["claude"].ws.turn.sent)
                await pilot.press("escape")
                await until(pilot, lambda: app.turns_finished > 0)
                return app.thread.id, app.panes["claude"].ws.session

            conversation, native_id = run(box, stop)
            screen = self.read_window(box, "reopen", conversation, native_id)
            self.assertNotIn(CRASH_MARKER, screen)
            self.assertRegex(screen, r"Claude Code[^\n]*interrupted [0-9]")
            print("Esc: reopened chat showed Claude Code's interrupted end line without the crash marker")

    def test_recovery_with_a_different_state_directory_leaves_live_turns_running(self):
        for mode in ("chat and worker", "advice", "legacy advice"):
            with self.subTest(mode=mode), self.live_turns(mode) as (box, process, turns):
                for turn in turns:
                    screen = self.read_window(box, "reopen", turn["conversation"], turn["native_id"],
                                              state_dir=box.dir / "other-state")
                    row = box.db.execute("SELECT outcome, finished FROM turns WHERE id=?", (turn["id"],)).fetchone()
                    print(f"other state / {mode} / {turn['agent']}: {row['outcome']}, finish "
                          f"{'set' if row['finished'] else 'missing'}")
                    with self.subTest(agent=turn["agent"]):
                        self.assertEqual(tuple(row), ("running", None))
                        self.assertNotIn(CRASH_MARKER, screen)
                attempt = Store(box.db).attempt(1)
                if mode.endswith("advice"):
                    self.assertEqual(json.loads(attempt["advice"]), {"asking": True})
                else:
                    self.assertEqual(attempt["outcome"], "running")
                    process.kill()
                    process.wait(timeout=5)
                    chat = next(turn for turn in turns if turn["agent"] == "codex")
                    locks = box.db_path.with_name(box.db_path.name + ".locks")
                    (locks / chat["native_id"]).unlink()
                    screen = self.read_window(box, "reopen", chat["conversation"], chat["native_id"])
                    row = box.db.execute("SELECT outcome, finished FROM turns WHERE id=?", (chat["id"],)).fetchone()
                    self.assertEqual(tuple(row), ("running", None))
                    self.assertNotIn(CRASH_MARKER, screen)
                    print("missing database lock after SIGKILL: chat stayed running, finish missing")


@unittest.skipUnless(shutil.which("tmux"), "tmux is not installed")
class WelcomeInTmux(unittest.TestCase):
    def test_approved_job_with_no_running_try_says_waiting(self):
        with Sandbox() as box:
            approved(box.db, box.workspace, [{"agent": "claude", "description": "write note"}])
            command = shlex.join([sys.executable, str(ROOT / "cli.py"), "--db", str(box.db_path)])
            for width, height in ((146, 32), (80, 24)):
                with self.subTest(size=(width, height)):
                    # Pin the environment inside the pane as well as at server launch.
                    env = {key: value for key, value in os.environ.items()
                           if key.startswith(("FAKE_", "XFRAME_")) or key in (
                               "PATH", "PYTHONPATH", "CODEX_HOME", "CLAUDE_CONFIG_DIR", "PYTHONDONTWRITEBYTECODE")}
                    env["HOME"] = str(box.dir)
                    pane = "exec env -i TERM=\"$TERM\" LANG=C.UTF-8 " + shlex.join(
                        [f"{key}={value}" for key, value in env.items()]) + " " + command
                    tmux = ["tmux", "-S", str(box.dir / "tmux"), "-f", "/dev/null"]
                    subprocess.run([*tmux, "new-session", "-d", "-x", str(width), "-y", str(height),
                                    "-c", str(box.workspace), pane], check=True, timeout=10)
                    try:
                        deadline = time.monotonic() + 10
                        rows = []
                        while time.monotonic() < deadline:
                            screen = subprocess.check_output([*tmux, "capture-pane", "-p"], text=True, timeout=5)
                            rows = [line.strip() for line in screen.splitlines() if line.strip().startswith("jobs ")]
                            if rows:
                                break
                            time.sleep(.05)
                        self.assertEqual(len(rows), 1, screen)
                        print(f"{width}x{height}: {rows[0]}")
                        self.assertIn("0 working", rows[0])
                        self.assertIn("1 waiting", rows[0])
                        self.assertIn("alt+t", rows[0])
                    finally:
                        subprocess.run([*tmux, "kill-server"], check=False, capture_output=True, timeout=5)
