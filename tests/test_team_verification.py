"""A supervisor's accept must have evidence for this task on this attempt."""
import asyncio
import unittest

from helpers import Sandbox
from controller.store import Refused, Store, evidence_integrity
from controller.run import TryRun


class TeamVerification(unittest.TestCase):
    def test_changed_and_legacy_check_records_stay_visible_and_need_owner_review(self):
        with Sandbox() as box:
            store = Store(box.db)
            job = store.create_job("status page", box.workspace,
                                   [{"description": "print status", "agent": "codex", "check": "echo ready"}])
            store.approve_job(job, by="you")
            task = store.tasks(job)[0]
            attempt = store.start_try(task["id"])
            record = store.add_evidence(attempt, "check", "xframe_saw", "exit 0\nready", location="echo ready")
            store.end_try(attempt, "ended", tampered=[])
            self.assertEqual(evidence_integrity(store.evidence_record(job, record)), "matches")
            status, reason = store.team_verification(task, store.attempt(attempt))
            self.assertEqual(status, "unverified")
            self.assertIn("could not tell whether the files changed", reason)
            for sql, reason in (("summary='exit 0'", "mismatch"), ("record_digest=NULL", "no stored digest")):
                box.db.execute(f"UPDATE evidence SET {sql} WHERE id=?", (record,))
                with self.assertRaisesRegex(Refused, reason):
                    store.accept(task["id"], attempt, by="supervisor")
                self.assertEqual(store.evidence_record(job, record)["location"], "echo ready")

    def test_worker_token_limit_stops_before_start_and_preserves_completed_work(self):
        with Sandbox() as box:
            store = Store(box.db)
            job = store.create_job("release", box.workspace, [
                {"description": "write notes", "agent": "claude"}, {"description": "format notes", "agent": "codex"}])
            store.approve_job(job, by="you")
            first, next_task = store.tasks(job)
            store.set_worker_limit(job, 50)
            attempt = store.start_try(first["id"])
            store.end_try(attempt, "ended", tokens=50)
            store.accept(first["id"], attempt, by="you")
            restarted = Store(box.db)
            with self.assertRaisesRegex(Refused, "50 tokens recorded"):
                restarted.start_try(next_task["id"])
            restarted.set_advice(attempt, {"verdict": "accept"})
            restarted.set_worker_limit(job, 100)
            with self.assertRaisesRegex(Refused, "missing"):
                restarted.start_try(next_task["id"])
            self.assertEqual(store.attempts(next_task["id"]), [])
            self.assertEqual(store.task(first["id"])["state"], "completed")
            restarted.set_worker_limit(job, 0)
            self.assertTrue(restarted.start_try(next_task["id"]))

    def test_stop_during_verification_interrupts_the_attempt_and_its_check(self):
        with Sandbox() as box:
            store = Store(box.db)
            job = store.create_job("demo", box.workspace, [{"description": "write", "agent": "claude",
                                   "check": "touch checking; sleep 2; touch ran-to-end"}],
                                   team={"supervisor": ["codex", ""], "workers": "all"})
            store.approve_job(job, by="you")
            runner = TryRun(store, store.tasks(job)[0]["id"])
            async def work():
                async for _ in runner.events():
                    pass
            async def exercise():
                running = asyncio.create_task(work())
                while not (box.workspace / "checking").exists():
                    if running.done():
                        await running
                        self.fail("the check did not start")
                    await asyncio.sleep(.01)
                runner.stop()
                await running
            asyncio.run(asyncio.wait_for(exercise(), 10))
            self.assertEqual(runner.outcome, "interrupted")
            self.assertFalse((box.workspace / "ran-to-end").exists())

    def test_a_supervisor_cannot_unlock_a_dependency_with_unverified_work(self):
        for case in ("missing", "wrong command", "worker claim", "failed", "edited criteria", "tampered",
                     "worker incomplete"):
            with self.subTest(case=case), Sandbox() as box:
                store = Store(box.db)
                job = store.create_job("demo", box.workspace, [
                    {"description": "build", "agent": "codex", "check": "test -s output"},
                    {"description": "use it", "agent": "claude", "after": [0]},
                ], team={"supervisor": ["claude", ""], "workers": "all"})
                store.approve_job(job, by="you")
                task, dependent = store.tasks(job)
                a = store.start_try(task["id"])
                if case != "missing":
                    store.add_evidence(a, "check", "agent_said" if case == "worker claim" else "xframe_saw",
                                       "exit 1" if case == "failed" else "exit 0",
                                       location="true" if case == "wrong command" else task["check_command"])
                store.end_try(a, "ended", tampered=[{"file": "test_a.py"}] if case == "tampered" else [],
                              report={"done": "no" if case == "worker incomplete" else "yes"})
                if case == "edited criteria":
                    store.change_task(task["id"], criteria="also produce a PDF")
                with self.assertRaises(Refused):
                    store.accept(task["id"], a, by="supervisor")
                self.assertEqual(store.task(dependent["id"])["state"], "pending")
                self.assertEqual(store.reviews(task["id"]), [])
                store.accept(task["id"], a, by="you")
                self.assertEqual(store.accepted_by(task["id"]), "you")
