"""Native sessions as XFRAME records them, locks, settings and input history.

Agent-neutral: everything specific to one agent CLI lives in its adapter (agents/).
This module does no printing. Callers decide how to show results.
"""
import fcntl
import os
from pathlib import Path
import signal
import sqlite3
import subprocess
import sys
import termios
import time
import uuid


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


def title_for(prompt, name):
    return " ".join(prompt.split())[:72] or f"{name} session"


def create_session(db, agent, workspace, title, task_id=None, native_id=None):
    """Save a native ID the agent's adapter reserved (agents.get(agent).start_session)."""
    if native_id is None:
        import agents
        native_id = agents.get(agent).start_session(workspace, title)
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
