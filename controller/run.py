"""One try of one task, end to end, with no screen code: start, note the folder, send the task
text in the task's own agent session (Workspace.send), enforce the time limit, file what the
agent said and what xframe saw, run the approved check, and hand the task to review.

It never decides that a task is complete: the agent's word is filed as a claim."""

import asyncio
import json
import os
import re
import shutil
import signal
import subprocess
import tempfile
import time
from pathlib import Path

import agents
from agents import base as events
from agents.base import die_with_parent, kill_group
import folder_snapshot
from folder_snapshot import (FOLDER_FILES, FOLDER_MARK, HASH_BYTES, HOME_HIDDEN, LISTED_FILES,
                             SNAPSHOT_SECONDS, WALK_SECONDS, python_cache)
import history
import redact
import sessions
from controller import machines
from controller.policy import needs_user
from controller.store import checkpoint_worker_usage, file_hash, hold_folder_lock, hold_try_lock, is_test_file, limit
from sessions import ProtocolError
from textsafe import path_from_key
from workspace import NeedsTrust, SessionStarted, StoppedBeforeStart, Workspace

CLAIM_CHARS = 20000
CHECK_OUTPUT = 20000           # the tail of a check's output that is kept
JOB_THREAD = sessions.JOB_THREAD
TOKEN_STOP_GRACE = .05          # give a completion already arriving after the last usage reading priority


class TryRun:
    """runner = TryRun(store, task_id); async for event in runner.events(): ...
    runner.stop() stops it (outcome interrupted). After the loop: runner.attempt_id, .outcome."""

    def __init__(self, store, task_id):
        self.store, self.task_id = store, task_id
        self.attempt_id = None
        self.outcome = None
        self.ws = None
        self.after = None             # the folder after the try (snapshot)
        self._stopping = False
        self._timed_out = False
        self._check_process = None

    def stop(self):
        self._stopping = True
        if self.ws is not None:
            self.ws.interrupt()
        if self._check_process is not None and self._check_process.returncode is None:
            kill_group(self._check_process.pid, signal.SIGKILL)

    def _check_started(self, process):
        self._check_process = process
        if self._stopping:  # stop arrived while the subprocess was being created
            kill_group(process.pid, signal.SIGKILL)

    async def _time_limit(self, seconds):
        await asyncio.sleep(seconds)
        self._timed_out = True
        self.ws.interrupt()

    async def events(self):
        store = self.store
        task = store.task(self.task_id)
        job = store.job(task["job_id"])
        folder = Path(path_from_key(job["workspace"])).resolve()
        folder_lock = hold_folder_lock(folder)
        lock = None
        ended, broke = False, ("interrupted", "the run was abandoned")
        token_stop = False
        live_tokens = None
        stop_timer = None
        budget_version = None
        remaining = None

        def stop_at_limit():
            nonlocal token_stop, stop_timer
            stop_timer = None
            turn = ws.turn
            if (self._stopping or self._timed_out or turn is None or turn.interrupted
                    or turn.protocol_finished or turn.process is None or turn.process.returncode is not None):
                return
            token_stop = store.record_worker_limit_hit(job["id"], self.task_id, attempt_id, ws.turn_id, live_tokens)
            if token_stop:
                turn.interrupt_at_token_limit()

        def read_usage(tokens):
            nonlocal live_tokens, budget_version, remaining, stop_timer
            if not events.valid_token_count(tokens):
                return
            if tokens != live_tokens:
                checkpoint_worker_usage(lock, ws.turn_id, tokens)
            live_tokens = tokens
            if token_stop or stop_timer is not None:
                return
            # The usual reading only checks this job's indexed event id, with no writes or history scan.
            version = store.job_version(job["id"])
            if version != budget_version:
                cap = store.worker_limit(job["id"])
                remaining = None if cap is None else cap - store.job_tokens(job["id"])[0]
                budget_version = version
            if remaining is not None and tokens >= remaining:
                stop_timer = asyncio.get_running_loop().call_later(TOKEN_STOP_GRACE, stop_at_limit)

        try:
            with store._tx():
                attempt_id = store.start_try(self.task_id)
                lock = hold_try_lock(store.db, attempt_id)
                # A restored database can reuse a try ID and still have its old lock file.
                os.ftruncate(lock.fileno(), 0)
            self.attempt_id = attempt_id
            before, machines_before, free_before = await asyncio.gather(   # at the same time: no extra wait
                asyncio.to_thread(snapshot, folder), asyncio.to_thread(machines.running),
                asyncio.to_thread(free_space, folder))
            tests = frozen_tests(store, job, self.task_id)     # read here: the database stays on this thread
            tests_before = await asyncio.to_thread(hash_all, folder, tests)
            ws = self.ws = Workspace(store.db, folder)
            ws.agent = task["agent"]
            # The worker's model (team mode), else the agent's own default; its default effort.
            ws.entry_model, ws.entry_effort = (task["model"] if "model" in task.keys() and task["model"] else ""), ""
            ws.thread.id = f"{JOB_THREAD}{task['id']}"      # its own conversation: reached through the job
            if task["native_id"]:
                ws.session, ws.fresh = agents.get(task["agent"]).resume_session(task["native_id"]), False
            prompt = task_text(store, job, task, store.attempt(attempt_id)["number"])
            said, last, model, done, exit_event, why, needs = "", "", None, None, None, "", ""
            watchdog = asyncio.create_task(self._time_limit(task["max_seconds"]))
            try:
                async for event in ws.send(prompt, token_usage=read_usage):
                    if isinstance(event, SessionStarted):
                        store.session_started(attempt_id, event.native_id)
                    elif isinstance(event, events.TextDelta):
                        said += event.text
                    elif isinstance(event, events.Text):
                        said = event.text                    # the final form of this segment
                    elif isinstance(event, events.Tool):
                        last, said = (said, "") if said.strip() else (last, said)
                    elif isinstance(event, events.Model):
                        model = event.name
                    elif isinstance(event, events.Done):
                        done = event
                        if stop_timer is not None:
                            stop_timer.cancel()
                    elif isinstance(event, events.Exit):
                        exit_event = event
                    yield event
            except StoppedBeforeStart:
                self._stopping = True
            except ProtocolError as exc:
                why = str(exc)                               # it never reached the agent
                # The agent needs the owner first (this folder's OK, a login): not a failure of the work.
                if isinstance(exc, NeedsTrust):
                    needs = "trust"
                elif ws.status().state == "not logged in":
                    needs = "login"
            finally:
                watchdog.cancel()
                if stop_timer is not None:
                    stop_timer.cancel()
            last = said if said.strip() else last
            if token_stop and not (done and done.ok):
                outcome, why = "interrupted", "worker token limit"
            elif self._timed_out:
                outcome = "timeout"
            elif self._stopping or (exit_event and exit_event.interrupted):
                outcome = "interrupted"
            elif why:
                outcome = "failed"
            else:
                outcome = {"completed": "ended", "failed": "failed", "crashed": "crashed"}.get(
                    history.outcome(exit_event.code if exit_event else None, False, done), "failed")
            machines_after = asyncio.ensure_future(asyncio.to_thread(machines.running))   # while files are compared
            await self._file_evidence(folder, before, last, outcome)
            started = machines.new_since(machines_before, await machines_after)       # never what ran before
            disk = {"free_before": free_before, "free_after": await asyncio.to_thread(free_space, folder),
                    "new": await asyncio.to_thread(biggest_new, folder, before, self.after or {})}
            report = tampered = None
            unknown_hash = False
            if job["team"]:
                report = parse_report(last) or {"missing": True}
                tests_after = await asyncio.to_thread(hash_all, folder, tests)
                # A retry must compare its own verifier with the approved version, even
                # when a previous attempt made the change. A missing hash cannot prove a change.
                unknown_hash = any(owner == self.task_id and digest is None for _, owner, digest in tests.values())
                tampered = changed_tests(task["id"], tests, tests_before, tests_after)
                if unknown_hash and not tampered:
                    tampered = None
                    store.add_evidence(attempt_id, "note", "xframe_saw", "A test file has no approved hash.")
            if outcome == "ended" and not self._stopping and not unknown_hash and not any(
                    item["own"] for item in tampered or []):
                ran = await self._run_check(folder)
                if ran and job["team"] and tests:
                    tests_checked = await asyncio.to_thread(hash_all, folder, tests)
                    for item in changed_tests(task["id"], tests, tests_after, tests_checked):
                        if item not in tampered:
                            tampered.append(item)
            if self._stopping:
                outcome = "interrupted"
            tokens = events.token_total(done.tokens_in, done.tokens_out) if done else None
            if tokens is None or (token_stop and live_tokens is not None and live_tokens > tokens):
                tokens = live_tokens
            store.end_try(attempt_id, outcome, turn_id=ws.turn_id, model=model, tokens=tokens,
                          cost=done.cost if done else None, why=why, needs=needs, report=report, tampered=tampered,
                          machines=started, disk=disk)
            ended, self.outcome = True, outcome
        except Exception as exc:
            broke = ("failed", f"xframe could not finish the try: {exc}")
            raise
        finally:
            if self.attempt_id is not None and not ended:  # the caller stopped listening, or something broke
                try:
                    if token_stop:
                        broke = ("interrupted", "worker token limit")
                    store.end_try(attempt_id, broke[0], turn_id=self.ws.turn_id if self.ws else None, why=broke[1],
                                  tokens=live_tokens)
                    self.outcome = broke[0]
                except Exception:
                    pass                  # recovery at the next start deals with it
            if lock is not None:
                lock.close()
            folder_lock.close()

    async def _file_evidence(self, folder, before, last, outcome):
        store, attempt_id = self.store, self.attempt_id
        if last.strip():
            store.add_evidence(attempt_id, "claim", "agent_said", redact.text(last.strip())[:CLAIM_CHARS])
        else:
            store.add_evidence(attempt_id, "note", "xframe_saw", "The agent ended without a final message.")
        after = self.after = await asyncio.to_thread(snapshot, folder)
        error = before.get("error") or after.get("error")
        if error:
            store.add_evidence(attempt_id, "note", "xframe_saw", error + ": changed files are not listed.")
            return None
        changed = None if before.get("over") or after.get("over") else await asyncio.to_thread(changes, before, after)
        if changed is None:
            store.add_evidence(attempt_id, "note", "xframe_saw",
                               f"The folder has more than {FOLDER_FILES} files and git cannot list its changes: "
                               f"changed files were not compared.")
            return None
        changed = [path for path in changed if not python_cache(path)]   # made by running Python, not work
        if after.get("coarse"):
            store.add_evidence(attempt_id, "note", "xframe_saw",
                               "The folder has too many files to look at each: git listed what changed in it "
                               "(a new folder git does not track is listed as the folder, not every file in it)."
                               + (" " + HOME_HIDDEN if after.get("home") else ""))
        for path in changed[:LISTED_FILES]:
            summary, digest = await asyncio.to_thread(describe, Path(folder) / path)
            store.add_evidence(attempt_id, "file", "xframe_saw", summary, location=path.rstrip("/") or ".",
                               hash=digest)
        if len(changed) > LISTED_FILES:
            store.add_evidence(attempt_id, "note", "xframe_saw",
                               f"{len(changed) - LISTED_FILES} more changed files are not listed "
                               f"(at most {LISTED_FILES} are).")
        return [path.rstrip("/") for path in changed]

    async def _run_check(self, folder):
        task = self.store.task(self.task_id)
        if not task["check_command"]:
            return
        if needs_user("run check") and not self.store.check_is_approved(task):
            self.store.add_evidence(self.attempt_id, "note", "xframe_saw",
                                    "The check command was not run: this text was not approved.")
            return
        seconds = limit(self.store.db, "check_seconds")
        try:
            code, output, timed_out = await run_check(task["check_command"], folder, seconds, self._check_started)
        finally:
            self._check_process = None
        checked = await asyncio.to_thread(workspace_fingerprint, *check_folder(self.store, folder))
        self.store.add_evidence(self.attempt_id, "check", "xframe_saw",
                                check_summary(code, output, timed_out, seconds, self._stopping),
                                location=task["check_command"], checked_workspace=checked)
        return True


REPORT_ASK = ("End your final message with exactly these three lines (fill in each value):\n"
              "xframe-report tests-run: yes or no\n"
              "xframe-report all-passed: yes, no or not-run\n"
              "xframe-report done: yes or no")
REPORT_LINE = re.compile(r"^\s*xframe-report\s+(tests-run|all-passed|done)\s*:\s*(yes|no|not-run)\s*$", re.I | re.M)


def parse_report(text):
    """The worker's three report lines -> {"tests_run", "all_passed", "done"} (yes/no/not-run),
    or None when any is missing. Only these values are used; the rest of its words are not."""
    found = {key.lower().replace("-", "_"): value.lower() for key, value in REPORT_LINE.findall(text or "")}
    return found if set(found) == {"tests_run", "all_passed", "done"} else None


def free_space(folder):
    """Free bytes on the folder's filesystem, or None."""
    try:
        return shutil.disk_usage(folder).free
    except OSError:
        return None


NEW_FILES_SHOWN = 5


def biggest_new(folder, before, after):
    """The biggest files that are in the folder after the try and were not before: up to
    NEW_FILES_SHOWN [path, bytes], biggest first. Read only; xframe never deletes a file."""
    sizes = []
    for path, info in (after.get("files") or {}).items():
        if path in (before.get("files") or {}) or path.endswith("/") or python_cache(path):
            continue
        if isinstance(info, (list, tuple)) and info and isinstance(info[0], int):
            size = info[0]
        else:
            try:
                size = os.lstat(Path(folder) / path).st_size
            except OSError:
                continue
        sizes.append([path, size])
    return sorted(sizes, key=lambda item: -item[1])[:NEW_FILES_SHOWN]


def frozen_tests(store, job, current=None):
    """{path: (task position, task id, approved hash)}: the test files among the files the job's
    checks named when they were frozen at approval (a named folder: its files then)."""
    out = {}
    for position, task in enumerate(store.tasks(job["id"]), 1):
        try:
            frozen = json.loads(task["check_files"] or "{}") if "check_files" in task.keys() else {}
        except ValueError:
            frozen = {}
        for path, digest in frozen.items():
            if is_test_file(path):
                if path not in out or task["id"] == current:
                    out[path] = (position, task["id"], digest)
    return out


def hash_all(folder, paths):
    return {path: file_hash(Path(folder) / path) for path in paths}


def changed_tests(task_id, tests, before, after):
    return [{"file": path, "task": position, "own": owner == task_id}
            for path, (position, owner, digest) in tests.items()
            if before[path] != after[path] or (owner == task_id and digest is not None and after[path] != digest)]


def task_text(store, job, task, number):
    """What the agent is sent: the job, this task, its criteria, how it will be checked, and
    that its own word is a claim. A later try adds why the previous one did not count."""
    from controller.memory import handover

    lines = [f"You are doing one task of a larger job, in the folder {path_from_key(job['workspace'])}.",
             handover(store, job["id"], task["id"])]
    if task["check_command"]:
        lines.append(f"Afterwards xframe runs this check in the folder: {task['check_command']}")
    else:
        lines.append("There is no check command: the user reviews your work.")
    lines.append("Do not mark anything as complete or accepted yourself: what you say about the result is "
                 "recorded as your claim, and the user decides.")
    if "team" in job.keys() and job["team"]:
        lines.append(REPORT_ASK)
    if number > 1:
        previous = store.attempts(task["id"])[-2]
        if previous["outcome"] == "interrupted" and store.worker_limit_hit(job["id"], previous["id"]):
            lines.append("Xframe stopped your previous turn at the worker token limit. Continue the work "
                         "from where you left off in this session.")
            return "\n".join(lines)
        review = next((r for r in reversed(store.reviews(task["id"])) if r["attempt_id"] == previous["id"]), None)
        who = {"supervisor": "the supervisor", "xframe": "xframe"}.get(review["by"], "the user") if review else ""
        lines.append(f"This is try {number}. The previous try "
                     + (f"was rejected by {who}: {review['note'] or '(no note)'}" if review
                        and review["decision"] == "reject" else f"ended as: {previous['outcome']}."))
        check = store.newest_check(previous["id"])
        if check and not check["summary"].startswith("exit 0"):
            lines.append(f"Its check failed:\n{check['summary'][-4000:]}")
    return "\n".join(lines)


def snapshot(folder, ignored=None):
    return folder_snapshot.snapshot(folder, ignored, file_limit=FOLDER_FILES,
                                    walk_seconds=WALK_SECONDS, snapshot_seconds=SNAPSHOT_SECONDS)


def changes(before, after):
    return folder_snapshot.changes(before, after, snapshot_seconds=SNAPSHOT_SECONDS)


def describe(path):
    return folder_snapshot.describe(path, hash_bytes=HASH_BYTES)


def check_folder(store, folder):
    """The resolved workspace and xframe's paths to leave out of the check's look."""
    return Path(folder).resolve(), folder_snapshot.ignored_paths(store.db, sessions.state_dir())


def workspace_fingerprint(folder, ignored):
    look = snapshot(folder, ignored)
    if look["kind"] != "walk":
        return None
    return folder_snapshot.fingerprint(look)


async def recheck(store, task, folder, ignored, checked):
    """Run the approved check on a finished try, with the same runner and test protection."""
    job = store.job(task["job_id"])
    tests = frozen_tests(store, job, task["id"])
    before = await asyncio.to_thread(hash_all, folder, tests)
    tampered = changed_tests(task["id"], tests, before, before)
    unknown = any(owner == task["id"] and digest is None for _, owner, digest in tests.values())
    if tampered or unknown:
        summary = "not run: a test file the check uses was changed" if tampered else (
            "not run: a test file has no approved hash")
    else:
        seconds = limit(store.db, "check_seconds")
        try:
            code, output, timed_out = await run_check(task["check_command"], folder, seconds)
        except OSError as exc:
            return "could not run the re-check\n" + redact.text(str(exc)), []
        summary = check_summary(code, output, timed_out, seconds)
        after = await asyncio.to_thread(hash_all, folder, tests)
        tampered = changed_tests(task["id"], tests, before, after)
        if code == 0 and checked:
            fresh = await asyncio.to_thread(workspace_fingerprint, folder, ignored)
            if fresh != checked:
                summary = "files changed during the re-check\n" + summary
    return summary, tampered


def check_summary(code, output, timed_out, seconds, interrupted=False):
    head = "interrupted" if interrupted else f"timed out after {seconds} s" if timed_out else f"exit {code}"
    return head + ("\n" + redact.text(output) if output else "")


# -- the check command -------------------------------------------------------------------
async def run_check(command, folder, seconds, on_start=None):
    """Run exactly this line in the folder, in its own process group that dies with xframe; when
    it ends (or its time is up) its whole group is killed. Its output goes to a temporary file,
    not a pipe, so something it left running cannot keep xframe waiting.
    Returns (exit code or None, output tail, timed out)."""
    with tempfile.TemporaryFile() as out:
        process = await asyncio.create_subprocess_exec(
            "/bin/sh", "-c", command, cwd=folder, stdin=subprocess.DEVNULL, stdout=out,
            stderr=subprocess.STDOUT, start_new_session=True, preexec_fn=die_with_parent)
        timed_out = False
        try:
            if on_start is not None:
                on_start(process)
            await asyncio.wait_for(process.wait(), seconds)
        except asyncio.TimeoutError:
            timed_out = True
        finally:
            kill_group(process.pid, signal.SIGKILL)  # nothing it started is left running
            if process.returncode is None:
                await process.wait()
        size = out.seek(0, os.SEEK_END)
        out.seek(max(0, size - CHECK_OUTPUT))
        output = out.read().decode("utf-8", "replace")
    return (None if timed_out else process.returncode), output, timed_out
