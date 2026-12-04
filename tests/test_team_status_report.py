"""The team report from a reopened database, independent of the supervisor's words."""
import asyncio
import sqlite3
import unittest
from contextlib import closing
from types import SimpleNamespace

from helpers import Sandbox
from controller.run import check_folder, workspace_fingerprint
from controller.store import Store, open_store
from ui.jobs import Jobs
from ui.team import Team


class Report(Team, Jobs):
    job_run = None

    def __init__(self, db):
        self.jobs = open_store(db)
        self.ws = SimpleNamespace(db=db)
        self.said = []

    async def add(self, widget):
        self.said.append(widget.text.plain)

    def refresh_panel(self):
        pass

    def job_lines_update(self):
        pass

    async def close_supervisor(self, job):
        pass


class TeamStatusReport(unittest.TestCase):
    def test_mixed_job_from_a_fresh_connection(self):
        with Sandbox() as box:
            store = Store(box.db)
            tasks = [{"agent": "codex", "description": name, "check": "test -s output"}
                     for name in ("create", "format", "publish", "inspect", "archive")]
            job = store.create_job("publish a report", box.workspace, tasks,
                                   team={"supervisor": ["claude", "opus"], "workers": "all"})
            store.approve_job(job, by="you")
            create, format_id, publish, inspect, _ = [t["id"] for t in store.tasks(job)]
            attempt = store.start_try(create)
            checked = workspace_fingerprint(*check_folder(store, box.workspace))
            store.add_evidence(attempt, "check", "xframe_saw", "exit 0", location="test -s output",
                               checked_workspace=checked)
            store.end_try(attempt, "ended", tokens=7, tampered=[])
            store.accept(create, attempt, by="you")
            attempt = store.start_try(format_id)
            store.end_try(attempt, "crashed")
            attempt = store.start_try(inspect)
            # Checked the previous version of the command. An agent claiming success is also on record.
            store.add_evidence(attempt, "check", "xframe_saw", "exit 0", location="test -f old-output")
            store.add_evidence(attempt, "claim", "agent_said", "All five tasks have passed.")
            store.end_try(attempt, "ended", tampered=[])
            store.start_try(publish)  # No other process holds its lock. Reopening recovers the attempt.
            with closing(sqlite3.connect(box.db_path)) as db:
                app = Report(db)
                row = app.jobs.job(job)
                self.assertIn(("report", job), [c.value for c in app.job_actions(row).choices])
                asyncio.run(app.job_action(("report", job)))
                text = "\n".join(app.said)
                self.assertIn("1 of 5 tasks accepted", text)
                self.assertIn("1 check passed", text)
                self.assertIn("create · accepted by the owner", text)
                self.assertIn("passed when it was accepted", text)
                self.assertIn("format · failed", text)
                self.assertIn("crashed", text)
                self.assertIn("publish · interrupted", text)
                self.assertIn("inspect · awaiting review", text)
                self.assertIn("test -f old-output", text)
                self.assertIn("archive · ready", text)
                self.assertNotIn("All five", text)

    def test_cancelled_tasks_never_announce_whole_job_approval(self):
        with Sandbox() as box:
            app = Report(box.db)
            store = app.jobs
            job = store.create_job("draft", box.workspace, [{"description": "write", "agent": "codex"}],
                                   team={"supervisor": ["claude", "opus"], "workers": "all"})
            store.approve_job(job, by="you")
            store.cancel_task(store.tasks(job)[0]["id"])
            asyncio.run(app.job_next(job))
            text = "\n".join(app.said)
            self.assertIn("1 cancelled", text)
            self.assertNotIn("accepted by you", text)
            self.assertIn(("report", job), [c.value for c in app.job_actions(store.job(job)).choices])
