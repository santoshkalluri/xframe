"""One try of one task, end to end, with no screen code: start, note the folder, send the task
text in the task's own agent session (Workspace.send), enforce the time limit, file what the
agent said and what xframe saw, run the approved check, and hand the task to review.

It never decides that a task is complete: the agent's word is filed as a claim."""

import asyncio
import hashlib
import os
import signal
import subprocess
import tempfile
from pathlib import Path

import agents
from agents import base as events
from agents.base import die_with_parent, kill_group
import history
import redact
import sessions
from controller.policy import needs_user
from controller.store import hold_try_lock, limit
from sessions import ProtocolError
from textsafe import path_from_key
from workspace import SessionStarted, StoppedBeforeStart, Workspace

FOLDER_FILES = 5000            # files noted in a folder that is not a git repository
LISTED_FILES = 200             # changed files filed one by one; the rest are counted
HASH_BYTES = 50 << 20          # files larger than this are not hashed (said in the row)
CLAIM_CHARS = 20000
CHECK_OUTPUT = 20000           # the tail of a check's output that is kept
JOB_THREAD = sessions.JOB_THREAD


class TryRun:
    """runner = TryRun(store, task_id); async for event in runner.events(): ...
    runner.stop() stops it (outcome interrupted). After the loop: runner.attempt_id, .outcome."""

    def __init__(self, store, task_id):
        self.store, self.task_id = store, task_id
        self.attempt_id = None
        self.outcome = None
        self.ws = None
        self._stopping = False
        self._timed_out = False

    def stop(self):
        self._stopping = True
        if self.ws is not None:
            self.ws.interrupt()

    async def _time_limit(self, seconds):
        await asyncio.sleep(seconds)
        self._timed_out = True
        self.ws.interrupt()

    async def events(self):
        store = self.store
        task = store.task(self.task_id)
        job = store.job(task["job_id"])
        folder = path_from_key(job["workspace"])
        self.attempt_id = attempt_id = store.start_try(self.task_id)   # Refused / AlreadyRunning: nothing ran
        lock = hold_try_lock(store.db, attempt_id)
        ended, broke = False, ("interrupted", "the run was abandoned")
        try:
            before = await asyncio.to_thread(snapshot, folder)
            ws = self.ws = Workspace(store.db, folder)
            ws.agent = task["agent"]
            ws.entry_model, ws.entry_effort = "", ""          # the agent's own default model and effort
            ws.thread.id = f"{JOB_THREAD}{task['id']}"      # its own conversation: reached through the job
            if task["native_id"]:
                ws.session, ws.fresh = agents.get(task["agent"]).resume_session(task["native_id"]), False
            prompt = task_text(store, job, task, store.attempt(attempt_id)["number"])
            said, last, model, done, exit_event, why = "", "", None, None, None, ""
            watchdog = asyncio.create_task(self._time_limit(task["max_seconds"]))
            try:
                async for event in ws.send(prompt):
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
                    elif isinstance(event, events.Exit):
                        exit_event = event
                    yield event
            except StoppedBeforeStart:
                self._stopping = True
            except ProtocolError as exc:
                why = str(exc)                               # it never reached the agent
            finally:
                watchdog.cancel()
            last = said if said.strip() else last
            if self._timed_out:
                outcome = "timeout"
            elif self._stopping or (exit_event and exit_event.interrupted):
                outcome = "interrupted"
            elif why:
                outcome = "failed"
            else:
                outcome = {"completed": "ended", "failed": "failed", "crashed": "crashed"}.get(
                    history.outcome(exit_event.code if exit_event else None, False, done), "failed")
            await self._file_evidence(folder, before, last, outcome)
            if outcome == "ended":
                await self._run_check(folder)
            tokens = None
            if done and (done.tokens_in is not None or done.tokens_out is not None):
                tokens = (done.tokens_in or 0) + (done.tokens_out or 0)
            store.end_try(attempt_id, outcome, turn_id=ws.turn_id, model=model, tokens=tokens,
                          cost=done.cost if done else None, why=why)
            ended, self.outcome = True, outcome
        except Exception as exc:
            broke = ("failed", f"xframe could not finish the try: {exc}")
            raise
        finally:
            if not ended:                 # the caller stopped listening, or something broke
                try:
                    store.end_try(attempt_id, broke[0], turn_id=self.ws.turn_id if self.ws else None, why=broke[1])
                    self.outcome = broke[0]
                except Exception:
                    pass                  # recovery at the next start deals with it
            lock.close()

    async def _file_evidence(self, folder, before, last, outcome):
        store, attempt_id = self.store, self.attempt_id
        if last.strip():
            store.add_evidence(attempt_id, "claim", "agent_said", redact.text(last.strip())[:CLAIM_CHARS])
        else:
            store.add_evidence(attempt_id, "note", "xframe_saw", "The agent ended without a final message.")
        after = await asyncio.to_thread(snapshot, folder)
        if before.get("over") or after.get("over"):
            store.add_evidence(attempt_id, "note", "xframe_saw",
                               f"The folder has more than {FOLDER_FILES} files: changed files were not compared.")
            return
        changed = await asyncio.to_thread(changes, before, after)
        for path in changed[:LISTED_FILES]:
            summary, digest = await asyncio.to_thread(describe, Path(after["root"]) / path)
            store.add_evidence(attempt_id, "file", "xframe_saw", summary,
                               location=os.path.relpath(Path(after["root"]) / path, folder), hash=digest)
        if len(changed) > LISTED_FILES:
            store.add_evidence(attempt_id, "note", "xframe_saw",
                               f"{len(changed) - LISTED_FILES} more changed files are not listed "
                               f"(at most {LISTED_FILES} are).")

    async def _run_check(self, folder):
        task = self.store.task(self.task_id)
        if not task["check_command"]:
            return
        if needs_user("run check") and not self.store.check_is_approved(task):
            self.store.add_evidence(self.attempt_id, "note", "xframe_saw",
                                    "The check command was not run: this text was not approved.")
            return
        seconds = limit(self.store.db, "check_seconds")
        code, output, timed_out = await run_check(task["check_command"], folder, seconds)
        head = f"timed out after {seconds} s" if timed_out else f"exit {code}"
        self.store.add_evidence(self.attempt_id, "check", "xframe_saw",
                                head + ("\n" + redact.text(output) if output else ""),
                                location=task["check_command"])


def task_text(store, job, task, number):
    """What the agent is sent: the job, this task, its criteria, how it will be checked, and
    that its own word is a claim. A later try adds why the previous one did not count."""
    lines = [f"You are doing one task of a larger job, in the folder {path_from_key(job['workspace'])}.",
             f"The job: {job['description']}"]
    if job["constraints"]:
        lines.append(f"Constraints: {job['constraints']}")
    lines.append(f"Your task: {task['description']}")
    if task["criteria"] or job["criteria"]:
        lines.append(f"It is done when: {task['criteria'] or job['criteria']}")
    if task["check_command"]:
        lines.append(f"Afterwards xframe runs this check in the folder: {task['check_command']}")
    else:
        lines.append("There is no check command: the user reviews your work.")
    lines.append("Do not mark anything as complete or accepted yourself: what you say about the result is "
                 "recorded as your claim, and the user decides.")
    if number > 1:
        previous = store.attempts(task["id"])[-2]
        review = next((r for r in reversed(store.reviews(task["id"])) if r["attempt_id"] == previous["id"]), None)
        lines.append(f"This is try {number}. The previous try "
                     + (f"was rejected by the user: {review['note'] or '(no note)'}" if review
                        and review["decision"] == "reject" else f"ended as: {previous['outcome']}."))
        check = next((e for e in store.evidence(previous["id"]) if e["kind"] == "check"), None)
        if check and not check["summary"].startswith("exit 0"):
            lines.append(f"Its check failed:\n{check['summary'][-4000:]}")
    return "\n".join(lines)


# -- what changed in the folder ------------------------------------------------------------
def _git(folder, *args):
    result = subprocess.run(["git", "-C", str(folder), *args], capture_output=True, timeout=30,
                            stdin=subprocess.DEVNULL)
    return result.stdout if result.returncode == 0 else None


def _stat(path):
    try:
        info = os.lstat(path)
        return (info.st_size, info.st_mtime_ns)
    except OSError:
        return None


def snapshot(folder):
    """The folder's files now. A git repository: the files git status lists (with size and time)
    and HEAD. Otherwise every file's size and time, up to FOLDER_FILES (over: {"over": True})."""
    top = _git(folder, "rev-parse", "--show-toplevel")
    if top:
        root = top.decode().strip()
        head = (_git(folder, "rev-parse", "HEAD") or b"").decode().strip() or None
        listed = (_git(folder, "status", "--porcelain=v1", "-z", "--untracked-files=all") or b"").split(b"\0")
        files, skip = {}, False
        for entry in listed:
            if skip:                          # the old name of a rename
                files[entry.decode("utf-8", "replace")] = _stat(Path(root) / entry.decode("utf-8", "replace"))
                skip = False
                continue
            if len(entry) < 4:
                continue
            name = entry[3:].decode("utf-8", "replace")
            files[name] = _stat(Path(root) / name)
            skip = entry[:1] in (b"R", b"C")
        return {"git": True, "root": root, "head": head, "files": files}
    files = {}
    for base, dirs, names in os.walk(folder):
        dirs[:] = [d for d in dirs if d != ".git"]
        for name in names:
            full = Path(base) / name
            files[str(full.relative_to(folder))] = _stat(full)
            if len(files) > FOLDER_FILES:
                return {"git": False, "root": str(folder), "files": {}, "over": True}
    return {"git": False, "root": str(folder), "files": files}


def changes(before, after):
    """Paths (relative to after["root"]) that are new, gone or different."""
    names = set(before["files"]) | set(after["files"])
    if after["git"] and not before["git"]:
        names -= set(before["files"])          # the folder became a repository: compare its list only
    changed = {n for n in names if before["files"].get(n) != after["files"].get(n)}
    if after.get("git") and before.get("git") and before["head"] and after["head"] \
            and before["head"] != after["head"]:
        committed = _git(after["root"], "diff", "--name-only", "-z", before["head"], after["head"]) or b""
        changed |= {n.decode("utf-8", "replace") for n in committed.split(b"\0") if n}
    return sorted(changed)


def describe(path):
    """(summary, sha256 or None) for one changed file."""
    try:
        size = os.lstat(path).st_size
    except OSError:
        return "deleted", None
    if size > HASH_BYTES:
        return f"changed, {size} bytes: too large to hash (over {HASH_BYTES >> 20} MB)", None
    digest = hashlib.sha256()
    try:
        with open(path, "rb") as handle:
            for chunk in iter(lambda: handle.read(1 << 20), b""):
                digest.update(chunk)
    except OSError as exc:
        return f"changed, could not be read: {exc.strerror or exc}", None
    return f"changed, {size} bytes", digest.hexdigest()


# -- the check command -------------------------------------------------------------------
async def run_check(command, folder, seconds):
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
