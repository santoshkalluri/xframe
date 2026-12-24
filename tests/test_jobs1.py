"""Regressions for job cards, reviews, and scheduling, with private state and fake agents."""

import asyncio
import json
import os
import unittest

from helpers import ROOT, Sandbox

import sessions
from controller.run import TryRun
from controller.store import Store, recover
from test_app import plain_screen, until
from test_step16 import run, send
from test_team import start_team, team_box


TEAM = {"supervisor": ["claude", ""], "workers": "all"}


def task(description, check="true", **fields):
    return {"description": description, "agent": "codex", "check": check, **fields}


def job(store, folder, name, tasks, team=None):
    job_id = store.create_job(name, folder, tasks, team=team)
    store.approve_job(job_id, by="you")
    return job_id, [row["id"] for row in store.tasks(job_id)]


async def work(store, task_id):
    async for _ in TryRun(store, task_id).events():
        pass
    return store.newest_attempt(task_id)["id"]


async def open_card(pilot, app, kind):
    await pilot.press("alt+t")
    await until(pilot, lambda: app.chooser.is_open and app.chooser.picker.kind == kind)


class Jobs1(unittest.TestCase):
    def test_alt_t_approves_the_selected_job(self):
        with Sandbox() as box:
            other = box.dir / "other"
            other.mkdir()

            async def scenario(pilot, app):
                store = app.jobs
                selected, (first,) = job(store, other, "Selected Alpha", [task("Alpha worker")], TEAM)
                local, (second,) = job(store, box.workspace, "Local Beta", [task("Beta worker")], TEAM)
                for task_id in (first, second):
                    attempt = store.start_try(task_id)
                    store.end_try(attempt, "ended")
                    store.accept(task_id, attempt, by="you")
                store.set_summary(selected, {"words": "Alpha's final review.", "tasks": 1})
                store.set_summary(local, {"words": "Beta's final review.", "tasks": 1})
                await send(pilot, app, "/team")
                await send(pilot, app, "Selected Alpha")
                await until(pilot, lambda: app.panel_job == selected)
                await open_card(pilot, app, "job-end")
                screen = plain_screen(app)
                self.assertIn("team · Selected Alpha", screen)
                self.assertIn("Alpha's final review.", screen)
                await pilot.press("a")
                await until(pilot, lambda: any(store.job(j)["state"] == "done" for j in (selected, local)))
                self.assertEqual((store.job(selected)["state"], store.job(local)["state"]), ("done", "active"))

            run(box, scenario)

    def test_l_leaves_a_stopped_card(self):
        with Sandbox() as box:
            async def scenario(pilot, app):
                store = app.jobs
                job_id, (task_id,) = job(store, box.workspace, "Stopped", [task("Worker")])
                attempt = store.start_try(task_id)
                store.end_try(attempt, "interrupted")
                await open_card(pilot, app, "job-stopped")
                await pilot.press("l", "enter")
                await pilot.pause(.3)
                self.assertEqual(store.job(job_id)["state"], "active")
                self.assertFalse(app.chooser.is_open)
                self.assertEqual(app.composer.text, "")

            run(box, scenario)

    def test_page_keys_scroll_without_selecting_drop(self):
        plans = [{"task": f"Plan part {i:02}", "agent": "codex", "model": "gpt-6.2-sol",
                  "why": "stand-in", "check": "true", "after": []} for i in range(1, 19)]
        with team_box({}, plan=plans) as box:
            async def scenario(pilot, app):
                await start_team(pilot, app, "Long plan")
                await open_card(pilot, app, "job-plan")
                await until(pilot, lambda: app.transcript.scroll_y > 0)
                self.assertEqual(app.chooser.current().value, "start")
                await pilot.press("pageup")
                await pilot.pause(.35)
                self.assertEqual(app.chooser.current().value, "start")
                self.assertLess(app.transcript.scroll_y, app.transcript.max_scroll_y)
                await pilot.press("pagedown")
                self.assertEqual(app.chooser.current().value, "start")

            run(box, scenario)

    def test_accept_rechecks_stale_plain_and_team_cards(self):
        for team in (None, TEAM):
            with self.subTest(team=bool(team)), Sandbox(FAKE_ADVICE_DELAY="5", FAKE_JOB_SCRIPT=json.dumps({
                    "Leaf": {"write": "leaf.txt", "contents": {"leaf.txt": "good\n"}}})) as box:
                async def scenario(pilot, app):
                    store = app.jobs
                    log = box.dir / "check.log"
                    _, (leaf, dependent) = job(store, box.workspace, "Stale", [
                        task("Leaf", f"echo check >> {log}; grep -qx good leaf.txt"),
                        task("Dependent", after=[0])], team)
                    attempt = await work(store, leaf)
                    if team:
                        await app.ask_advice(store.task(leaf), store.attempt(attempt))
                        await until(pilot, lambda: attempt in app.advice_waiting)
                    await open_card(pilot, app, "job-review")
                    (box.workspace / "leaf.txt").write_text("bad\n")
                    await pilot.press("a")
                    await until(pilot, lambda: store.task(leaf)["state"] == "completed" or
                                bool(store.newest_check(attempt)["recheck"]))
                    self.assertEqual(store.task(leaf)["state"], "awaiting_review")
                    self.assertEqual(store.task(dependent)["state"], "pending")
                    self.assertEqual(log.read_text().splitlines(), ["check", "check"])
                    self.assertIn("exit 1", store.newest_check(attempt)["summary"])

                run(box, scenario)

    def test_owner_rejection_wins_after_advice_arrives(self):
        with Sandbox() as box:
            async def scenario(pilot, app):
                store = app.jobs
                _, (task_id, _) = job(store, box.workspace, "Owner draft", [
                    task("First"), task("Dependent", after=[0])], TEAM)
                attempt = await work(store, task_id)
                await open_card(pilot, app, "job-review")
                await pilot.press("r")
                await until(pilot, lambda: app.ask is not None and app.ask.kind == "job-reject")
                words = "Keep my exact owner words"
                app.composer.set_value(words)
                store.set_advice(attempt, {"verdict": "accept", "tokens": 20})
                verdict = asyncio.create_task(app.advice_done(attempt))
                try:
                    await pilot.pause(.4)
                    self.assertEqual(store.task(task_id)["state"], "awaiting_review")
                    await pilot.press("enter")
                    await until(pilot, lambda: any(words in str(c["argv"]) for c in box.turn_calls()))
                    self.assertEqual([(r["decision"], r["note"]) for r in store.reviews(task_id)],
                                     [("reject", words)])
                finally:
                    verdict.cancel()
                    await asyncio.gather(verdict, return_exceptions=True)

            run(box, scenario)

    def test_cross_window_advice_and_summary_resume_the_planner(self):
        plan = [{"task": f"Write {name}", "agent": "codex", "model": "gpt-6.2-sol",
                 "why": "stand-in", "check": "true", "after": after}
                for name, after in (("leaf", []), ("next", [1]))]
        with team_box({"Write leaf": {"mode": "gate"}}, plan=plan, FAKE_ADVICE="accept|Ready.|") as box:
            gate = box.dir / "go"
            os.environ["FAKE_GATE"] = str(gate)

            async def make_plan(pilot, app):
                await start_team(pilot, app, "Remote Alpha")
                await pilot.press("enter")
                await until(pilot, lambda: any("Your task: Write leaf" in str(c["argv"]) for c in box.turn_calls()))
                await pilot.press("escape")
                await until(pilot, lambda: app.jobs.tasks(app.jobs.jobs()[0]["id"])[0]["state"] == "interrupted")

            run(box, make_plan)
            store = Store(box.db)
            saved = store.jobs()[0]
            team = json.loads(saved["team"])
            planner = sessions.list_conversations(box.db, box.workspace)[0]["sessions"]["codex"]
            remote = box.workspace
            box.workspace = box.dir / "other"
            box.workspace.mkdir()
            with (box.codex_home / "config.toml").open("a") as config:
                config.write(f'[projects."{box.workspace}"]\ntrust_level = "trusted"\n')
            gate.touch()

            async def scenario(pilot, app):
                await send(pilot, app, "/team")
                await send(pilot, app, "Remote Alpha")
                await send(pilot, app, "the card that waits")
                await until(pilot, lambda: app.chooser.is_open and app.chooser.picker.kind == "job-stopped")
                await pilot.press("s")
                await until(pilot, lambda: app.jobs.job(saved["id"])["summary"], timeout=20)
                calls = [c for c in box.turn_calls() if any(prefix in str(c["argv"]) for prefix in
                         ("Advise on this try.", "Sum up this job."))]
                self.assertTrue(any("Advise on this try." in str(c["argv"]) for c in calls))
                self.assertTrue(any("Sum up this job." in str(c["argv"]) for c in calls))
                for call in calls:
                    self.assertEqual(call["cwd"], str(remote))
                verdict_turns = app.jobs.db.execute(
                    "SELECT t.native_id FROM turns t JOIN turn_events e ON e.turn_id=t.id "
                    "WHERE e.kind='user' AND json_extract(e.payload, '$.advice')=1").fetchall()
                self.assertEqual({row[0] for row in verdict_turns}, {planner})
                self.assertEqual(sessions.conversation_of(app.jobs.db, planner), team["conversation"])

            run(box, scenario)

    def test_interrupted_advice_holds_the_next_worker(self):
        for timeout in (False, True):
            with self.subTest(timeout=timeout), Sandbox() as box:
                async def scenario(pilot, app):
                    store = app.jobs
                    job_id, (first, second) = job(store, box.workspace, "Advice interrupted", [
                        task("First"), task("Second", after=[0])], TEAM)
                    attempt = await work(store, first)
                    store.set_worker_limit(job_id, 1_000_000)
                    if timeout:
                        app.advice_waiting[attempt] = app.current
                        app.advice_late(attempt)
                        await until(pilot, lambda: first in app.owner_needs)
                    else:
                        store.set_advice(attempt, {"asking": True})
                        recover(store)
                    await open_card(pilot, app, "job-review")
                    await pilot.press("a")
                    await until(pilot, lambda: store.task(first)["state"] == "completed")
                    await until(pilot, lambda: "token count is missing" in plain_screen(app)
                                or bool(store.attempts(second)))
                    self.assertEqual(store.attempts(second), [])
                    self.assertIn("token count is missing", plain_screen(app))

                run(box, scenario)

    def test_last_advice_records_and_shows_the_overage(self):
        with Sandbox(FAKE_CODEX_APPSERVER="off",
                     FAKE_JOB_SCRIPT=json.dumps({"Worker": {"mode": "markdown"}})) as box:
            async def scenario(pilot, app):
                store = app.jobs
                job_id, (task_id,) = job(store, box.workspace, "Cap", [task("Worker")], TEAM)
                store.set_worker_limit(job_id, 50_000)
                attempt = await work(store, task_id)
                store.set_advice(attempt, {"verdict": "accept", "reason": "All done.", "tokens": 22_052})
                store.accept(task_id, attempt, by="you")
                await open_card(pilot, app, "job-end")
                self.assertIn("over its worker token limit: 63,232 used · limit 50,000", plain_screen(app))
                self.assertEqual(store.worker_limit_notice(job_id, attempt)["total"], 63_232)

            run(box, scenario)

    def test_retry_waits_for_and_uses_the_shared_worker_slot(self):
        with Sandbox() as box:
            other = box.dir / "other"
            other.mkdir()

            async def scenario(pilot, app):
                store = app.jobs
                _, (cut,) = job(store, box.workspace, "Resume A", [task("Retry worker")])
                _, (busy,) = job(store, other, "Busy B", [task("Other worker")])
                first = store.start_try(cut)
                store.end_try(first, "interrupted")
                occupying = store.start_try(busy)
                await open_card(pilot, app, "job-stopped")
                await pilot.press("s")
                await until(pilot, lambda: store.task(cut)["state"] == "ready")
                await pilot.pause(.2)
                shown = plain_screen(app)
                store.end_try(occupying, "ended")
                self.assertIn("shared worker limit", shown)
                self.assertNotIn("Started again", shown)
                await until(pilot, lambda: len(store.attempts(cut)) == 2)

            run(box, scenario)

    def test_readme_matches_the_new_job_row_and_task_command(self):
        with Sandbox() as box:
            async def scenario(pilot, app):
                await send(pilot, app, "/tasks")
                await until(pilot, lambda: app.chooser.is_open and app.chooser.picker.kind == "jobs")
                return app.chooser.matches[0].cells[0][0]

            new_row = run(box, scenario)
        readme = (ROOT / "docs/GUIDE.md").read_text()
        self.assertIn(f'"{new_row}"', readme)
        self.assertIn('"/task some', readme)
        self.assertNotIn('"+ new task"', readme)
