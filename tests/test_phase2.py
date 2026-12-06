"""Phase 2 part 1: the controller's store, rules and runner. Real SQLite files, stand-in agents."""

import asyncio
import hashlib
import json
import sqlite3
import time
import unittest

from helpers import Sandbox, alive

from agents import base as ev
import sessions
from controller import plan, policy, schedule
from controller.run import TryRun
from controller.store import AlreadyRunning, FolderOccupied, Refused, Store, hold_try_lock, open_store, recover


def two_tasks(box, check=None, folder=None):
    """A job: task 1 (claude), task 2 (codex) after task 1."""
    store = Store(box.db)
    job = store.create_job("tidy the notes", folder or box.workspace,
                           [{"description": "write a summary", "agent": "claude", "check": check},
                            {"description": "review it", "agent": "codex", "after": [0]}])
    first, second = [t["id"] for t in store.tasks(job)]
    return store, job, first, second


def state(store, task_id):
    return store.task(task_id)["state"]


def kinds(store, job):
    return [e["kind"] for e in store.events(job)]


def fake_end(store, task_id, outcome="ended"):
    """A try that starts and ends without an agent (the store's rules only). It has a turn, as a
    try that reached the agent has (only those count against the limit)."""
    attempt = store.start_try(task_id)
    with store.db:
        turn = store.db.execute("INSERT INTO turns(native_id, agent, started, outcome) VALUES "
                                "('stand-in', 'claude', ?, 'completed')", (time.time(),)).lastrowid
    store.end_try(attempt, outcome, turn_id=turn)
    return attempt


class StateChanges(unittest.TestCase):
    def test_allowed_and_refused(self):
        with Sandbox() as box:
            store, job, first, second = two_tasks(box)
            self.assertEqual((state(store, first), state(store, second)), ("pending", "pending"))
            with self.assertRaises(Refused):
                store.start_try(first)                       # the list is not approved yet
            for to in ("running", "awaiting_review", "completed", "interrupted"):
                with self.assertRaises(Refused):
                    store.move(first, to)
            store.approve_job(job, by="owner")
            self.assertEqual((state(store, first), state(store, second)), ("ready", "pending"))
            with self.assertRaises(Refused):
                store.move(first, "running")                 # only with its running try
            with self.assertRaises(Refused):
                store.move(first, "awaiting_review")
            attempt = store.start_try(first)
            self.assertEqual(state(store, first), "running")
            with self.assertRaises(Refused):
                store.cancel_task(first)                     # stop it first
            store.end_try(attempt, "ended")
            self.assertEqual(state(store, first), "awaiting_review")
            with self.assertRaises(Refused):
                store.move(first, "ready")
            store.accept(first, attempt, by="owner")
            self.assertEqual((state(store, first), state(store, second)), ("completed", "ready"))
            with self.assertRaises(Refused):
                store.move(first, "cancelled")               # finished stays finished
            store.cancel_task(second)
            self.assertEqual(store.job(job)["state"], "done")
            self.assertIn("job.done", kinds(store, job))

    def test_a_claim_can_never_complete_a_task(self):
        with Sandbox() as box:
            store, job, first, _ = two_tasks(box)
            store.approve_job(job, by="owner")
            attempt = fake_end(store, first)
            store.add_evidence(attempt, "claim", "agent_said", "Done. Everything is complete and accepted.")
            self.assertEqual(state(store, first), "awaiting_review")
            with self.assertRaises(Refused):
                store.move(first, "completed", source="agent")
            with self.assertRaises(Refused):
                store.move(first, "completed")              # no accept for its newest try
            self.assertEqual(state(store, first), "awaiting_review")

    def test_reviews_count_only_for_the_newest_try_and_reject_starts_nothing(self):
        with Sandbox() as box:
            store, job, first, _ = two_tasks(box)
            store.approve_job(job, by="owner")
            one = fake_end(store, first)
            store.reject(first, one, by="owner", note="too long")
            self.assertEqual(state(store, first), "failed")
            self.assertEqual(len(store.attempts(first)), 1)          # no new try by itself
            self.assertIsNone(schedule.next_task(box.db))
            with self.assertRaises(Refused):
                store.again(first, by="")                            # who authorised it?
            store.again(first, by="owner")
            two = fake_end(store, first)
            with self.assertRaises(Refused):
                store.accept(first, one, by="owner")                 # an old try
            with self.assertRaises(Refused):
                store.reject(first, one, by="owner")                 # an old try, either way
            store.accept(first, two, by="owner")
            self.assertEqual(state(store, first), "completed")
            reviews = store.reviews(first)
            self.assertEqual([(r["attempt_id"], r["decision"]) for r in reviews], [(one, "reject"), (two, "accept")])

    def test_tries_used_up(self):
        with Sandbox() as box:
            Store(box.db)                                   # the settings table first
            sessions.set_setting(box.db, "jobs.tries_per_task", "2")
            store, job, first, _ = two_tasks(box)
            sessions.set_setting(box.db, "jobs.tries_per_task", "5")     # kept per task when it was made
            self.assertEqual(store.task(first)["max_tries"], 2)
            store.approve_job(job, by="owner")
            fake_end(store, first, "failed")
            store.again(first, by="owner")
            fake_end(store, first, "crashed")
            with self.assertRaises(Refused) as caught:
                store.again(first, by="owner")
            self.assertIn("used all 2 tries", str(caught.exception))
            self.assertEqual(state(store, first), "failed")

    def test_owner_adds_changes_and_cancels_with_events(self):
        with Sandbox() as box:
            store, job, first, second = two_tasks(box)
            store.approve_job(job, by="owner")
            third = store.add_task(job, "add a title", "claude", after=[first], check="test -s notes.md")
            self.assertEqual(state(store, third), "pending")
            store.change_task(third, by="owner", description="add a short title", priority=2)
            store.cancel_task(third, by="owner")
            self.assertEqual(state(store, third), "cancelled")
            with self.assertRaises(Refused):
                store.add_task(job, "x", "nobody")
            events = [(e["kind"], e["task_id"]) for e in store.events(job)]
            for kind in ("task.created", "approval.asked", "task.changed", "task.cancelled"):
                self.assertIn((kind, third), events)


class Needs(unittest.TestCase):
    def test_loops_are_refused(self):
        with Sandbox() as box:
            store, job, first, second = two_tasks(box)
            third = store.add_task(job, "c", "claude", after=[second])
            for task, need in ((first, second), (first, third), (first, first)):
                with self.assertRaises(Refused):
                    store.add_need(task, need)
            other_job = store.create_job("other", box.workspace, [{"description": "x", "agent": "claude"}])
            with self.assertRaises(Refused):
                store.add_need(first, store.tasks(other_job)[0]["id"])
            with self.assertRaises(sqlite3.IntegrityError):            # the table refuses it too
                with box.db:
                    box.db.execute("INSERT INTO task_needs(task_id, needs_id) VALUES (?, ?)", (first, first))

    def test_blocked_and_back(self):
        with Sandbox() as box:
            store, job, first, second = two_tasks(box)
            store.approve_job(job, by="owner")
            fake_end(store, first, "crashed")
            self.assertEqual(state(store, second), "blocked")          # its need failed
            store.again(first, by="owner")
            self.assertEqual(state(store, second), "pending")
            third = store.add_task(job, "c", "claude")
            self.assertEqual(state(store, third), "ready")
            store.add_need(third, second)
            self.assertEqual(state(store, third), "pending")           # waits again
            store.cancel_task(second)
            self.assertEqual(state(store, third), "blocked")
            store.remove_need(third, second)
            self.assertEqual(state(store, third), "ready")


class OneAtATime(unittest.TestCase):
    def test_double_start_is_refused_by_the_index(self):
        with Sandbox() as box:
            store, job, first, _ = two_tasks(box)
            store.approve_job(job, by="owner")
            attempt = store.start_try(first)
            with self.assertRaises(sqlite3.IntegrityError):            # the database itself
                with box.db:
                    box.db.execute("INSERT INTO attempts(task_id, number, workspace, agent, started, outcome) "
                                   "VALUES (?, 9, 'elsewhere', 'claude', 0, 'running')", (first,))
            box.db.execute("UPDATE job_tasks SET state='ready' WHERE id=?", (first,))   # as if the rules were bypassed
            box.db.commit()
            with self.assertRaises(AlreadyRunning) as caught:
                sessions.set_setting(box.db, "jobs.running_at_once", "5")
                store.start_try(first)
            self.assertIn("already running", str(caught.exception))
            self.assertEqual([a["id"] for a in store.attempts(first)], [attempt])

    def test_two_tasks_in_one_folder(self):
        with Sandbox() as box:
            Store(box.db)                                   # the settings table first
            sessions.set_setting(box.db, "jobs.running_at_once", "5")
            store, job, first, _ = two_tasks(box)
            other = store.create_job("another", box.workspace, [{"description": "x", "agent": "codex"}])
            store.approve_job(job, by="owner")
            with self.assertRaises(FolderOccupied) as refused:          # one open job per folder
                store.approve_job(other, by="owner")
            self.assertIn("already open in this folder", str(refused.exception))
            other_task = store.tasks(other)[0]["id"]
            box.db.execute("UPDATE jobs SET state='active' WHERE id=?", (other,))      # as if that rule were bypassed
            box.db.execute("UPDATE job_tasks SET state='ready' WHERE id=?", (other_task,))
            box.db.commit()
            store.start_try(first)
            self.assertIsNone(schedule.next_task(box.db))               # that folder is busy
            with self.assertRaises(AlreadyRunning) as caught:
                store.start_try(other_task)
            self.assertIn("Another task is running in this folder", str(caught.exception))
            self.assertEqual(state(store, other_task), "ready")

    def test_schedule_order_and_running_limit(self):
        with Sandbox() as box:
            store = Store(box.db)
            job = store.create_job("j", box.workspace, [{"description": "a", "agent": "claude"},
                                                        {"description": "b", "agent": "claude"}])
            store.approve_job(job, by="owner")
            a, b = [t["id"] for t in store.tasks(job)]
            self.assertEqual(schedule.next_task(box.db), a)              # lowest position
            store.change_task(b, priority=5)
            self.assertEqual(schedule.next_task(box.db), b)              # higher priority first
            other = box.dir / "other"
            other.mkdir()
            job2 = store.create_job("k", other, [{"description": "c", "agent": "codex"}])
            store.approve_job(job2, by="owner")
            store.start_try(b)
            self.assertIsNone(schedule.next_task(box.db))                # one running at once
            with self.assertRaises(Refused):
                store.start_try(store.tasks(job2)[0]["id"])


class EventsWithTheChange(unittest.TestCase):
    def test_both_or_neither(self):
        with Sandbox() as box:
            store, job, first, _ = two_tasks(box)
            before = kinds(store, job)
            # Killed at its third event: the approval, the job's state and the earlier events go too.
            box.db.execute("CREATE TEMP TRIGGER kill BEFORE INSERT ON job_events WHEN NEW.kind='task.ready' "
                           "BEGIN SELECT RAISE(ABORT, 'killed'); END")
            with self.assertRaises(sqlite3.DatabaseError):
                store.approve_job(job, by="owner")
            self.assertEqual(store.job(job)["state"], "draft")
            self.assertIsNone(store.task(first)["check_approved"] if store.task(first)["check_command"] else None)
            self.assertEqual(kinds(store, job), before)
            box.db.execute("DROP TRIGGER kill")
            store.approve_job(job, by="owner")
            before = kinds(store, job)
            # The event insert dies in the middle: the try row and the state change go too.
            box.db.execute("CREATE TEMP TRIGGER kill BEFORE INSERT ON job_events WHEN NEW.kind='task.started' "
                           "BEGIN SELECT RAISE(ABORT, 'killed'); END")
            with self.assertRaises(sqlite3.DatabaseError):
                store.start_try(first)
            self.assertEqual(state(store, first), "ready")
            self.assertEqual(store.attempts(first), [])
            self.assertEqual(kinds(store, job), before)
            box.db.execute("DROP TRIGGER kill")
            # The state change dies: no event is left behind.
            box.db.execute("CREATE TEMP TRIGGER kill BEFORE UPDATE ON job_tasks "
                           "BEGIN SELECT RAISE(ABORT, 'killed'); END")
            with self.assertRaises(sqlite3.DatabaseError):
                store.start_try(first)
            self.assertEqual(store.attempts(first), [])
            self.assertEqual(kinds(store, job), before)
            box.db.execute("DROP TRIGGER kill")
            attempt = store.start_try(first)
            self.assertEqual(kinds(store, job)[-1], "task.started")
            self.assertEqual(store.events(job)[-1]["attempt_id"], attempt)

    def test_listeners_hear_after_the_commit_and_a_broken_one_breaks_nothing(self):
        with Sandbox() as box:
            store, job, first, _ = two_tasks(box)
            heard = []

            def listener(events):
                other = sqlite3.connect(box.db_path)                      # it is already visible outside
                heard.append((box.db.in_transaction, [e["kind"] for e in events],
                              other.execute("SELECT state FROM jobs WHERE id=?", (job,)).fetchone()[0]))
                other.close()

            def broken(events):
                raise RuntimeError("listener bug")
            store.listen(broken)
            store.listen(listener)
            store.approve_job(job, by="owner")
            self.assertEqual(heard[0][0], False)
            self.assertIn("approval.given", heard[0][1])
            self.assertIn("task.ready", heard[0][1])
            self.assertEqual(heard[0][2], "active")
            self.assertEqual(store.job(job)["state"], "active")


class CheckApproval(unittest.TestCase):
    def test_changed_text_loses_approval(self):
        with Sandbox() as box:
            store, job, first, _ = two_tasks(box, check="test -f summary.md")
            self.assertFalse(store.check_is_approved(store.task(first)))      # nothing approved yet
            store.approve_job(job, by="owner")
            self.assertTrue(store.check_is_approved(store.task(first)))
            store.change_task(first, check_command="rm -rf ~")
            self.assertFalse(store.check_is_approved(store.task(first)))
            self.assertIn("approval.asked", kinds(store, job)[-1:])
            store.approve_check(first, by="owner")
            self.assertTrue(store.check_is_approved(store.task(first)))
            box.db.execute("UPDATE job_tasks SET check_command='echo other' WHERE id=?", (first,))   # behind its back
            self.assertFalse(store.check_is_approved(store.task(first)))


class Recovery(unittest.TestCase):
    def test_a_stale_running_try_is_interrupted_on_reopen_and_a_held_one_left_alone(self):
        with Sandbox() as box:
            Store(box.db)                                   # the settings table first
            sessions.set_setting(box.db, "jobs.running_at_once", "5")
            store, job, first, _ = two_tasks(box)
            other = box.dir / "other"
            other.mkdir()
            job2 = store.create_job("k", other, [{"description": "c", "agent": "codex"}])
            store.approve_job(job, by="owner")
            store.approve_job(job2, by="owner")
            stale = store.start_try(first)
            alive_task = store.tasks(job2)[0]["id"]
            held = store.start_try(alive_task)
            lock = hold_try_lock(box.db, held)                       # another xframe runs this one
            again = sqlite3.connect(box.db_path)
            reopened = open_store(again)
            self.assertEqual(reopened.attempt(stale)["outcome"], "interrupted")
            self.assertEqual(reopened.task(first)["state"], "interrupted")
            last = reopened.events(job)[-1]
            self.assertEqual((last["kind"], last["source"]), ("task.interrupted", "xframe"))
            self.assertEqual(reopened.attempt(held)["outcome"], "running")
            self.assertEqual(reopened.task(alive_task)["state"], "running")
            self.assertIsNone(schedule.next_task(again, job))            # nothing restarts by itself
            lock.close()
            again.close()

    def test_a_held_session_lock_is_left_alone(self):
        with Sandbox() as box:
            store, job, first, _ = two_tasks(box)
            store.approve_job(job, by="owner")
            attempt = store.start_try(first)
            native = "11111111-2222-4333-8444-555555555555"
            store.session_started(attempt, native)
            lock = sessions.SessionLock(box.db, native)
            lock.acquire()
            self.assertEqual(recover(Store(sqlite3.connect(box.db_path))), [])
            lock.release()
            self.assertEqual(recover(Store(sqlite3.connect(box.db_path))), [attempt])


class PlanParsing(unittest.TestCase):
    AGENTS = ("claude", "codex")

    def test_a_good_answer(self):
        answer = 'Here is the plan:\n```json\n[{"task": "write it", "agent": "claude", "after": [], ' \
                 '"check": "test -f a"}, {"task": "check it", "agent": "codex", "after": [1], "check": ""}]\n```'
        self.assertEqual(plan.parse_plan(answer, self.AGENTS),
                         [{"description": "write it", "agent": "claude", "after": [], "check": "test -f a"},
                          {"description": "check it", "agent": "codex", "after": [0], "check": None}])
        self.assertIn('"claude", "codex"', plan.plan_prompt("x", self.AGENTS, "/tmp/f"))

    def test_errors_create_nothing(self):
        bad = {
            "no list at all": "I would start by reading the files.",
            "not json": '[{"task": "a", "agent": "claude",]',
            "empty": "[]",
            "unknown agent": '[{"task": "a", "agent": "gemini"}]',
            "after nowhere": '[{"task": "a", "agent": "claude", "after": [3]}]',
            "after itself": '[{"task": "a", "agent": "claude", "after": [1]}]',
            "loop": '[{"task": "a", "agent": "claude", "after": [2]}, {"task": "b", "agent": "codex", "after": [1]}]',
            "no text": '[{"task": "  ", "agent": "claude"}]',
            "after not numbers": '[{"task": "a", "agent": "claude", "after": "1"}]',
        }
        for why, answer in bad.items():
            with self.assertRaises(plan.PlanError, msg=why):
                plan.parse_plan(answer, self.AGENTS)
        with Sandbox() as box:
            store = Store(box.db)
            for answer in bad.values():
                try:
                    store.create_job("x", box.workspace, plan.parse_plan(answer, self.AGENTS))
                except plan.PlanError:
                    pass
            self.assertEqual(store.jobs(), [])

    def test_policy_always_asks(self):
        for what in policy.ASKS:
            self.assertTrue(policy.needs_user(what))
        with self.assertRaises(ValueError):
            policy.needs_user("delete everything")


# -- the runner, with the stand-in agents ---------------------------------------------------
def run_try(store, task_id, during=None):
    """Run one try; `during(runner, event)` is called for each event."""
    runner = TryRun(store, task_id)

    async def go():
        seen = []
        async for event in runner.events():
            seen.append(event)
            if during:
                await during(runner, event)
        return seen
    return runner, asyncio.run(go())


def one_task(box, description="write a summary", agent="claude", check=None):
    store = Store(box.db)
    job = store.create_job("tidy the notes", box.workspace,
                           [{"description": description, "agent": agent, "check": check}])
    store.approve_job(job, by="owner")
    return store, job, store.tasks(job)[0]["id"]


class Runner(unittest.TestCase):
    def test_one_try_end_to_end(self):
        with Sandbox() as box:
            store, job, task = one_task(box, check="test -f summary.md && echo found it && echo token=abcdef123456")

            async def write_file(runner, event):
                if isinstance(event, ev.Tool) and not (box.workspace / "summary.md").exists():
                    (box.workspace / "summary.md").write_text("the summary\n")   # what the agent did
            runner, seen = run_try(store, task, write_file)
            self.assertEqual(runner.outcome, "ended")
            self.assertEqual(state(store, task), "awaiting_review")       # never completed by itself
            attempt = store.attempt(runner.attempt_id)
            self.assertEqual(attempt["outcome"], "ended")
            turn = box.db.execute("SELECT native_id, outcome FROM turns WHERE id=?", (attempt["turn_id"],)).fetchone()
            self.assertEqual(turn[0], attempt["native_id"])
            self.assertEqual(store.task(task)["native_id"], attempt["native_id"])
            self.assertEqual(attempt["model"], "claude-haiku-5-5")
            done = next(e for e in seen if isinstance(e, ev.Done))
            if done.tokens_in is not None:
                self.assertEqual(attempt["tokens"], done.tokens_in + (done.tokens_out or 0))
            rows = {e["kind"]: e for e in store.evidence(runner.attempt_id)}
            self.assertEqual(rows["claim"]["source"], "agent_said")
            self.assertIn("PLUM-204", rows["claim"]["summary"])
            self.assertEqual((rows["file"]["location"], rows["file"]["source"]), ("summary.md", "xframe_saw"))
            self.assertEqual(rows["file"]["hash"], hashlib.sha256(b"the summary\n").hexdigest())
            self.assertTrue(rows["check"]["summary"].startswith("exit 0\nfound it"))
            self.assertNotIn("abcdef123456", rows["check"]["summary"])   # passed through redact
            self.assertEqual(rows["check"]["source"], "xframe_saw")
            kinds_seen = kinds(store, job)
            for kind in ("task.started", "evidence.added", "check.ran", "task.review"):
                self.assertIn(kind, kinds_seen)
            prompt = json.loads(box.db.execute("SELECT payload FROM turn_events WHERE turn_id=? AND kind='user'",
                                               (attempt["turn_id"],)).fetchone()[0])["text"]
            self.assertIn("Your task: write a summary", prompt)
            self.assertIn("test -f summary.md", prompt)
            self.assertIn("recorded as your claim", prompt)

    def test_a_later_try_continues_the_session_with_the_reject_note_and_the_failed_check(self):
        with Sandbox() as box:
            store, job, task = one_task(box, check="echo nothing there; exit 3")
            first, _ = run_try(store, task)
            check = next(e for e in store.evidence(first.attempt_id) if e["kind"] == "check")
            self.assertTrue(check["summary"].startswith("exit 3"))
            store.reject(task, first.attempt_id, by="owner", note="the summary is missing")
            store.again(task, by="owner")
            second, _ = run_try(store, task)
            one, two = store.attempts(task)
            self.assertEqual(one["native_id"], two["native_id"])          # the same agent session
            prompt = json.loads(box.db.execute("SELECT payload FROM turn_events WHERE turn_id=? AND kind='user'",
                                               (two["turn_id"],)).fetchone()[0])["text"]
            self.assertIn("This is try 2", prompt)
            self.assertIn("the summary is missing", prompt)
            self.assertIn("exit 3\nnothing there", prompt)
            argv = box.turn_calls()[-1]["argv"]
            self.assertIn("--resume", argv)

    def test_a_check_not_approved_is_not_run(self):
        with Sandbox() as box:
            store, job, task = one_task(box, check="touch approved-ran")
            store.change_task(task, check_command="touch changed-ran")      # text no longer approved
            runner, _ = run_try(store, task)
            self.assertFalse((box.workspace / "changed-ran").exists())
            self.assertFalse((box.workspace / "approved-ran").exists())
            rows = store.evidence(runner.attempt_id)
            self.assertNotIn("check", [r["kind"] for r in rows])
            self.assertIn("not run", next(r for r in rows if r["kind"] == "note")["summary"])
            self.assertEqual(state(store, task), "awaiting_review")

    def test_time_limit(self):
        with Sandbox() as box:
            Store(box.db)                                   # the settings table first
            sessions.set_setting(box.db, "jobs.seconds_per_try", "2")
            store, job, task = one_task(box, description="wait [fake:hang]", check="touch ran")
            started = time.monotonic()
            runner, _ = run_try(store, task)
            self.assertLess(time.monotonic() - started, 15)
            self.assertEqual(runner.outcome, "timeout")
            self.assertEqual(store.attempt(runner.attempt_id)["outcome"], "timeout")
            self.assertEqual(state(store, task), "failed")
            self.assertIn("limit.hit", kinds(store, job))
            self.assertFalse((box.workspace / "ran").exists())             # no check after a failed try
            grandchildren = [c["pid"] for c in box.calls() if c["agent"] == "grandchild"]
            time.sleep(0.5)
            self.assertFalse(any(alive(pid) for pid in grandchildren))

    def test_stop(self):
        with Sandbox() as box:
            store, job, task = one_task(box, description="wait [fake:hang]")
            runner = TryRun(store, task)

            async def go():
                async def later():
                    while not [c for c in box.calls() if c["agent"] == "grandchild"]:
                        await asyncio.sleep(0.05)
                    runner.stop()
                stopper = asyncio.create_task(later())
                async for _ in runner.events():
                    pass
                await stopper
            asyncio.run(go())
            self.assertEqual(runner.outcome, "interrupted")
            self.assertEqual(state(store, task), "interrupted")
            store.again(task, by="owner")                                    # a restart is the user's call
            self.assertEqual(state(store, task), "ready")

    def test_agent_crash(self):
        with Sandbox() as box:
            store, job, task = one_task(box, description="go [fake:crash]")
            runner, _ = run_try(store, task)
            self.assertEqual(runner.outcome, "crashed")
            self.assertEqual(state(store, task), "failed")

    def test_abandoned_run_is_interrupted(self):
        with Sandbox() as box:
            store, job, task = one_task(box, description="wait [fake:hang]")
            runner = TryRun(store, task)

            async def go():
                stream = runner.events()
                await stream.__anext__()
                await stream.aclose()                                       # the caller walks away
            asyncio.run(go())
            self.assertEqual(store.attempt(runner.attempt_id)["outcome"], "interrupted")
            self.assertEqual(state(store, task), "interrupted")

    def test_check_time_limit_and_nothing_left_running(self):
        with Sandbox() as box:
            from controller.run import run_check
            code, output, timed_out = asyncio.run(run_check("echo start; sleep 30", box.workspace, 1))
            self.assertEqual((code, timed_out), (None, True))
            self.assertIn("start", output)
            marker = box.workspace / "late"
            code, output, timed_out = asyncio.run(run_check(f"(sleep 1; touch {marker}) & echo quick", box.workspace, 5))
            self.assertEqual((code, output.strip(), timed_out), (0, "quick", False))
            time.sleep(1.5)
            self.assertFalse(marker.exists())                               # its background child was stopped


if __name__ == "__main__":
    unittest.main()
