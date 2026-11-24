"""Sessions owned by the installed Claude Code and Codex clients.

This module does no printing. Callers decide how to show results.
"""
import fcntl
import functools
import json
import os
from pathlib import Path
import re
import selectors
import shutil
import signal
import sqlite3
import subprocess
import sys
import tempfile
import termios
import time
import uuid

from version import VERSION

NAMES = {"claude": "Claude Code", "codex": "Codex"}


class ProtocolError(RuntimeError):
    pass


def initialize(db):
    db.executescript("""
        CREATE TABLE IF NOT EXISTS agent_sessions (
            native_id TEXT PRIMARY KEY, agent TEXT NOT NULL, workspace TEXT NOT NULL,
            title TEXT NOT NULL, task_id INTEGER UNIQUE, updated REAL NOT NULL,
            last_exit INTEGER);
        CREATE TABLE IF NOT EXISTS settings (key TEXT PRIMARY KEY, value TEXT NOT NULL);
        CREATE TABLE IF NOT EXISTS input_history (
            id INTEGER PRIMARY KEY, workspace TEXT NOT NULL, text TEXT NOT NULL,
            stamp REAL NOT NULL);
    """)


def setting(db, key, default=None):
    row = db.execute("SELECT value FROM settings WHERE key=?", (key,)).fetchone()
    return row[0] if row else default


def set_setting(db, key, value):
    """Returns False when the database refused the write (locked, read-only, full)."""
    try:
        with db:
            db.execute("INSERT INTO settings(key, value) VALUES (?, ?) "
                       "ON CONFLICT(key) DO UPDATE SET value=excluded.value", (key, value))
        return True
    except sqlite3.Error:
        return False


def history(db, workspace, limit=200):
    rows = db.execute("SELECT text FROM input_history WHERE workspace=? ORDER BY id DESC LIMIT ?",
                      (workspace, limit)).fetchall()
    return [row[0] for row in reversed(rows)]


def remember_input(db, workspace, text):
    try:
        with db:
            db.execute("INSERT INTO input_history(workspace, text, stamp) VALUES (?, ?, ?)",
                       (workspace, text, time.time()))
    except sqlite3.Error:
        pass     # input history is a convenience; never block a message on it


PROBE_VERSION = 2


def option_help(help_text, flag):
    """The description block of one option in a CLI's --help text, or None."""
    lines = help_text.splitlines()
    for index, line in enumerate(lines):
        if re.match(rf"^\s*(?:-\w, )?{re.escape(flag)}\b", line):
            block = [line]
            for follow in lines[index + 1:]:
                if re.match(r"^\s*-", follow) or not follow.strip():
                    break
                block.append(follow)
            return " ".join(" ".join(block).split())
    return None


def model_options(turn_help):
    """What the help text of the embedded-turn command really advertises for model and effort."""
    model = option_help(turn_help, "--model")
    effort = option_help(turn_help, "--effort")
    aliases = re.findall(r"'([A-Za-z0-9][\w.\-]*)'", model or "")
    levels = []
    if effort:
        match = re.search(r"\(([a-z, ]+)\)", effort)
        if match:
            levels = [level.strip() for level in match.group(1).split(",") if level.strip()]
    return {"model_flag": model is not None, "model_aliases": aliases,
            "effort_flag": effort is not None, "effort_levels": levels}


@functools.lru_cache(maxsize=8)
def _probe(agent, executable, modified):
    def output(*args):
        return subprocess.check_output([executable, *args], stderr=subprocess.STDOUT,
                                       stdin=subprocess.DEVNULL, text=True, timeout=8)
    version = output("--version").strip().splitlines()[-1]
    help_text = output("--help")
    turn_help = help_text
    if agent == "claude":
        supported = "--session-id" in help_text and "--resume" in help_text
        stream = all(flag in help_text for flag in ("stream-json", "--include-partial-messages", "--print"))
    else:
        supported = "resume" in help_text and "app-server" in help_text
        try:
            turn_help = output("exec", "resume", "--help")
            stream = supported and "--json" in turn_help
        except subprocess.SubprocessError:
            stream = False
            turn_help = ""
    return {"version": version, "sessions": supported, "embedded": stream, "installed": True,
            "probe": PROBE_VERSION, **model_options(turn_help)}


def short_version(info):
    version = info.get("version", "")
    return version.removesuffix(" (Claude Code)").removeprefix("codex-cli ").strip()


def capabilities(agent, db=None):
    """Probe the installed CLI. With a database, reuse the answer until the binary changes."""
    executable = shutil.which(agent)
    if not executable:
        return {"version": "", "sessions": False, "embedded": False, "installed": False}
    try:
        modified = os.stat(executable).st_mtime_ns
    except OSError as exc:
        return {"version": "", "sessions": False, "embedded": False, "installed": False, "error": str(exc)}
    key = f"probe:{agent}:{executable}:{modified}"
    if db is not None:
        try:
            cached = setting(db, key)
        except sqlite3.Error:
            cached = None
        if cached and json.loads(cached).get("probe") == PROBE_VERSION:
            return json.loads(cached)
    try:
        info = _probe(agent, executable, modified)
    except (OSError, subprocess.SubprocessError, IndexError) as exc:
        return {"version": "", "sessions": False, "embedded": False, "installed": True,
                "error": f"capability check failed: {exc}"}
    if db is not None:
        set_setting(db, key, json.dumps(info))
    return info


def store_probe(db, agent, info):
    """Cache a probe made elsewhere (a worker thread cannot use the connection)."""
    executable = shutil.which(agent)
    if executable and os.path.exists(executable):
        set_setting(db, f"probe:{agent}:{executable}:{os.stat(executable).st_mtime_ns}", json.dumps(info))


def codex_thread(workspace, title):
    """Reserve a durable native ID before starting the foreground terminal."""
    with tempfile.TemporaryFile() as errors, subprocess.Popen(
        ["codex", "app-server"], cwd=workspace, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
        stderr=errors, bufsize=0,
    ) as process, selectors.DefaultSelector() as ready:
        ready.register(process.stdout, selectors.EVENT_READ)
        pending = bytearray()

        def send(message):
            process.stdin.write(json.dumps(message).encode() + b"\n")

        def request(number, method, params):
            send({"id": number, "method": method, "params": params})
            deadline = time.monotonic() + 20
            while time.monotonic() < deadline:
                while b"\n" not in pending:
                    if not ready.select(max(0, deadline - time.monotonic())):
                        raise ProtocolError(f"Codex timed out during {method}")
                    chunk = os.read(process.stdout.fileno(), 65536)
                    if not chunk:
                        errors.seek(0)
                        detail = errors.read()[-800:].decode(errors="replace").strip()
                        raise ProtocolError(f"Codex closed during {method}. {detail}")
                    pending.extend(chunk)
                line, _, rest = pending.partition(b"\n")
                pending[:] = rest
                message = json.loads(line)
                if message.get("id") == number:
                    if "error" in message:
                        raise ProtocolError(message["error"].get("message", "Codex request failed"))
                    return message["result"]
            raise ProtocolError(f"Codex timed out during {method}")

        try:
            request(1, "initialize", {"clientInfo": {"name": "xframe", "title": "XFRAME",
                                                      "version": VERSION}})
            send({"method": "initialized"})
            thread = request(2, "thread/start", {"cwd": workspace})["thread"]["id"]
            native_id = str(uuid.UUID(thread))
            request(3, "thread/name/set", {"threadId": native_id, "name": title})
            return native_id
        finally:
            process.stdin.close()
            try:
                process.wait(timeout=4)
            except subprocess.TimeoutExpired:
                process.terminate()
                try:
                    process.wait(timeout=2)
                except subprocess.TimeoutExpired:
                    process.kill()


def state_dir():
    """Per-user state (session locks). XFRAME_STATE_DIR overrides it, for tests."""
    override = os.environ.get("XFRAME_STATE_DIR")
    return Path(override) if override else Path.home() / ".local/state/xframe"


class SessionLock:
    """Exclusive per-session lock in two places: per user, and next to the database."""

    def __init__(self, db, native_id):
        database = Path(db.execute("PRAGMA database_list").fetchone()[2])
        self.paths = [directory / str(uuid.UUID(native_id)) for directory in
                      (state_dir() / "session-locks", database.parent / (database.name + ".locks"))]
        self.handles = []

    def acquire(self):
        try:
            for path in self.paths:
                try:
                    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
                    handle = path.open("a")
                except OSError as exc:
                    raise ProtocolError(f"Cannot create the session lock in {path.parent}: "
                                        f"{exc.strerror or exc}") from exc
                self.handles.append(handle)
                try:
                    fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
                except BlockingIOError as exc:
                    raise ProtocolError("This session is open in another XFRAME window.") from exc
        except BaseException:
            self.release()
            raise
        return tuple(handle.fileno() for handle in self.handles)

    def release(self):
        for handle in self.handles:
            handle.close()
        self.handles = []


def title_for(prompt, agent):
    return " ".join(prompt.split())[:72] or f"{NAMES[agent]} session"


def reserve_id(agent, workspace, title):
    """A new native ID. Codex needs a round trip to its app server (safe in a thread)."""
    return str(uuid.uuid4()) if agent == "claude" else codex_thread(workspace, title)


def create_session(db, agent, workspace, title, task_id=None, native_id=None):
    """Reserve (unless given) and save a native ID."""
    native_id = native_id or reserve_id(agent, workspace, title)
    with db:
        db.execute("INSERT INTO agent_sessions VALUES (?, ?, ?, ?, ?, ?, NULL)",
                   (native_id, agent, workspace, title, task_id, time.time()))
    return native_id


def get_session(db, native_id):
    return db.execute("SELECT * FROM agent_sessions WHERE native_id=?", (native_id,)).fetchone()


def list_sessions(db, workspace=None, limit=None):
    query = "SELECT * FROM agent_sessions"
    params = []
    if workspace is not None:
        query += " WHERE workspace=?"
        params.append(workspace)
    query += " ORDER BY updated DESC"
    if limit is not None:
        query += " LIMIT ?"
        params.append(limit)
    return db.execute(query, params).fetchall()


def finish_session(db, native_id, code):
    """Raises sqlite3.Error; callers that must not fail catch it."""
    with db:
        db.execute("UPDATE agent_sessions SET updated=?, last_exit=? WHERE native_id=?",
                   (time.time(), code, native_id))


def native_argv(agent, native_id, fresh, prompt=""):
    if agent == "claude":
        argv = ["claude", "--session-id" if fresh else "--resume", native_id]
    else:
        argv = ["codex", "resume", native_id]
    if prompt:
        argv.extend(["--", prompt])
    return argv


def run_native(argv, workspace, lock_fds):
    """Run the interactive CLI in the foreground of this terminal and return its exit code."""
    tty_state = termios.tcgetattr(sys.stdin) if sys.stdin.isatty() else None
    # The foreground CLI receives terminal interrupts; this process just waits.
    # A Python handler (not SIG_IGN) so the child does not inherit "ignore".
    previous = signal.signal(signal.SIGINT, lambda *_: None)
    try:
        result = subprocess.run(argv, cwd=workspace, pass_fds=lock_fds, check=False)
    finally:
        signal.signal(signal.SIGINT, previous)
        if tty_state is not None:
            termios.tcsetattr(sys.stdin, termios.TCSANOW, tty_state)
    return result.returncode


def is_locked(native_id):
    """True when some process holds this session's per-user lock right now."""
    path = state_dir() / "session-locks" / str(native_id)
    try:
        handle = open(path, "r")
    except OSError:
        return False
    with handle:
        try:
            fcntl.flock(handle, fcntl.LOCK_SH | fcntl.LOCK_NB)
        except BlockingIOError:
            return True
        fcntl.flock(handle, fcntl.LOCK_UN)
        return False
