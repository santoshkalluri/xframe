"""The book of Phase 2 jobs: tables, the allowed state changes, tries, needs, evidence, reviews.

Every change and its `job_events` row are written in ONE transaction: both or neither. Listeners
hear about changes after the commit, never inside it. Nothing here starts an agent or draws.
The Phase 1 job cards (table `tasks`) are not touched.
"""

import asyncio
import fcntl
import hashlib
import json
import os
import re
import shlex
import sqlite3
import stat
import struct
import time
from contextlib import contextmanager, nullcontext
from pathlib import Path

import agents
from agents.base import token_total, valid_token_count
import history
import sessions
from controller.policy import needs_user
from textsafe import one_line, path_from_key, path_key, stored

SCHEMA = """
CREATE TABLE IF NOT EXISTS jobs (
    id INTEGER PRIMARY KEY, description TEXT NOT NULL, workspace TEXT NOT NULL,
    constraints TEXT NOT NULL DEFAULT '', criteria TEXT NOT NULL DEFAULT '',
    state TEXT NOT NULL DEFAULT 'draft' CHECK (state IN ('draft','active','done','cancelled')),
    created REAL NOT NULL, changed REAL NOT NULL);
CREATE TABLE IF NOT EXISTS job_tasks (
    id INTEGER PRIMARY KEY, job_id INTEGER NOT NULL REFERENCES jobs(id), position INTEGER NOT NULL,
    description TEXT NOT NULL, agent TEXT NOT NULL, priority INTEGER NOT NULL DEFAULT 0,
    criteria TEXT NOT NULL DEFAULT '',
    check_command TEXT, check_approved TEXT,
    state TEXT NOT NULL DEFAULT 'pending' CHECK (state IN ('pending','ready','running','blocked',
        'awaiting_review','completed','failed','interrupted','cancelled')),
    max_tries INTEGER NOT NULL CHECK (max_tries > 0), max_seconds INTEGER NOT NULL CHECK (max_seconds > 0),
    native_id TEXT, changed REAL NOT NULL);
CREATE TABLE IF NOT EXISTS task_needs (
    task_id INTEGER NOT NULL REFERENCES job_tasks(id), needs_id INTEGER NOT NULL REFERENCES job_tasks(id),
    PRIMARY KEY (task_id, needs_id), CHECK (task_id <> needs_id));
CREATE TABLE IF NOT EXISTS attempts (
    id INTEGER PRIMARY KEY, task_id INTEGER NOT NULL REFERENCES job_tasks(id), number INTEGER NOT NULL,
    workspace TEXT NOT NULL, agent TEXT NOT NULL, model TEXT, native_id TEXT,
    turn_id INTEGER REFERENCES turns(id), started REAL NOT NULL, finished REAL,
    outcome TEXT NOT NULL CHECK (outcome IN ('running','ended','failed','crashed','interrupted','timeout')),
    tokens INTEGER, cost REAL,
    UNIQUE (task_id, number));
CREATE UNIQUE INDEX IF NOT EXISTS one_try_per_task ON attempts(task_id) WHERE outcome = 'running';
CREATE UNIQUE INDEX IF NOT EXISTS one_try_per_folder ON attempts(workspace) WHERE outcome = 'running';
CREATE TABLE IF NOT EXISTS evidence (
    id INTEGER PRIMARY KEY, job_id INTEGER NOT NULL, task_id INTEGER NOT NULL,
    attempt_id INTEGER REFERENCES attempts(id), stamp REAL NOT NULL,
    kind TEXT NOT NULL CHECK (kind IN ('claim','check','file','note')),
    source TEXT NOT NULL CHECK (source IN ('agent_said','xframe_saw','verified')),
    summary TEXT NOT NULL, location TEXT, hash TEXT);
CREATE TABLE IF NOT EXISTS reviews (
    id INTEGER PRIMARY KEY, task_id INTEGER NOT NULL REFERENCES job_tasks(id),
    attempt_id INTEGER NOT NULL REFERENCES attempts(id),
    decision TEXT NOT NULL CHECK (decision IN ('accept','reject')), note TEXT NOT NULL DEFAULT '',
    "by" TEXT NOT NULL, stamp REAL NOT NULL);
CREATE TABLE IF NOT EXISTS job_events (
    id INTEGER PRIMARY KEY, stamp REAL NOT NULL, job_id INTEGER, task_id INTEGER, attempt_id INTEGER,
    kind TEXT NOT NULL, source TEXT NOT NULL CHECK (source IN ('user','xframe','agent')),
    payload TEXT NOT NULL DEFAULT '{}');
CREATE INDEX IF NOT EXISTS job_events_job ON job_events(job_id, id);
CREATE INDEX IF NOT EXISTS job_tasks_job ON job_tasks(job_id, position);
CREATE INDEX IF NOT EXISTS evidence_job_id ON evidence(job_id, id);
CREATE INDEX IF NOT EXISTS evidence_attempt ON evidence(attempt_id, id);
CREATE TABLE IF NOT EXISTS job_worker_limits (
    job_id INTEGER PRIMARY KEY REFERENCES jobs(id), tokens INTEGER NOT NULL CHECK(tokens > 0));
"""

# The picture of a task's life (docs/PHASE2-PLAN.md section 5). Nothing else is allowed.
FINISHED = ("completed", "cancelled")
ALLOWED = {
    ("pending", "ready"), ("pending", "blocked"),
    ("ready", "running"), ("ready", "blocked"),
    ("ready", "pending"),                      # the owner added a need that is not completed yet
    ("blocked", "pending"),
    ("running", "awaiting_review"), ("running", "failed"), ("running", "interrupted"),
    ("awaiting_review", "completed"), ("awaiting_review", "failed"),
    ("failed", "ready"), ("interrupted", "ready"),
    *((state, "cancelled") for state in ("pending", "ready", "blocked", "awaiting_review", "failed",
                                         "interrupted")),
}
EVENT_FOR = {"pending": "task.pending", "ready": "task.ready", "running": "task.started",
             "awaiting_review": "task.review", "completed": "task.completed", "failed": "task.failed",
             "interrupted": "task.interrupted", "blocked": "task.blocked", "cancelled": "task.cancelled"}

# Limits, from the settings table; each task keeps the ones it was made with.
LIMITS = {"tries": ("jobs.tries_per_task", 3), "seconds": ("jobs.seconds_per_try", 1800),
          "running": ("jobs.running_at_once", 1), "check_seconds": ("jobs.check_seconds", 600)}

TOKEN_STOP = "worker.limit.hit"
# The stop is a reason for an interrupted attempt. It stays in history and costs no try.
CHARGED_TRY = f"""NOT EXISTS (
    SELECT 1 FROM job_events e WHERE e.job_id=t.job_id AND e.attempt_id=a.id AND e.kind='{TOKEN_STOP}'
)"""


class Refused(Exception):
    """A change that is not allowed. The text says why, plainly."""


class AlreadyRunning(Refused):
    """A try already holds the task or folder."""


class FolderOccupied(Refused):
    """An approved job already owns this folder."""


class VerificationRefused(Refused):
    def __init__(self, task_id, status, reason):
        super().__init__(f"Task {task_id} needs review: {reason}.")
        self.status, self.reason = status, reason


def limit(db, name):
    key, default = LIMITS[name]
    try:
        value = int(sessions.setting(db, key, default))
    except (TypeError, ValueError):
        return default
    return value if value > 0 else default


def initialize(db):
    """The Phase 2 tables, in the same database file. A file that already holds data is backed
    up first (sessions.backup), the first time only."""
    has_jobs = db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='jobs'").fetchone()
    if not has_jobs and any(db.execute(f"SELECT 1 FROM {name} LIMIT 1").fetchone()
                            for (name,) in db.execute("SELECT name FROM sqlite_master WHERE type='table'"
                                                      " AND name NOT LIKE 'sqlite_%'").fetchall()):
        db.commit()
        sessions.backup(db, "jobs")
    sessions.initialize(db)                  # settings (the limits) and sessions
    history.initialize(db)                   # turns (a try links to its turn)
    db.executescript(SCHEMA)
    db.execute("BEGIN IMMEDIATE")
    # Team mode (version 1): new columns only, no table rebuilt; old jobs need none of them.
    for table, columns in TEAM_COLUMNS.items():
        have = {row[1] for row in db.execute(f"PRAGMA table_info({table})")}
        for name in columns:
            if name not in have:
                db.execute(f"ALTER TABLE {table} ADD COLUMN {name} TEXT")
    db.commit()


TEAM_COLUMNS = {
    "evidence": ("record_digest", "checked_workspace", "recheck"),
    "reviews": ("verification",),
    "jobs": ("team", "summary", "archived"),
    "job_tasks": ("model", "why", "check_files"),          # the worker's model, the reason, the check's files frozen
    "attempts": ("report", "tampered", "advice",           # the worker's report; tests it changed; the supervisor's advice
                 "machines", "disk"),                      # containers/VMs it left running; its disk use, new files
}


def evidence_digest(row):
    fields = ("id", "job_id", "task_id", "attempt_id", "stamp", "kind", "source", "summary", "location", "hash")
    values = [row[key] for key in fields]
    if row["checked_workspace"] is not None or row["recheck"] is not None:
        values.extend((row["checked_workspace"], row["recheck"]))
    data = json.dumps(values, ensure_ascii=True, separators=(",", ":"))
    return hashlib.sha256(data.encode("ascii")).hexdigest()


def evidence_integrity(row):
    if not row["record_digest"]:
        return "no stored digest"
    return "matches" if evidence_digest(row) == row["record_digest"] else "mismatch"


# What counts as a test file (kept short, in one place). A check also names product files
# (form.html, hello.py) that later tasks must edit; changing those is honest work, not flagged.
TEST_NAMES = ("test_*.py", "*_test.*", "*.test.*", "*.spec.*", "conftest.py")
TEST_FOLDERS = ("tests", "test", "__tests__")


def is_test_file(path):
    from fnmatch import fnmatch
    from pathlib import PurePosixPath
    parts = PurePosixPath(path).parts
    return bool(parts) and (any(fnmatch(parts[-1], name) for name in TEST_NAMES)
                            or any(part in TEST_FOLDERS for part in parts[:-1]))


def file_hash(path, root):
    """Hash a regular file inside the job folder. Keep missing and unreadable apart."""
    try:
        path.resolve().relative_to(root)
        if not stat.S_ISREG(path.stat().st_mode):
            return "missing"
        with path.open("rb") as handle:
            return hashlib.file_digest(handle, "sha256").hexdigest()
    except (FileNotFoundError, NotADirectoryError, RuntimeError, ValueError):
        return "missing"
    except OSError:
        return None


CHECK_INTERPRETERS = {"sh", "bash", "dash", "python", "python3", "node", "ruby", "perl"}
CHECK_TOKEN = re.compile(r"""(?P<space>[ \t]+|\\\n)
    |(?P<comment>\#[^\n]*)
    |(?P<redirect>[0-9]*(?:<<-?|<>|<&|>&|>>|>\||[<>]))
    |(?P<separator>[;&|()\n])
    |(?P<word>(?:'[^']*'|"(?:\\.|[^"\\])*"|\\.|[^ \t\n;&|()<>'"\\`])+)""", re.VERBOSE | re.DOTALL)


def executed_check_paths(folder, command):
    """Find literal program and interpreter script paths without running the shell."""
    root = Path(folder).resolve()
    paths = set()
    program = None
    script = redirect = False
    offset = 0
    while offset < len(command):
        token = CHECK_TOKEN.match(command, offset)
        if token is None:
            break
        offset = token.end()
        kind, raw = token.lastgroup, token[0]
        if kind == "separator":
            program = None
            script = redirect = False
        elif kind == "redirect":
            if "<<" in raw:      # a here-document's body is not a list of commands
                break
            redirect = True
        elif kind == "word":
            if redirect:
                redirect = False
                continue
            word = shlex.split(raw)[0]
            if program is None:
                if (raw in {"!", "{", "if", "then", "elif", "else", "while", "until", "do"}
                        or re.match(r"[A-Za-z_][A-Za-z_0-9]*=", raw)):
                    continue
                program = word
                script = Path(word).name in CHECK_INTERPRETERS
                if "/" not in word:
                    continue       # bare commands are looked up on PATH
            elif script:
                if word == "--":
                    continue
                script = False
                if not word or word.startswith("-"):
                    continue       # for example, python -m or sh -c
            else:
                continue
            path = root / word
            if path.is_relative_to(root):
                paths.add(str(path.relative_to(root)))
    return paths


def files_named(folder, command, cap=200):
    """Freeze existing programs, interpreter scripts, and named test files."""
    command = command or ""
    root = Path(folder).resolve()
    out = {}

    def add(path):
        digest = file_hash(path, root)
        if digest != "missing":
            out[str(path.relative_to(root))] = digest

    for path in sorted(executed_check_paths(root, command)):
        add(root / path)

    # Keep the existing scan for named test files and directories.
    try:
        words = shlex.split(command)
    except ValueError:
        words = command.split()

    for word in words:
        if not word or word.startswith("-") or word in {"&&", "||", ";", "&", "|", "<", ">", ">>", "(", ")"}:
            continue
        try:
            path = root / word
            relative = str(path.relative_to(root))
            path.resolve().relative_to(root)
        except (OSError, RuntimeError, ValueError):
            continue
        if path.is_dir():
            # The existing named-directory limit does not apply to explicit files.
            count = 0
            for inner in sorted(path.rglob("*")):
                if count >= cap:
                    break
                if inner.is_file() and ".git" not in inner.parts:
                    count += 1
                    if is_test_file(str(inner.relative_to(root))):
                        add(inner)
        elif is_test_file(relative):
            add(path)
    return out


class Store:
    """The jobs in one database. Use open() so that stale tries are dealt with first."""

    def __init__(self, db):
        self.db = db
        initialize(db)
        self.listeners = []
        self._depth = 0
        self._refreshing = False
        self._heard = []          # events of the open transaction, told to listeners after its commit
        self.check_processes = {}  # attempt id -> the local check group leader

    # -- transactions and the notifier ----------------------------------------------------
    @contextmanager
    def _tx(self):
        """One transaction. Nested calls join the outer one; the outer one commits or rolls back."""
        outer = self._depth == 0
        if outer:
            if self.db.in_transaction:
                self.db.commit()
            self.db.execute("BEGIN IMMEDIATE")
        self._depth += 1
        try:
            yield
        except BaseException:
            self._depth -= 1
            if outer:
                self.db.rollback()
                self._heard = []
            raise
        self._depth -= 1
        if outer:
            self.db.commit()
            heard, self._heard = self._heard, []
            self._tell(heard)

    def listen(self, listener):
        """listener(events) after each commit; events are dicts like the job_events rows."""
        self.listeners.append(listener)

    def _tell(self, heard):
        if not heard:
            return
        for listener in list(self.listeners):
            try:
                listener(heard)
            except Exception:
                pass                   # a broken listener never breaks the book

    def _event(self, kind, source, job_id=None, task_id=None, attempt_id=None, **payload):
        row = {"stamp": time.time(), "job_id": job_id, "task_id": task_id, "attempt_id": attempt_id,
               "kind": kind, "source": source, "payload": payload}
        self.db.execute("INSERT INTO job_events(stamp, job_id, task_id, attempt_id, kind, source, payload) "
                        "VALUES (?, ?, ?, ?, ?, ?, ?)",
                        stored((row["stamp"], job_id, task_id, attempt_id, kind, source, json.dumps(payload))))
        self._heard.append(row)

    # -- reading ---------------------------------------------------------------------------
    def _rows(self, sql, args=()):
        cursor = self.db.cursor()
        cursor.row_factory = sqlite3.Row
        return cursor.execute(sql, args).fetchall()

    def _row(self, sql, args=()):
        rows = self._rows(sql, args)
        return rows[0] if rows else None

    def job(self, job_id):
        return self._row("SELECT * FROM jobs WHERE id=?", (job_id,))

    def active_job_in(self, workspace):
        root = Path(workspace).resolve()
        # Resolve stored paths too, for jobs saved before same-folder approvals were refused.
        return next((job for job in self._rows("SELECT * FROM jobs WHERE state='active' ORDER BY id DESC")
                     if Path(path_from_key(job["workspace"])).resolve() == root), None)

    def jobs(self, *, archived=None):
        where = "" if archived is None else (" WHERE archived IS NOT NULL" if archived else " WHERE archived IS NULL")
        return self._rows("SELECT * FROM jobs" + where + " ORDER BY id")

    def archive_job(self, job_id, archived):
        with self._tx():
            job = self.job(job_id)
            if job is None or job["state"] not in ("done", "cancelled"):
                raise Refused("Only a closed job can be archived.")
            if bool(job["archived"]) != archived:
                stamp = time.time() if archived else None
                self.db.execute("UPDATE jobs SET archived=? WHERE id=?", (stamp, job_id))
                self._event("job.archived" if archived else "job.restored", "user", job_id)

    def listed_jobs(self):
        return self._rows(
            "SELECT j.id,j.description,j.workspace,j.state,count(t.id) AS total,"
            "coalesce(sum(t.state='completed'),0) AS accepted,"
            "coalesce(max(t.state IN ('awaiting_review','interrupted','failed')),0) AS waits "
            "FROM jobs j LEFT JOIN job_tasks t ON t.job_id=j.id WHERE j.archived IS NULL "
            "GROUP BY j.id ORDER BY j.id DESC")

    def task(self, task_id):
        return self._row("SELECT * FROM job_tasks WHERE id=?", (task_id,))

    def tasks(self, job_id):
        return self._rows("SELECT * FROM job_tasks WHERE job_id=? ORDER BY position, id", (job_id,))

    def needs(self, task_id):
        return [row[0] for row in self.db.execute("SELECT needs_id FROM task_needs WHERE task_id=? "
                                                  "ORDER BY needs_id", (task_id,))]

    def attempts(self, task_id):
        return self._rows("SELECT * FROM attempts WHERE task_id=? ORDER BY number", (task_id,))

    def attempt(self, attempt_id):
        return self._row("SELECT * FROM attempts WHERE id=?", (attempt_id,))

    def tries_used(self, task_id):
        """Tries that count against the limit: the ones that reached the agent (they have a
        turn) and the one running now, except attempts stopped by the worker token limit."""
        return self.db.execute(f"SELECT COUNT(*) FROM attempts a JOIN job_tasks t ON t.id=a.task_id "
                               f"WHERE t.id=? AND (a.outcome='running' OR (a.turn_id IS NOT NULL "
                               f"AND (a.outcome!='interrupted' OR {CHARGED_TRY})))", (task_id,)).fetchone()[0]

    def newest_attempt(self, task_id):
        return self._row("SELECT * FROM attempts WHERE task_id=? ORDER BY number DESC LIMIT 1", (task_id,))

    def prior_token_stops(self, task_id, number):
        return self.db.execute(f"SELECT count(*) FROM attempts a JOIN job_tasks t ON t.id=a.task_id "
                               f"WHERE t.id=? AND a.number<? AND a.outcome='interrupted' AND NOT ({CHARGED_TRY})",
                               (task_id, number)).fetchone()[0]

    def evidence(self, attempt_id):
        return self._rows("SELECT * FROM evidence WHERE attempt_id=? ORDER BY id", (attempt_id,))

    def recent_evidence(self, job_id, before=None):
        sql = "SELECT id,kind,source,substr(summary,1,150) AS summary,location FROM evidence WHERE job_id=?"
        if before is None:
            return self._rows(sql + " ORDER BY id DESC LIMIT 13", (job_id,))
        return self._rows(sql + " AND id<? ORDER BY id DESC LIMIT 13", (job_id, before))

    def evidence_record(self, job_id, record_id):
        return self._row("SELECT * FROM evidence WHERE job_id=? AND id=?", (job_id, record_id))

    def reviews(self, task_id):
        return self._rows("SELECT * FROM reviews WHERE task_id=? ORDER BY id", (task_id,))

    def events(self, job_id):
        return self._rows("SELECT * FROM job_events WHERE job_id=? ORDER BY id", (job_id,))

    @staticmethod
    def check_is_approved(task):
        """Approved means: the command is exactly the text the user approved."""
        return bool(task["check_command"]) and task["check_approved"] == task["check_command"]

    def _get_task(self, task_id):
        task = self.task(task_id)
        if task is None:
            raise Refused(f"There is no task {task_id}.")
        return task

    def _open_job(self, job_id):
        job = self.job(job_id)
        if job is None:
            raise Refused(f"There is no job {job_id}.")
        if job["state"] not in ("draft", "active"):
            raise Refused(f"Job {job_id} is {job['state']}: its tasks cannot be changed.")
        return job

    # -- the one function that changes a task's state ---------------------------------------
    def move(self, task_id, to, source="user", **payload):
        """Change a task's state, with its event, in one transaction. Refuses every change that
        is not in the picture, and the ones whose proof is missing: `running` needs its running
        try, `awaiting_review` its ended try, `completed` an accept for the newest try."""
        with self._tx():
            self._move(task_id, to, source, **payload)

    def _move(self, task_id, to, source, **payload):
        task = self._get_task(task_id)
        if (task["state"], to) not in ALLOWED:
            raise Refused(f"Task {task_id} cannot go from {task['state']} to {to}.")
        newest = self.newest_attempt(task_id)
        if to == "running" and not (newest and newest["outcome"] == "running"):
            raise Refused(f"Task {task_id} has no running try.")
        if to == "awaiting_review" and not (newest and newest["outcome"] == "ended"):
            raise Refused(f"Task {task_id}: only an ended try leads to review.")
        if to == "completed" and not (newest and self.db.execute(
                "SELECT 1 FROM reviews WHERE attempt_id=? AND decision='accept'", (newest["id"],)).fetchone()):
            raise Refused(f"Task {task_id}: only the user's accept of its newest try completes it.")
        changed = self.db.execute("UPDATE job_tasks SET state=?, changed=? WHERE id=? AND state=?",
                                  (to, time.time(), task_id, task["state"])).rowcount
        if changed != 1:
            raise Refused(f"Task {task_id} changed meanwhile.")
        self._event(EVENT_FOR[to], source, task["job_id"], task_id,
                    newest["id"] if newest and to in ("running", "awaiting_review", "completed", "failed",
                                                      "interrupted") else None,
                    **{"from": task["state"], **payload})
        if to in ("completed", "failed", "cancelled", "ready", "interrupted") and not self._refreshing:
            self._refresh(task["job_id"])

    def _refresh(self, job_id):
        """Needs decide: all completed -> ready; one failed or cancelled -> blocked; else pending.
        A job whose tasks are all finished is done."""
        job = self.job(job_id)
        if job["state"] != "active":
            return
        self._refreshing = True
        try:
            self._refresh_tasks(job_id)
        finally:
            self._refreshing = False
        states = [t["state"] for t in self.tasks(job_id)]
        team = job["team"] if "team" in job.keys() else None
        if team and states and all(s == "completed" for s in states):
            return                                      # a team job ends when the owner accepts it (finish_job)
        if states and all(s in FINISHED for s in states):
            self.db.execute("UPDATE jobs SET state='done', changed=? WHERE id=?", (time.time(), job_id))
            self._event("job.done", "xframe", job_id)

    def _refresh_tasks(self, job_id):
        for task_id in [t["id"] for t in self.tasks(job_id)]:
            task = self.task(task_id)                 # read now: an earlier move may have changed it
            if task["state"] not in ("pending", "ready", "blocked"):
                continue
            states = [self.task(n)["state"] for n in self.needs(task["id"])]
            if any(s in ("failed", "cancelled") for s in states):
                target = "blocked"
            elif all(s == "completed" for s in states):
                target = "ready"
            else:
                target = "pending"
            if target == task["state"]:
                continue
            if task["state"] == "blocked" and target == "ready":
                self._move(task["id"], "pending", "xframe")
            self._move(task["id"], target, "xframe")

    # -- jobs and tasks --------------------------------------------------------------------
    def create_job(self, description, workspace, tasks, constraints="", criteria="", by="user", team=None):
        """A job (draft) with its tasks (pending). tasks: dicts with description, agent, and
        optionally after (positions, 0-based), check, criteria, priority. All or nothing."""
        if not tasks:
            raise Refused("A job needs at least one task.")
        with self._tx():
            now = time.time()
            job_id = self.db.execute(
                "INSERT INTO jobs(description, workspace, constraints, criteria, state, created, changed) "
                "VALUES (?, ?, ?, ?, 'draft', ?, ?)",
                stored((description, path_key(workspace), constraints, criteria, now, now))).lastrowid
            if team:
                self.db.execute("UPDATE jobs SET team=? WHERE id=?", (json.dumps(team), job_id))
            self._event("job.created", "user", job_id, by=by, **({"team": team} if team else {}))
            ids = [self._add_task(job_id, t["description"], t["agent"], t.get("check"), t.get("criteria", ""),
                                  t.get("priority", 0), by, t.get("model"), t.get("why")) for t in tasks]
            for index, task in enumerate(tasks):
                for after in task.get("after", ()):
                    if not (isinstance(after, int) and 0 <= after < len(ids)):
                        raise Refused(f"Task {index + 1} comes after a task that is not in the list.")
                    self._add_need(ids[index], ids[after], by)
            if needs_user("approve list"):
                self._event("approval.asked", "xframe", job_id, what="approve list")
        return job_id

    def approve_job(self, job_id, by):
        """The user approves the list (this also approves each task's check command as written
        now). The job becomes active; tasks whose needs are met become ready."""
        if needs_user("approve list") and not by:
            raise Refused("Approving a list needs the name of who approved it.")
        with self._tx():
            job = self.job(job_id)
            if job is None or job["state"] != "draft":
                raise Refused(f"Job {job_id} is not waiting for approval.")
            folder = Path(path_from_key(job["workspace"])).resolve()
            other = self.active_job_in(folder)
            if other is not None:
                raise FolderOccupied(f"Job #{other['id']} ({one_line(other['description'])}) is already open in this folder.")
            self.db.execute("UPDATE job_tasks SET check_approved=check_command WHERE job_id=? "
                            "AND check_command IS NOT NULL", (job_id,))
            self._freeze_checks(job)
            self.db.execute("UPDATE jobs SET state='active', workspace=?, changed=? WHERE id=?",
                            (path_key(folder), time.time(), job_id))
            self._event("approval.given", "user", job_id, what="approve list", by=by)
            self._event("job.active", "user", job_id, by=by)
            self._refresh(job_id)

    def _freeze_checks(self, job, task_id=None):
        """Save the approved files for each check."""
        folder = path_from_key(job["workspace"])
        for task in self.tasks(job["id"]):
            if task["check_command"] and (task_id is None or task["id"] == task_id):
                self.db.execute("UPDATE job_tasks SET check_files=? WHERE id=?",
                                (json.dumps(files_named(folder, task["check_command"])), task["id"]))

    def add_task(self, job_id, description, agent, after=(), check=None, criteria="", priority=0, by="user",
                 model=None, why=None):
        """The owner adds a task to an open job (or, for his words, the supervisor of a team job).
        A check command added to an active job waits for its own approval."""
        with self._tx():
            job = self._open_job(job_id)
            task_id = self._add_task(job_id, description, agent, check, criteria, priority, by, model, why)
            for needs_id in after:
                self._add_need(task_id, needs_id, by)
            if check and job["state"] == "active" and needs_user("run check"):
                self._event("approval.asked", "xframe", job_id, task_id, what="run check", command=check)
            self._refresh(job_id)
        return task_id

    def _add_task(self, job_id, description, agent, check, criteria, priority, by, model=None, why=None):
        if not (description or "").strip():
            raise Refused("A task needs a description.")
        if not agents.known(agent):
            raise Refused(f"There is no agent called {agent!r} (known: {', '.join(agents.ids())}).")
        position = self.db.execute("SELECT COALESCE(MAX(position), 0) + 1 FROM job_tasks WHERE job_id=?",
                                   (job_id,)).fetchone()[0]
        task_id = self.db.execute(
            "INSERT INTO job_tasks(job_id, position, description, agent, priority, criteria, check_command, "
            "state, max_tries, max_seconds, changed) VALUES (?, ?, ?, ?, ?, ?, ?, 'pending', ?, ?, ?)",
            stored((job_id, position, description.strip(), agent, int(priority or 0), criteria or "",
                    (check or "").strip() or None, limit(self.db, "tries"), limit(self.db, "seconds"),
                    time.time()))).lastrowid
        if model is not None or why:
            self.db.execute("UPDATE job_tasks SET model=?, why=? WHERE id=?", stored((model, why, task_id)))
        self._event("task.created", "user", job_id, task_id, by=by, position=position,
                    **({"model": model} if model is not None else {}))
        return task_id

    def approve_additions(self, job_id, tasks, previous_count, by):
        """Commit the displayed additions, their dependencies and check approvals together."""
        with self._tx():
            job = self._open_job(job_id)
            previous = self.tasks(job_id)
            if (job["state"] != "active" or len(previous) != previous_count
                    or any(t["state"] != "completed" for t in previous)):
                raise Refused("The job changed while this additional plan was open.")
            ids = [self.add_task(job_id, t["description"], t["agent"], check=t["check"],
                                 criteria=t.get("criteria", ""), model=t.get("model"), why=t.get("why"), by=by)
                   for t in tasks]
            for task_id, task in zip(ids, tasks):
                for dependency in task["after"]:
                    self.add_need(task_id, ids[dependency], by=by)
                if task["check"]:
                    self.approve_check(task_id, by=by)

    CHANGEABLE = ("description", "agent", "criteria", "check_command", "priority", "model")

    def change_task(self, task_id, by="user", **fields):
        """The owner changes a task that is not running or finished. A changed check command is
        no longer the approved text, so it is not run until approved again."""
        unknown = set(fields) - set(self.CHANGEABLE)
        if unknown:
            raise Refused(f"These cannot be changed: {', '.join(sorted(unknown))}.")
        with self._tx():
            task = self._get_task(task_id)
            self._open_job(task["job_id"])
            if task["state"] in ("running", *FINISHED):
                raise Refused(f"Task {task_id} is {task['state']}: it cannot be changed now.")
            if "agent" in fields and not agents.known(fields["agent"]):
                raise Refused(f"There is no agent called {fields['agent']!r}.")
            if "check_command" in fields:
                fields["check_command"] = (fields["check_command"] or "").strip() or None
            for name, value in fields.items():
                self.db.execute(f"UPDATE job_tasks SET {name}=?, changed=? WHERE id=?",
                                stored((value, time.time(), task_id)))
            self._event("task.changed", "user", task["job_id"], task_id, by=by, fields=fields)
            if fields.get("check_command") and fields["check_command"] != task["check_approved"] \
                    and needs_user("run check"):
                self._event("approval.asked", "xframe", task["job_id"], task_id, what="run check",
                            command=fields["check_command"])

    def approve_check(self, task_id, by):
        if needs_user("run check") and not by:
            raise Refused("Approving a check needs the name of who approved it.")
        with self._tx():
            task = self._get_task(task_id)
            if not task["check_command"]:
                raise Refused(f"Task {task_id} has no check command.")
            self.db.execute("UPDATE job_tasks SET check_approved=check_command, changed=? WHERE id=?",
                            (time.time(), task_id))
            self._freeze_checks(self.job(task["job_id"]), task_id)
            self._event("approval.given", "user", task["job_id"], task_id, what="run check",
                        command=task["check_command"], by=by)

    def close_job(self, job_id, by="user", stopped_attempt=None):
        """The owner closes a job for good: every task not completed is cancelled, the job is
        cancelled; one transaction. Nothing is deleted (tries, evidence, files stay). Not while a
        try runs (stop it first)."""
        with self._tx():
            job = self._open_job(job_id)
            if stopped_attempt is not None:
                attempt = self.attempt(stopped_attempt)
                if attempt["outcome"] == "running" and self.task(attempt["task_id"])["job_id"] == job_id:
                    self.end_try(stopped_attempt, "interrupted", why="job closed")
            tasks = self.tasks(job_id)
            if any(t["state"] == "running" for t in tasks):
                raise Refused("A task is running: stop it first.")
            self._refreshing = True               # one by one, without the job being marked done meanwhile
            try:
                for task in tasks:
                    if task["state"] not in ("completed", "cancelled"):
                        self._move(task["id"], "cancelled", "user", by=by, why="job closed")
            finally:
                self._refreshing = False
            self.db.execute("UPDATE jobs SET state='cancelled', changed=? WHERE id=?", (time.time(), job_id))
            self._event("job.cancelled", "user", job_id, by=by)
            return job

    def close_requested(self, job_id):
        return self.db.execute("SELECT 1 FROM job_events WHERE job_id=? AND kind='job.close_requested' LIMIT 1",
                               (job_id,)).fetchone() is not None

    def request_close(self, job_id):
        with self._tx():
            job = self.job(job_id)
            if job is not None and job["state"] == "cancelled":
                return False
            self._open_job(job_id)
            if not self.close_requested(job_id):
                self._event("job.close_requested", "user", job_id)
            return True

    def cancel_task(self, task_id, by="user"):
        """The owner cancels a task that is not finished and not running (stop it first)."""
        with self._tx():
            task = self._get_task(task_id)
            self._open_job(task["job_id"])
            self._move(task_id, "cancelled", "user", by=by)

    # -- needs -----------------------------------------------------------------------------
    def add_need(self, task_id, needs_id, by="user"):
        with self._tx():
            task = self._get_task(task_id)
            self._open_job(task["job_id"])
            self._add_need(task_id, needs_id, by)
            self._refresh(task["job_id"])

    def _add_need(self, task_id, needs_id, by):
        task, need = self._get_task(task_id), self._get_task(needs_id)
        if task["job_id"] != need["job_id"]:
            raise Refused("A task can only wait for a task of the same job.")
        if task["state"] not in ("pending", "ready", "blocked"):
            raise Refused(f"Task {task_id} is {task['state']}: what it waits for cannot change now.")
        if task_id == needs_id or self._waits_for(needs_id, task_id):
            raise Refused(f"Task {task_id} after task {needs_id} would make a loop.")
        self.db.execute("INSERT OR IGNORE INTO task_needs(task_id, needs_id) VALUES (?, ?)", (task_id, needs_id))
        self._event("task.changed", "user", task["job_id"], task_id, by=by, needs_added=needs_id)

    def _waits_for(self, start, target):
        """True when `start` waits (directly or through others) for `target`."""
        seen, todo = set(), [start]
        while todo:
            current = todo.pop()
            if current == target:
                return True
            if current not in seen:
                seen.add(current)
                todo.extend(self.needs(current))
        return False

    def remove_need(self, task_id, needs_id, by="user"):
        with self._tx():
            task = self._get_task(task_id)
            self._open_job(task["job_id"])
            removed = self.db.execute("DELETE FROM task_needs WHERE task_id=? AND needs_id=?",
                                      (task_id, needs_id)).rowcount
            if not removed:
                raise Refused(f"Task {task_id} does not wait for task {needs_id}.")
            self._event("task.changed", "user", task["job_id"], task_id, by=by, needs_removed=needs_id)
            self._refresh(task["job_id"])

    # -- tries -----------------------------------------------------------------------------
    def start_try(self, task_id):
        """Try row (running) + task running + event, in one transaction. The database's own
        indexes refuse a second running try of the task or in its folder."""
        with self._tx():
            task = self._get_task(task_id)
            job = self.job(task["job_id"])
            if self.close_requested(job["id"]):
                raise Refused(f"Job #{job['id']} is closing.")
            if task["state"] != "ready" or job["state"] != "active":
                raise Refused(f"Task {task_id} is {task['state']}, not ready to start.")
            from agents.profiles import is_profile_id, launch_reason
            if is_profile_id(task["agent"]):
                reason = launch_reason(self.db, task["agent"])
                if reason:
                    raise Refused(reason)
            self.check_worker_limit(job["id"])
            used = self.tries_used(task_id)
            if used >= task["max_tries"]:
                raise Refused(f"Task {task_id} has used all {task['max_tries']} tries.")
            number = self.db.execute("SELECT COALESCE(MAX(number), 0) + 1 FROM attempts WHERE task_id=?",
                                     (task_id,)).fetchone()[0]
            running = self.db.execute("SELECT COUNT(*) FROM attempts WHERE outcome='running'").fetchone()[0]
            if running >= limit(self.db, "running"):
                raise AlreadyRunning(f"{running} task(s) already running (the limit is {limit(self.db, 'running')}).")
            try:
                attempt_id = self.db.execute(
                    "INSERT INTO attempts(task_id, number, workspace, agent, native_id, started, outcome) "
                    "VALUES (?, ?, ?, ?, ?, ?, 'running')",
                    (task_id, number, job["workspace"], task["agent"], task["native_id"], time.time())).lastrowid
            except sqlite3.IntegrityError:
                same = self.db.execute("SELECT 1 FROM attempts WHERE task_id=? AND outcome='running'",
                                       (task_id,)).fetchone()
                raise AlreadyRunning(f"Task {task_id} is already running." if same else
                                     "Another task is running in this folder.") from None
            self._move(task_id, "running", "xframe", number=number)
        return attempt_id

    def worker_limit(self, job_id):
        row = self.db.execute("SELECT tokens FROM job_worker_limits WHERE job_id=?", (job_id,)).fetchone()
        return row[0] if row else None

    def job_version(self, job_id):
        """The newest change to this job, including writes by another window."""
        return self.db.execute("SELECT id FROM job_events WHERE job_id=? ORDER BY id DESC LIMIT 1",
                               (job_id,)).fetchone()[0]

    def set_worker_limit(self, job_id, tokens):
        if type(tokens) is not int or not 0 <= tokens <= 2**63 - 1:
            raise Refused("Enter a whole number of tokens. Use 0 to turn off the limit.")
        with self._tx():
            self._open_job(job_id)
            if tokens:
                self.db.execute("INSERT INTO job_worker_limits VALUES (?,?) ON CONFLICT(job_id) "
                                "DO UPDATE SET tokens=excluded.tokens", (job_id, tokens))
            else:
                self.db.execute("DELETE FROM job_worker_limits WHERE job_id=?", (job_id,))
            self._event("worker.limit.changed", "user", job_id, tokens=tokens)

    def check_worker_limit(self, job_id):
        cap = self.worker_limit(job_id)
        if cap is None:
            return
        total, unknown = self.job_tokens(job_id)
        if unknown:
            raise Refused("Worker paused. A token count is missing from an earlier try or supervisor review. "
                          "Turn off this job's worker token limit to continue.")
        if total >= cap:
            raise Refused(f"Worker paused · {total} tokens recorded · limit {cap}. "
                          "Open this job’s worker token limit to continue.")

    def record_worker_limit_hit(self, job_id, task_id, attempt_id, turn_id, tokens):
        """Recheck under the write lock and keep the reason before asking the running turn to stop."""
        with self._tx():
            cap = self.worker_limit(job_id)
            if cap is None:
                return False
            previous, _ = self.job_tokens(job_id)
            if previous + tokens < cap:
                return False
            self._event(TOKEN_STOP, "xframe", job_id, task_id, attempt_id, cap=cap, total=previous + tokens,
                        tokens=tokens, turn_id=turn_id)
            return True

    def worker_limit_hit(self, job_id, attempt_id):
        row = self.db.execute("SELECT payload FROM job_events WHERE job_id=? AND attempt_id=? AND kind=?",
                              (job_id, attempt_id, TOKEN_STOP)).fetchone()
        return json.loads(row[0]) if row else None

    def worker_limit_notice(self, job_id, attempt_id):
        row = self.db.execute("SELECT payload FROM job_events WHERE job_id=? AND attempt_id=? "
                              "AND kind='worker.limit.notice' ORDER BY id DESC LIMIT 1",
                              (job_id, attempt_id)).fetchone()
        return json.loads(row[0]) if row else None

    def session_started(self, attempt_id, native_id):
        """The task's own agent session (a later try continues it)."""
        with self._tx():
            attempt = self.attempt(attempt_id)
            self.db.execute("UPDATE attempts SET native_id=? WHERE id=?", (native_id, attempt_id))
            self.db.execute("UPDATE job_tasks SET native_id=? WHERE id=?", (native_id, attempt["task_id"]))
            task = self.task(attempt["task_id"])
            self._event("task.changed", "xframe", task["job_id"], task["id"], attempt_id, native_id=native_id)

    def set_machine(self, attempt_id, index, state):
        """A container/VM a try left running: "stopped", "kept" or "could not stop: …"."""
        with self._tx():
            attempt = self.attempt(attempt_id)
            items = json.loads(attempt["machines"] or "[]")
            items[index]["state"] = state
            self.db.execute("UPDATE attempts SET machines=? WHERE id=?", (json.dumps(items), attempt_id))
            task = self.task(attempt["task_id"])
            self._event("machine." + state.split(":")[0].replace(" ", "_"), "user", task["job_id"], task["id"],
                        attempt_id, tool=items[index]["tool"], name=items[index]["name"])

    def job_tokens(self, job_id):
        """(tokens of all its tries and advice turns added up, how many of those are unknown). A try
        that never reached its agent counts for neither."""
        total = unknown = 0
        rows = self.db.execute("SELECT a.tokens, a.turn_id, a.advice FROM attempts a JOIN job_tasks t ON "
                               "t.id = a.task_id WHERE t.job_id=?", (job_id,)).fetchall()
        for tokens, turn_id, advice in rows:
            if valid_token_count(tokens):
                total += tokens
            elif turn_id is not None:
                unknown += 1
            try:
                advice = json.loads(advice) if advice else {}
            except ValueError:
                advice = {}
            if not isinstance(advice, dict):
                continue
            reason = str(advice.get("none") or "")
            if ("verdict" in advice or "tokens" in advice or reason == "xframe was closed before it came"
                    or reason.startswith("none came in ")):   # includes interrupted advice in older records
                if valid_token_count(advice.get("tokens")):
                    total += advice["tokens"]
                else:
                    unknown += 1
        return total, unknown

    def set_advice(self, attempt_id, advice):
        """Team mode: the supervisor's advice on a try (parsed fields only), or why there is none.
        Advice only: it changes no state."""
        with self._tx():
            row = self.db.execute("SELECT t.job_id, t.id FROM attempts a JOIN job_tasks t ON t.id = a.task_id "
                                  "WHERE a.id = ?", (attempt_id,)).fetchone()
            if row is None:
                return
            self.db.execute("UPDATE attempts SET advice=? WHERE id=?", (json.dumps(advice), attempt_id))
            if "asking" not in advice:
                self._event("advice.given" if "verdict" in advice else "advice.none", "agent", row[0], row[1],
                            attempt_id, **{k: v for k, v in advice.items() if k in ("verdict", "none")})
                if valid_token_count(advice.get("tokens")):
                    cap = self.worker_limit(row[0])
                    if cap is not None:
                        total, _ = self.job_tokens(row[0])
                        notice = self.worker_limit_notice(row[0], attempt_id)
                        if total >= cap and (notice is None or (notice["cap"], notice["total"]) != (cap, total)):
                            attempt = self.attempt(attempt_id)
                            self._record_worker_limit_notice(self.task(row[1]), attempt_id,
                                                             attempt["outcome"], attempt["tokens"])

    def end_try(self, attempt_id, outcome, turn_id=None, model=None, tokens=None, cost=None, why="", needs="",
                report=None, tampered=None, machines=None, disk=None):
        """Try ended + task moved + event, one transaction. ended -> awaiting_review;
        interrupted -> interrupted; failed, crashed, timeout -> failed."""
        if outcome not in ("ended", "failed", "crashed", "interrupted", "timeout"):
            raise ValueError(outcome)
        with self._tx():
            attempt = self.attempt(attempt_id)
            changed = self.db.execute(
                "UPDATE attempts SET outcome=?, finished=?, turn_id=COALESCE(?, turn_id), "
                "model=COALESCE(?, model), tokens=?, cost=? WHERE id=? AND outcome='running'",
                (outcome, time.time(), turn_id, model, tokens if valid_token_count(tokens) else None,
                 cost, attempt_id)).rowcount
            if changed != 1:
                raise Refused(f"Try {attempt_id} is not running.")
            if machines or disk:
                self.db.execute("UPDATE attempts SET machines=?, disk=? WHERE id=?",
                                (json.dumps(machines) if machines else None, json.dumps(disk) if disk else None,
                                 attempt_id))
            if report is not None or tampered is not None:
                self.db.execute("UPDATE attempts SET report=?, tampered=? WHERE id=?",
                                (None if report is None else json.dumps(report),
                                 None if tampered is None else json.dumps(tampered), attempt_id))
            task = self.task(attempt["task_id"])
            self._record_worker_limit_notice(task, attempt_id, outcome, tokens)
            if outcome == "timeout":
                self._event("limit.hit", "xframe", task["job_id"], task["id"], attempt_id,
                            limit="seconds per try", seconds=task["max_seconds"])
            to = {"ended": "awaiting_review", "interrupted": "interrupted"}.get(outcome, "failed")
            self._move(task["id"], to, "xframe", outcome=outcome, **({"why": why} if why else {}),
                       **({"needs": needs} if needs else {}))

    def _record_worker_limit_notice(self, task, attempt_id, outcome, tokens):
        job_id = task["job_id"]
        cap = self.worker_limit(job_id)
        stop = self.worker_limit_hit(job_id, attempt_id)
        if cap is None and stop is None:
            return
        total, unknown = self.job_tokens(job_id)
        blocked = cap is not None and total >= cap
        if not blocked and stop is None:
            return
        self._event("worker.limit.notice", "xframe", job_id, task["id"], attempt_id,
                    cap=cap if blocked else stop["cap"], total=total, blocked=blocked, unknown=bool(unknown),
                    finished_after_stop=bool(stop and outcome == "ended"),
                    after_stop=max(0, tokens - stop["tokens"]) if stop and valid_token_count(tokens) else None)

    def add_evidence(self, attempt_id, kind, source, summary, location=None, hash=None, *,
                     checked_workspace=None, recheck=False, ran=True):
        """One evidence row and its event (check.ran for a check), together."""
        with self._tx():
            attempt = self.attempt(attempt_id)
            task = self.task(attempt["task_id"])
            evidence_id = self.db.execute(
                "INSERT INTO evidence(job_id, task_id, attempt_id, stamp, kind, source, summary, location, hash, "
                "checked_workspace, recheck) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                stored((task["job_id"], task["id"], attempt_id, time.time(), kind, source, summary,
                        location, hash, checked_workspace, "yes" if recheck else None))).lastrowid
            row = self._row("SELECT * FROM evidence WHERE id=?", (evidence_id,))
            self.db.execute("UPDATE evidence SET record_digest=? WHERE id=?", (evidence_digest(row), evidence_id))
            event = ("check.ran" if ran else "check.skipped") if kind == "check" else "evidence.added"
            self._event(event, "xframe", task["job_id"], task["id"], attempt_id,
                        evidence=evidence_id, what=kind, said_by=source, **({"recheck": True} if recheck else {}))
        return evidence_id

    # -- reviews ---------------------------------------------------------------------------
    def newest_check(self, attempt_id):
        return self._row("SELECT * FROM evidence WHERE attempt_id=? AND kind='check' AND source='xframe_saw' "
                         "ORDER BY id DESC LIMIT 1", (attempt_id,))

    def record_files_seen(self, attempt_id):
        task = self.task(self.attempt(attempt_id)["task_id"])
        with self._tx():
            self._event("try.files_recorded", "xframe", task["job_id"], task["id"], attempt_id)

    def changed_files_status(self, attempt, notes):
        if self.db.execute("SELECT 1 FROM job_events WHERE attempt_id=? AND kind='try.files_recorded'",
                           (attempt["id"],)).fetchone():
            return None
        if any("changed files are not listed" in note or "changed files were not compared" in note for note in notes):
            return "changed files: not recorded (xframe could not compare the folder)"
        if attempt["disk"]:
            return None                 # Older builds saved disk facts at the end of the try.
        if attempt["outcome"] == "interrupted":
            stopped = self.db.execute(
                "SELECT 1 FROM job_events WHERE attempt_id=? AND kind='task.interrupted' "
                "AND json_extract(payload, '$.why')='xframe stopped while it ran' "
                "UNION ALL SELECT 1 FROM job_events WHERE attempt_id=? AND kind='try.recovered'",
                (attempt["id"], attempt["id"])).fetchone()
            if stopped:
                return "changed files: not recorded (xframe was closed during this try)"
        return "changed files: not recorded"

    async def run_recorded_check(self, attempt_id, command, folder, seconds, on_start=None):
        from controller.check_process import run_check

        attempt = self.attempt(attempt_id)
        task = self.task(attempt["task_id"])
        job_id = task["job_id"]
        started = False

        def record(process, token):
            nonlocal started
            with self._tx():
                self._open_job(job_id)
                if self.close_requested(job_id):
                    raise Refused(f"Job #{job_id} is closing.")
                self._event("check.started", "xframe", job_id, task["id"], attempt_id, group=process.pid, token=token)
            started = True
            self.check_processes[attempt_id] = process
            if on_start is not None:
                on_start(process)

        try:
            with hold_job_activity(self.db, job_id):
                return await run_check(command, folder, seconds, record)
        finally:
            if started:
                self.check_processes.pop(attempt_id, None)
                with self._tx():
                    self._event("check.stopped", "xframe", job_id, task["id"], attempt_id)

    def _recorded_verification(self, task, attempt, *, require_test_record=True):
        """What the latest check establishes from the records alone."""
        if attempt is None or attempt["task_id"] != task["id"] or attempt["outcome"] != "ended":
            return "unverified", "there is no normally finished try for this task"
        if not self.check_is_approved(task):
            return "unverified", ("the check command was not approved" if task["check_command"]
                                  else "there is no check command")
        if require_test_record and not attempt["tampered"]:
            return "unverified", "the try has no test integrity record"
        tampered = json.loads(attempt["tampered"] or "[]")
        if tampered:
            changed_tests = [one_line(item["file"]) for item in tampered if is_test_file(item["file"])]
            changed_checks = [one_line(item["file"]) for item in tampered if not is_test_file(item["file"])]
            reasons = []
            if changed_tests:
                reasons.append("a test file the check uses was changed: " + ", ".join(changed_tests))
            if changed_checks:
                reasons.append("locked check file changed: " + ", ".join(changed_checks))
            return "tampered", " · ".join(reasons)
        if self.db.execute(
                "SELECT 1 FROM job_events WHERE task_id=? AND kind='task.changed' AND id > "
                "(SELECT id FROM job_events WHERE attempt_id=? AND kind='task.started') AND "
                "(json_type(payload,'$.fields.description') IS NOT NULL OR "
                "json_type(payload,'$.fields.criteria') IS NOT NULL) LIMIT 1",
                (task["id"], attempt["id"])).fetchone():
            return "unverified", "the task requirements changed after this try started"
        check = self.newest_check(attempt["id"])
        if check is None or check["location"] != task["check_approved"]:
            return "unverified", "this try has no matching execution of the approved check"
        integrity = evidence_integrity(check)
        if integrity != "matches":
            return "unverified", f"check #{check['id']} integrity: {integrity}"
        head = check["summary"].partition("\n")[0]
        if head.startswith("not run: "):
            return "unverified", head.removeprefix("not run: ")
        if head == "files changed during the re-check":
            return "failed", "the files changed during the re-check"
        if head == "could not run the re-check":
            return "failed", "xframe could not run the re-check"
        if head != "exit 0":
            return "failed", ("the check failed on re-check" if check["recheck"] else "the check failed")
        return "passed", ""

    def check_freshness(self, attempt, check, current=...):
        from controller.run import check_folder, workspace_fingerprint
        recorded = check["checked_workspace"]
        if recorded and current is ...:
            current = workspace_fingerprint(*check_folder(self, path_from_key(attempt["workspace"])))
        if not recorded or current is None:
            return "unverified", "xframe could not tell whether the files changed after the check"
        if recorded != current:
            return "stale", "the files changed after the check"
        return "passed", ""

    async def look_at_workspace(self, workspace):
        from controller.run import check_folder, workspace_fingerprint
        return await asyncio.to_thread(workspace_fingerprint, *check_folder(self, path_from_key(workspace)))

    def team_verification(self, task, attempt, current=..., *, require_test_record=True):
        status, reason = self._recorded_verification(task, attempt, require_test_record=require_test_record)
        if status != "passed":
            return status, reason
        if task["state"] == "completed":
            review = self._row('SELECT verification FROM reviews WHERE task_id=? AND attempt_id=? '
                               "AND decision='accept' ORDER BY id DESC LIMIT 1", (task["id"], attempt["id"]))
            return tuple(json.loads(review["verification"])) if review and review["verification"] else (
                "passed", "on its try")
        return self.check_freshness(attempt, self.newest_check(attempt["id"]), current)

    def supervisor_gate(self, task, attempt, *, recorded=False):
        status, reason = (self._recorded_verification(task, attempt) if recorded else
                          self.team_verification(task, attempt))
        if status == "passed":
            report = json.loads(attempt["report"] or "{}")
            if report.get("done") == "no" or report.get("all_passed") == "no":
                return "unverified", "the check passed but the worker reported incomplete or failing work"
        return status, reason

    def _review_target(self, task_id, attempt_id):
        task = self._get_task(task_id)
        if self.close_requested(task["job_id"]):
            raise Refused(f"Job #{task['job_id']} is closing.")
        if task["state"] != "awaiting_review":
            raise Refused(f"Task {task_id} is {task['state']}, not waiting for a review.")
        newest = self.newest_attempt(task_id)
        if newest is None or newest["id"] != attempt_id:
            raise Refused(f"Try {attempt_id} is not the newest try of task {task_id}.")
        return task, newest

    def _review(self, task_id, attempt_id, decision, by, note, verification=None):
        if needs_user("accept") and not by:
            raise Refused("A review needs the name of who gave it.")
        self._review_target(task_id, attempt_id)
        self.db.execute('INSERT INTO reviews(task_id, attempt_id, decision, note, "by", stamp, verification) '
                        "VALUES (?, ?, ?, ?, ?, ?, ?)", stored((task_id, attempt_id, decision, note or "", by,
                                                               time.time(), verification)))

    REVIEWERS = {"supervisor": "agent", "xframe": "xframe"}     # who else reviews (team jobs); anyone else: the owner

    def accept(self, task_id, attempt_id, by, note=""):
        """Synchronous entry point for tools. The screen awaits accept_async."""
        if by in self.REVIEWERS:
            asyncio.run(self.accept_async(task_id, attempt_id, by, note))
        else:
            from controller.run import check_folder, workspace_fingerprint
            _, attempt = self._review_target(task_id, attempt_id)
            check = self.newest_check(attempt_id)
            current = (workspace_fingerprint(*check_folder(self, path_from_key(attempt["workspace"])))
                       if check and check["checked_workspace"] else None)
            self._accept_owner(task_id, attempt_id, by, note, current)

    async def accept_async(self, task_id, attempt_id, by, note="", *, review_lock=None):
        from controller.run import check_folder, recheck, workspace_fingerprint
        task, attempt = self._review_target(task_id, attempt_id)
        check = self.newest_check(attempt_id)
        owner = by not in self.REVIEWERS
        team = bool(self.job(task["job_id"])["team"])
        if owner:
            current = (await self.look_at_workspace(attempt["workspace"])
                       if check and check["checked_workspace"] else None)
            status, reason = self._recorded_verification(task, attempt, require_test_record=team)
            rerun = (status in ("passed", "failed") and
                     self.check_freshness(attempt, check, current)[0] == "stale")
            if not rerun:
                if check and check["recheck"] and status != "passed":
                    raise VerificationRefused(task_id, status, reason)
                self._accept_owner(task_id, attempt_id, by, note, current, require_test_record=team)
                return
        else:
            status, reason = self.supervisor_gate(task, attempt, recorded=True)
            if status != "passed":
                raise VerificationRefused(task_id, status, reason)
        if self.db.in_transaction:
            raise Refused("Review with a check must run outside a database transaction.")
        folder, ignored = check_folder(self, path_from_key(attempt["workspace"]))
        with hold_folder_lock(folder):
            current = await asyncio.to_thread(workspace_fingerprint, folder, ignored)
            freshness, _ = self.check_freshness(attempt, check, current)
            rechecked = None
            if freshness != "passed":
                with hold_try_lock(self.db, attempt_id):
                    rechecked = await recheck(self, task, attempt_id, folder, ignored, current)
            with (review_lock() if review_lock else nullcontext()), self._tx():
                latest_task, attempt = self._review_target(task_id, attempt_id)
                if latest_task != task or self.newest_check(attempt_id) != check:
                    raise Refused(f"Task {task_id} changed while xframe checked it. Review it again.")
                if rechecked is not None:
                    summary, tampered = rechecked
                    self.db.execute("UPDATE attempts SET tampered=? WHERE id=?", (json.dumps(tampered), attempt_id))
                    self.add_evidence(attempt_id, "check", "xframe_saw", summary, location=task["check_command"],
                                      checked_workspace=current, recheck=True,
                                      ran=not summary.startswith(("not run: ", "could not run the re-check")))
                attempt = self.attempt(attempt_id)
                status, reason = (self._recorded_verification(task, attempt, require_test_record=team) if owner else
                                  self.supervisor_gate(task, attempt, recorded=True))
                if status == "passed":
                    self._accept_review(task_id, attempt_id, by, note, ("passed", "when it was accepted"))
            if status != "passed":
                raise VerificationRefused(task_id, status, reason)

    def _accept_owner(self, task_id, attempt_id, by, note, current, *, require_test_record=True):
        with self._tx():
            task, attempt = self._review_target(task_id, attempt_id)
            verification = self.team_verification(task, attempt, current, require_test_record=require_test_record)
            self._accept_review(task_id, attempt_id, by, note, verification)

    def _accept_review(self, task_id, attempt_id, by, note, verification):
        status, reason = verification
        if status == "passed":
            reason = "when it was accepted"
        self._review(task_id, attempt_id, "accept", by, note, json.dumps((status, reason)))
        self._move(task_id, "completed", self.REVIEWERS.get(by, "user"), by=by)

    def reject(self, task_id, attempt_id, by, note=""):
        """Task failed (reason: rejected). It never starts a new try by itself (see again)."""
        with self._tx():
            self._review(task_id, attempt_id, "reject", by, note)
            self._move(task_id, "failed", self.REVIEWERS.get(by, "user"), reason="rejected", by=by, note=note or "")

    def accepted_by(self, task_id):
        """Who accepted a completed task ("supervisor", the owner's name...), or None."""
        row = self.db.execute("SELECT \"by\" FROM reviews WHERE task_id=? AND decision='accept' ORDER BY id DESC "
                              "LIMIT 1", (task_id,)).fetchone()
        return row[0] if row else None

    def block_accept(self, task_id, attempt_id, why):
        """xframe refused the supervisor's accept (a hard fact said no)."""
        with self._tx():
            task = self._get_task(task_id)
            self._event("accept.blocked", "xframe", task["job_id"], task_id, attempt_id, why=why)

    def blocked_accepts(self, job_id, task_id=None):
        return self.db.execute("SELECT COUNT(*) FROM job_events WHERE kind='accept.blocked' AND job_id=?"
                               + (" AND task_id=?" if task_id else ""),
                               (job_id, task_id) if task_id else (job_id,)).fetchone()[0]

    def blocked_reasons(self, job_id):
        """Why xframe blocked each accept of this job, in order."""
        return [json.loads(p).get("why", "") for (p,) in self.db.execute(
            "SELECT payload FROM job_events WHERE kind='accept.blocked' AND job_id=? ORDER BY id", (job_id,))]

    def worked_seconds(self, job_id):
        """How long the job's tries worked, added up (a running try up to now)."""
        row = self.db.execute("SELECT COALESCE(SUM(COALESCE(a.finished, ?) - a.started), 0) FROM attempts a "
                              "JOIN job_tasks t ON t.id = a.task_id WHERE t.job_id=?", (time.time(), job_id)).fetchone()
        return int(row[0] or 0)

    def finish_job(self, job_id, by):
        """A team job whose tasks are all accepted is done when the owner accepts the job."""
        with self._tx():
            job = self._open_job(job_id)
            if self.close_requested(job_id):
                raise Refused(f"Job #{job_id} is closing.")
            if any(t["state"] != "completed" for t in self.tasks(job_id)):
                raise Refused("Not every task of this job is accepted yet.")
            self.db.execute("UPDATE jobs SET state='done', changed=? WHERE id=?", (time.time(), job_id))
            self._event("job.done", "user", job_id, by=by)
            return job

    def set_summary(self, job_id, summary):
        """A team job's end message: {"words": the supervisor's words or "", "tasks": how many tasks then}."""
        with self._tx():
            self.db.execute("UPDATE jobs SET summary=? WHERE id=?", (json.dumps(summary), job_id))

    def again(self, task_id, by):
        """A failed or interrupted task becomes ready again, if it has tries left. Needs who said so."""
        task = self._get_task(task_id)
        what = "restart" if task["state"] == "interrupted" else "again"
        if needs_user(what) and not by:
            raise Refused(f"Starting a task {'again' if what == 'again' else 'after a cut-off'} needs the name "
                          f"of who authorised it.")
        with self._tx():
            task = self._get_task(task_id)
            if task["state"] not in ("failed", "interrupted"):
                raise Refused(f"Task {task_id} is {task['state']}: only a failed or cut-off task goes again.")
            attempt = self.newest_attempt(task_id) if task["state"] == "interrupted" else None
            if attempt and self.worker_limit_hit(task["job_id"], attempt["id"]):
                self.check_worker_limit(task["job_id"])
            if self.tries_used(task_id) >= task["max_tries"]:
                raise Refused(f"Task {task_id} has used all {task['max_tries']} tries.")
            source = self.REVIEWERS.get(by, "user")
            self._event("approval.given", source, task["job_id"], task_id, what=what, by=by)
            self._move(task_id, "ready", source, by=by)


# -- the lock a running try holds (another xframe running it is told apart from a dead one) -----
def hold_folder_lock(folder):
    """The running job's folder lock, shared by databases in this state directory."""
    key = hashlib.sha256(os.fsencode(Path(folder).resolve())).hexdigest()
    directory = sessions.state_dir() / "job-folder-locks"
    try:
        directory.mkdir(parents=True, exist_ok=True, mode=0o700)
        handle = (directory / key).open("a")
    except OSError as exc:
        raise Refused(f"Cannot create the job folder lock in {directory}: {exc.strerror or exc}.") from None
    try:
        fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError as exc:
        handle.close()
        if isinstance(exc, BlockingIOError):
            raise AlreadyRunning("Another task is running in this folder.") from None
        raise Refused(f"Cannot lock the job folder in {directory}: {exc.strerror or exc}.") from None
    return handle


def try_lock_path(db, attempt_id):
    return sessions.database_lock_dir(db) / f"try-{attempt_id}"


def hold_try_lock(db, attempt_id):
    return hold_record_lock(try_lock_path(db, attempt_id))


def hold_review_lock(db, attempt_id):
    return hold_record_lock(sessions.database_lock_dir(db) / f"review-{attempt_id}")


def advice_lock_path(db, attempt_id):
    return sessions.database_lock_dir(db) / f"advice-{attempt_id}"


def hold_summary_lock(db, job_id):
    return hold_record_lock(sessions.database_lock_dir(db) / f"summary-{job_id}")


def hold_job_activity(db, job_id, *, exclusive=False):
    return hold_record_lock(sessions.database_lock_dir(db) / f"job-activity-{job_id}", exclusive=exclusive)


def hold_record_lock(path, *, exclusive=True):
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    handle = os.fdopen(os.open(path, os.O_CREAT | os.O_RDWR, 0o600), "r+b")
    try:
        fcntl.flock(handle, (fcntl.LOCK_EX if exclusive else fcntl.LOCK_SH) | fcntl.LOCK_NB)
    except OSError:
        handle.close()
        raise
    return handle


_WORKER_USAGE = struct.Struct(">QQ")  # turn ID (0 if unavailable) and the live token count


def checkpoint_worker_usage(lock, turn_id, tokens):
    """Save the latest reading across process death without a database commit for each update."""
    try:
        os.pwrite(lock.fileno(), _WORKER_USAGE.pack(turn_id or 0, tokens), 0)
    except OSError:
        pass  # The runner still has the reading for normal closure.


def recovered_worker_usage(db, attempt_id):
    try:
        with try_lock_path(db, attempt_id).open("rb") as handle:
            turn_id, tokens = _WORKER_USAGE.unpack(handle.read(_WORKER_USAGE.size))
    except (OSError, struct.error):
        return None, None
    if turn_id > 2**63 - 1 or not valid_token_count(tokens):
        return None, None
    return turn_id or None, tokens


def try_lock_held(db, attempt_id):
    return record_lock_held(try_lock_path(db, attempt_id))


def record_lock_held(path):
    try:
        handle = path.open("r")
    except OSError:
        return False
    with handle:
        try:
            fcntl.flock(handle, fcntl.LOCK_SH | fcntl.LOCK_NB)
        except BlockingIOError:
            return True
        return False


def recover(store):
    """Interrupt dead tries and turns when a database is opened. Nothing restarts here."""
    from controller.check_process import recover_check

    with store._tx():
        for check in store._rows(
                "SELECT c.* FROM job_events c WHERE c.kind='check.started' AND NOT EXISTS "
                "(SELECT 1 FROM job_events s WHERE s.attempt_id=c.attempt_id AND s.id>c.id "
                "AND s.kind IN ('check.started', 'check.stopped'))"):
            if try_lock_held(store.db, check["attempt_id"]):
                continue
            group = json.loads(check["payload"])
            recover_check(group["group"], group["token"])
            store._event("check.stopped", "xframe", check["job_id"], check["task_id"], check["attempt_id"])
    found = []
    for row in store._rows("SELECT id FROM attempts WHERE outcome='running'"):
        with store._tx():
            attempt = store.attempt(row["id"])
            if attempt["outcome"] != "running" or try_lock_held(store.db, attempt["id"]):
                continue                  # already recovered, or another xframe is running it
            session_held = sessions.database_lock_held(store.db, attempt["native_id"])
            if session_held is True:
                continue
            saved_turn, tokens = recovered_worker_usage(store.db, attempt["id"])
            if saved_turn is not None and store.db.execute(
                    "SELECT 1 FROM turns WHERE id=? AND native_id=? AND started>=?",
                    (saved_turn, attempt["native_id"], attempt["started"])).fetchone() is None:
                saved_turn = tokens = None
            turn_id = attempt["turn_id"] or saved_turn
            task = store.task(attempt["task_id"])
            token_stop = store.worker_limit_hit(task["job_id"], attempt["id"])
            if token_stop:
                turn_id = token_stop["turn_id"] or turn_id
            if turn_id is None and attempt["native_id"]:
                turn = store.db.execute(
                    "SELECT id FROM turns WHERE native_id=? AND started >= ? ORDER BY id DESC LIMIT 1",
                    (attempt["native_id"], attempt["started"])).fetchone()
                turn_id = turn[0] if turn else None
            if tokens is None:
                tokens = attempt["tokens"]
            result = store.db.execute("SELECT payload FROM turn_events WHERE turn_id=? AND kind='result' "
                                      "ORDER BY seq DESC LIMIT 1", (turn_id,)).fetchone()
            if result:
                counts = json.loads(result[0])
                final = token_total(counts.get("tokens_in"), counts.get("tokens_out"))
                if final is not None and (not valid_token_count(tokens) or final > tokens):
                    tokens = final
            if not valid_token_count(tokens) and token_stop:
                tokens = token_stop["tokens"]
            why = "worker token limit" if token_stop else "xframe stopped while it ran"
            if token_stop:
                store._event("try.recovered", "xframe", task["job_id"], task["id"], attempt["id"])
            store.end_try(attempt["id"], "interrupted", turn_id=turn_id, why=why, tokens=tokens)
            if session_held is False:
                history.interrupt_running_turn(store.db, turn_id, store.attempt(attempt["id"])["finished"])
            found.append(attempt["id"])
    with store._tx():
        finished = time.time()
        for turn in store._rows("SELECT id, native_id FROM turns WHERE outcome='running'"):
            # Workspace holds this lock from before recording the turn until after finishing it.
            if sessions.database_lock_held(store.db, turn["native_id"]) is False:
                history.interrupt_running_turn(store.db, turn["id"], finished)
        for attempt in store._rows(
                "SELECT a.id, a.workspace, a.finished, a.number, t.position FROM attempts a "
                "JOIN job_tasks t ON a.task_id=t.id "
                "WHERE CASE WHEN json_valid(a.advice) THEN json_extract(a.advice, '$.asking') END"):
            if (record_lock_held(advice_lock_path(store.db, attempt["id"]))
                    or try_lock_held(store.db, attempt["id"])):
                continue
            # Older windows didn't hold a try lock for advice. Any matching turn still running
            # after the session lock check might belong to a live window.
            shown = f"advice on task {attempt['position']} · try {attempt['number']}"
            live = store.db.execute(
                "SELECT 1 FROM turns u JOIN agent_sessions s ON s.native_id=u.native_id "
                "JOIN turn_events e ON e.turn_id=u.id AND e.kind='user' "
                "WHERE u.outcome='running' AND s.workspace=? AND u.started>=? AND "
                "CASE WHEN json_valid(e.payload) THEN json_extract(e.payload, '$.advice')=1 "
                "AND json_extract(e.payload, '$.text')=? END",
                (attempt["workspace"], attempt["finished"], shown)).fetchone()
            if live is None:
                store.set_advice(attempt["id"], {"none": "xframe was closed before it came", "tokens": None})
    return found


def open_store(db):
    store = Store(db)
    recover(store)
    return store
