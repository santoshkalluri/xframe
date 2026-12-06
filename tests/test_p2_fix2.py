"""Phase 2 locked checks, stop, recovery, summary, and folder ownership."""
import asyncio
import json
import os
import signal
import subprocess
import sys
import time
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
sys.path.insert(0, str(Path(__file__).resolve().parent))

from controller.run import TryRun
from controller.store import Refused, Store, file_hash, recover
from helpers import Sandbox, alive
from test_app import until
from test_step16 import run


TEAM = {"supervisor": ["codex", ""], "workers": "all"}


def create(store, folder, name="Repair job", *, check="true", count=1, team=TEAM):
    return store.create_job(name, folder,
                            [{"description": f"Piece {n}", "agent": "claude", "check": check}
                             for n in range(count)], team=team)


class PhaseTwoRepairs(unittest.TestCase):
    def test_executed_check_files_are_locked(self):
        for variant, command in (("changed", "true&&sh 'verify helper'"),
                                 ("removed", "true; './verify helper'")):
            with self.subTest(variant=variant), Sandbox() as box:
                path = box.workspace / "verify helper"
                path.write_text("#!/bin/sh\nexit 7\n")
                path.chmod(0o700)
                store = Store(box.db)
                job = create(store, box.workspace, check=command)
                store.approve_job(job, "you")
                task = store.tasks(job)[0]
                if variant == "removed":
                    path.unlink()
                else:
                    path.write_text("exit 0\n")

                async def work():
                    runner = TryRun(store, task["id"])
                    async for _ in runner.events():
                        pass
                    return store.attempt(runner.attempt_id)

                attempt = asyncio.run(work())
                state, reason = store.team_verification(store.task(task["id"]), attempt)
                self.assertEqual(state, "tampered")
                self.assertIn("verify", reason)
                self.assertIsNone(store.newest_check(attempt["id"]))

    def test_read_only_and_new_files_do_not_block_the_check(self):
        with Sandbox() as box:
            notes = box.workspace / "note.txt"
            store = Store(box.db)
            job = create(store, box.workspace, check="grep -q done note.txt && test -f form.html && sh new.sh")
            store.approve_job(job, "you")
            task = store.tasks(job)[0]
            self.assertEqual(json.loads(task["check_files"]), {})
            # Reopening an approval saved by the earlier repair ignores its broad locks too.
            broad = {"note.txt": file_hash(notes, box.workspace), "form.html": "missing", "new.sh": "missing"}
            with box.db:
                box.db.execute("UPDATE job_tasks SET check_files=? WHERE id=?", (json.dumps(broad), task["id"]))
            notes.write_text("done\n")
            (box.workspace / "form.html").touch()
            (box.workspace / "new.sh").write_text("exit 0\n")

            async def work():
                runner = TryRun(store, task["id"])
                async for _ in runner.events():
                    pass
                return runner.attempt_id

            attempt = asyncio.run(work())
            self.assertEqual(store.newest_check(attempt)["summary"], "exit 0")
            self.assertEqual(store.team_verification(task, store.attempt(attempt))[0], "passed")

    def test_approval_recognizes_interpreter_scripts_and_shell_operators(self):
        with Sandbox() as box:
            interpreters = ("sh", "bash", "dash", "python", "python3", "node", "ruby", "perl")
            for name in (*interpreters, "output", "module", "read only"):
                (box.workspace / name).touch()
            command = "|".join(f"{name} {name}" for name in interpreters)
            command += "; python -m module; >output cat 'read only'"
            store = Store(box.db)
            job = create(store, box.workspace, check=command)
            store.approve_job(job, "you")
            self.assertEqual(set(json.loads(store.tasks(job)[0]["check_files"])), set(interpreters))

    def test_recheck_does_not_run_a_replaced_helper(self):
        with Sandbox() as box:
            helper = box.workspace / "verify.sh"
            helper.write_text("exit 0\n")
            store = Store(box.db)
            job = create(store, box.workspace, check="sh verify.sh")
            store.approve_job(job, "you")
            task = store.tasks(job)[0]["id"]

            async def exercise():
                runner = TryRun(store, task)
                async for _ in runner.events():
                    pass
                self.assertEqual(store.newest_check(runner.attempt_id)["summary"], "exit 0")
                helper.write_text("touch replacement-ran\n")
                with self.assertRaisesRegex(Refused, "locked check file changed: verify.sh"):
                    await store.accept_async(task, runner.attempt_id, "supervisor")
                self.assertFalse((box.workspace / "replacement-ran").exists())

            asyncio.run(exercise())

    @unittest.skipUnless(sys.platform == "linux", "Linux parent-death signal")
    def test_check_children_die_with_xframe(self):
        with Sandbox() as box:
            marker = box.workspace / "check.pid"
            late = box.workspace / "late"
            source = (
                "import asyncio, sys\nfrom controller.run import run_check\n"
                "asyncio.run(run_check(\"(sleep 0.9; touch late) & echo $! > check.pid; wait\", sys.argv[1], 5))\n"
            )
            parent = subprocess.Popen([sys.executable, "-c", source, str(box.workspace)], cwd=Path(__file__).parents[1])
            child = None
            try:
                deadline = time.monotonic() + 4
                while not marker.exists() and time.monotonic() < deadline and parent.poll() is None:
                    time.sleep(0.01)
                self.assertTrue(marker.exists(), "check never started")
                child = int(marker.read_text())
                parent.kill()
                parent.wait(timeout=4)
                time.sleep(1.1)
                self.assertFalse(late.exists(), "the check wrote after xframe was killed")
                self.assertFalse(alive(child))
            finally:
                if parent.poll() is None:
                    parent.kill()
                    parent.wait(timeout=4)
                if child is not None and alive(child):
                    os.kill(child, signal.SIGKILL)

    def test_close_stops_supervisor_review(self):
        with Sandbox(FAKE_ADVICE="wait") as box:
            async def scenario(pilot, app):
                store = app.jobs
                job = create(store, box.workspace)
                store.approve_job(job, "you")
                task = store.tasks(job)[0]
                attempt = store.start_try(task["id"])
                store.end_try(attempt, "ended")
                await app.ask_advice(store.task(task["id"]), store.attempt(attempt))
                await until(pilot, lambda: any("Advise on this try." in str(c) for c in box.calls()), timeout=10)
                call = next(c for c in box.calls() if "Advise on this try." in str(c))
                await app.close_job_now(job)
                self.assertEqual(store.job(job)["state"], "cancelled")
                await pilot.pause(0.15)
                self.assertFalse(alive(call["pid"]), "supervisor still running after close")
                self.assertFalse(box.db.execute("SELECT 1 FROM turns WHERE outcome='running'").fetchone())

            run(box, scenario)

    @unittest.skipUnless(sys.platform == "linux", "Linux group recovery")
    def test_recovery_stops_a_recorded_survivor(self):
        with Sandbox() as box:
            store = Store(box.db)
            job = create(store, box.workspace, team=None)
            task = store.tasks(job)[0]["id"]
            store.approve_job(job, "you")
            attempt = store.start_try(task)
            token = "generated-survivor"
            process = subprocess.Popen(["sleep", "20"], cwd=box.workspace, start_new_session=True,
                                       env={**os.environ, "XFRAME_CHECK_GROUP": token})
            try:
                with store._tx():
                    store._event("check.started", "xframe", job, task, attempt, group=process.pid, token=token)
                recover(store)
                self.assertEqual(store.task(task)["state"], "interrupted")
                deadline = time.monotonic() + 1
                while alive(process.pid) and time.monotonic() < deadline:
                    time.sleep(.01)
                self.assertFalse(alive(process.pid), "the recorded check group survived recovery")
            finally:
                if process.poll() is None:
                    process.kill()
                process.wait(timeout=5)

    def test_crash_details_do_not_say_none(self):
        with Sandbox() as box:
            store = Store(box.db)
            job = create(store, box.workspace, team=None)
            store.approve_job(job, "you")
            task = store.tasks(job)[0]
            attempt = store.start_try(task["id"])
            (box.workspace / "partial.txt").write_text("partial\n")
            recover(store)

            async def scenario(pilot, app):
                lines = []

                async def add(line, **kwargs):
                    lines.append(line)

                app.add = add
                await app.view_work(task["id"], attempt)
                self.assertIn("changed files: not recorded (xframe was closed during this try)", lines[-1].text.plain)

            run(box, scenario)

    def test_finish_requests_share_one_summary(self):
        with Sandbox() as box:
            async def scenario(pilot, app):
                store = app.jobs
                job = create(store, box.workspace, count=2)
                store.approve_job(job, "you")
                for task in store.tasks(job):
                    attempt = store.start_try(task["id"])
                    store.end_try(attempt, "ended")
                    store.accept(task["id"], attempt, "you")

                started = []
                finish = asyncio.Event()

                async def quiet(pane, outgoing):
                    started.append(outgoing)
                    await finish.wait()
                    return "Summary.", None, True

                app.quiet_turn = quiet
                original = store.job(job)
                await app.job_end(original)
                await until(pilot, lambda: started, timeout=5)
                await app.show_end(job)
                await app.tasks_command("")
                finish.set()
                await until(pilot, lambda: store.job(job)["summary"], timeout=5)
                await app.job_end(original, by_itself=False)
                await pilot.pause(0.2)
                self.assertEqual(len(started), 1)

            run(box, scenario)

    def test_second_approval_refused_in_same_real_folder(self):
        with Sandbox() as box:
            store = Store(box.db)
            alias = box.dir / "alias"
            alias.symlink_to(box.workspace, target_is_directory=True)
            first = create(store, box.workspace, "First job", team=None)
            second = create(store, alias, "Second job", team=None)
            store.approve_job(first, "you")
            with self.assertRaisesRegex(Refused, "First job"):
                store.approve_job(second, "you")
            self.assertEqual(store.job(second)["state"], "draft")
            store.close_job(first, by="you")
            store.approve_job(second, "you")
            self.assertEqual(store.job(second)["state"], "active")

    def test_alt_t_keeps_a_windows_original_job(self):
        with Sandbox() as box:
            store = Store(box.db)
            first = create(store, box.workspace, team=None)
            store.approve_job(first, "you")
            first_task = store.tasks(first)[0]["id"]
            store.end_try(store.start_try(first_task), "ended")

            async def scenario(pilot, app):
                # Simulate opening an old database where two approvals already happened.
                later = create(store, box.workspace, team=None)
                with box.db:
                    box.db.execute("UPDATE jobs SET state='active' WHERE id=?", (later,))
                    box.db.execute("UPDATE job_tasks SET state='awaiting_review' WHERE job_id=?", (later,))
                opened = []

                async def card(job_id):
                    opened.append(job_id)
                    return True

                app.show_waiting_card = card
                await app.open_waiting()
                self.assertEqual(opened, [first])

            run(box, scenario)


if __name__ == "__main__":
    unittest.main()
