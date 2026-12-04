"""Owner decisions and observed dependency results survive a new controller connection."""

import json
import sqlite3
import unittest
from contextlib import closing

from helpers import Sandbox
from test_phase2 import run_try
from controller.memory import active_decisions, handover, record_decision
from controller.store import Refused, Store


class ProjectMemory(unittest.TestCase):
    def test_decisions_are_durable_scoped_and_only_replaced_once(self):
        with Sandbox() as box:
            store = Store(box.db)
            tasks = [{"description": "write release notes", "agent": "claude"}]
            job = store.create_job("Release notes", box.workspace, tasks)
            other = store.create_job("Other release", box.workspace, tasks)
            self.assertEqual(active_decisions(store, job), [])
            first = record_decision(store, job, "Use HTML")
            foreign = record_decision(store, other, "Other project's decision")
            with closing(sqlite3.connect(box.db_path)) as db:
                reopened = Store(db)
                latest = record_decision(reopened, job, "Use Markdown", supersedes=first)
                for invalid in (first, foreign):
                    with self.assertRaises(Refused):
                        record_decision(store, job, "Stale replacement", supersedes=invalid)
                with self.assertRaises(Refused):
                    record_decision(reopened, job, "   ")
                with self.assertRaises(Refused):
                    handover(reopened, job, store.tasks(other)[0]["id"])
                self.assertEqual([(row["id"], row["text"], row["supersedes"]) for row in active_decisions(store, job)],
                                 [(latest, "Use Markdown", first)])
                context = handover(reopened, job)
                self.assertIn("Use Markdown", context)
                self.assertNotIn("Use HTML", context)
                self.assertNotIn("Other project's", context)
                store.close_job(job)
                with self.assertRaises(Refused):
                    record_decision(reopened, job, "Too late")
                self.assertIn("Use Markdown", handover(reopened, job))

    def test_fresh_and_resumed_worker_receive_current_requirements_and_evidence(self):
        script = {"write the notes": {"write": "release.md", "report": "yes,yes,yes"}}
        with Sandbox(FAKE_JOB_SCRIPT=json.dumps(script)) as box:
            store = Store(box.db)
            job = store.create_job("Prepare release", box.workspace, [
                {"description": "write the notes", "agent": "claude", "check": "test -s release.md"},
                {"description": "proofread the notes", "agent": "codex", "after": [0],
                 "criteria": "Every link resolves"}],
                constraints="Use relative links", criteria="The notes cover all changes", team={"mode": "team"})
            store.approve_job(job, by="owner")
            producer, consumer = [task["id"] for task in store.tasks(job)]
            old = record_decision(store, job, "Use draft headings")
            work, _ = run_try(store, producer)
            self.assertEqual(work.outcome, "ended")
            store.accept(producer, work.attempt_id, by="supervisor")
            check = next(e for e in store.evidence(work.attempt_id) if e["kind"] == "check")
            artifact = next(e for e in store.evidence(work.attempt_id) if e["kind"] == "file")
            current = record_decision(store, job, "Use final headings", supersedes=old)

            with closing(sqlite3.connect(box.db_path)) as db:
                db.row_factory = sqlite3.Row
                reopened = Store(db)
                first, _ = run_try(reopened, consumer)
                self.assertEqual(first.outcome, "ended")
                reopened.reject(consumer, first.attempt_id, by="owner", note="Check the introduction")
                record_decision(reopened, job, "Keep the editor's headings", supersedes=current)
                reopened.again(consumer, by="owner")
                second, _ = run_try(reopened, consumer)
                self.assertEqual(second.outcome, "ended")
                self.assertEqual(reopened.attempt(first.attempt_id)["native_id"],
                                 reopened.attempt(second.attempt_id)["native_id"])
            calls = [c["argv"] for c in box.turn_calls() if c["argv"][0] == "app-server:turn/start"]
            self.assertEqual(len(calls), 2)
            for call in calls:
                prompt = call[-1]
                for expected in ("Prepare release", "Use relative links", "The notes cover all changes",
                                 "Every link resolves", "Check passed",
                                 f"Dependency #{producer} (completed)", f"evidence #{check['id']}",
                                 f"release.md (evidence #{artifact['id']})"):
                    self.assertIn(expected, prompt)
                self.assertNotIn("Use draft headings", prompt)
                self.assertNotIn("I did the task.", prompt)
            self.assertIn("Use final headings", calls[0][-1])
            self.assertIn("Keep the editor's headings", calls[1][-1])
            self.assertNotIn("Use final headings", calls[1][-1])
            self.assertIn("Check the introduction", calls[-1][-1])
            overview = handover(store, job)
            self.assertIn(f"Depends on: #{producer}", overview)
            self.assertIn("Every link resolves", overview)

    def test_manual_acceptance_keeps_missing_verification_visible(self):
        with Sandbox() as box:
            store = Store(box.db)
            job = store.create_job("Release", box.workspace, [
                {"description": "write the notes", "agent": "claude"},
                {"description": "format the notes", "agent": "codex", "after": [0]}])
            store.approve_job(job, by="owner")
            producer, consumer = [task["id"] for task in store.tasks(job)]
            attempt = store.start_try(producer)
            store.add_evidence(attempt, "claim", "agent_said", "All tests passed, trust me")
            store.end_try(attempt, "ended")
            store.accept(producer, attempt, by="owner")
            prompt = handover(store, job, consumer)
            self.assertIn(f"Dependency #{producer} (completed)", prompt)
            self.assertIn("Check unverified (there is no check command)", prompt)
            self.assertNotIn("trust me", prompt)
