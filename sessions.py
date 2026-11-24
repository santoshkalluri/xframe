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

from textsafe import path_key, stored
import uuid


class ProtocolError(RuntimeError):
    pass


class StaleSession(ProtocolError):
    """The stored conversation cannot be continued (its id is not valid)."""


def initialize(db):
    db.executescript("""
        CREATE TABLE IF NOT EXISTS agent_sessions (
            native_id TEXT PRIMARY KEY, agent TEXT NOT NULL, workspace TEXT NOT NULL,
            title TEXT NOT NULL, task_id INTEGER UNIQUE, updated REAL NOT NULL,
            last_exit INTEGER);
        CREATE TABLE IF NOT EXISTS settings (key TEXT PRIMARY KEY, value TEXT NOT NULL);
        CREATE TABLE IF NOT EXISTS trusted_folders (
            path TEXT PRIMARY KEY, trusted_at REAL NOT NULL, files TEXT NOT NULL);
        CREATE TABLE IF NOT EXISTS input_history (
            id INTEGER PRIMARY KEY, workspace TEXT NOT NULL, text TEXT NOT NULL,
            stamp REAL NOT NULL);
    """)
    columns = {row[1] for row in db.execute("PRAGMA table_info(trusted_folders)")}
    for column in ("identity", "fingerprint"):
        if column not in columns:      # a decision from before these existed is re-asked
            db.execute(f"ALTER TABLE trusted_folders ADD COLUMN {column} TEXT NOT NULL DEFAULT ''")


def setting(db, key, default=None):
    row = db.execute("SELECT value FROM settings WHERE key=?", (key,)).fetchone()
    return row[0] if row else default


def set_setting(db, key, value):
    """Returns False when the database refused the write (locked, read-only, full)."""
    try:
        with db:
            db.execute("INSERT INTO settings(key, value) VALUES (?, ?) "
                       "ON CONFLICT(key) DO UPDATE SET value=excluded.value", stored((key, value)))
        return True
    except sqlite3.Error:
        return False


def history(db, workspace, limit=200):
    rows = db.execute("SELECT text FROM input_history WHERE workspace=? ORDER BY id DESC LIMIT ?",
                      (path_key(workspace), limit)).fetchall()
    return [row[0] for row in reversed(rows)]


def remember_input(db, workspace, text):
    import redact
    try:
        with db:
            db.execute("INSERT INTO input_history(workspace, text, stamp) VALUES (?, ?, ?)",
                       stored((path_key(workspace), redact.text(text), time.time())))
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
        try:
            native_id = str(uuid.UUID(str(native_id)))
        except ValueError:
            raise StaleSession(f"This conversation's stored id ({str(native_id)[:40]!r}) is not a valid session "
                               f"id, so it cannot be continued.") from None
        self.paths = [directory / native_id for directory in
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
    import redact
    return " ".join(redact.text(prompt[:400]).split())[:72] or f"{name} session"


def create_session(db, agent, workspace, title, task_id=None, native_id=None):
    """Save a native ID the agent's adapter reserved (agents.get(agent).start_session)."""
    if native_id is None:
        import agents
        native_id = agents.get(agent).start_session(workspace, title)
    with db:
        db.execute("INSERT INTO agent_sessions VALUES (?, ?, ?, ?, ?, ?, NULL)",
                   stored((native_id, agent, path_key(workspace), title, task_id, time.time())))
    return native_id


async def save_session(db, agent, workspace, title, task_id, native_id, attempts=20):
    """create_session, but patient with a database another process holds: short busy waits
    between pauses that let the screen keep working. Raises ProtocolError in plain words."""
    import asyncio
    previous = db.execute("PRAGMA busy_timeout").fetchone()[0]
    db.execute("PRAGMA busy_timeout=150")
    try:
        for attempt in range(attempts):
            try:
                return create_session(db, agent, workspace, title, task_id, native_id)
            except sqlite3.OperationalError as exc:
                if "locked" not in str(exc) and "busy" not in str(exc):
                    raise ProtocolError(f"The conversation could not be saved: {exc}.") from exc
                await asyncio.sleep(0.35)
        raise ProtocolError("The database is busy: another program has held it for over 10 seconds, so "
                            "the conversation could not be saved. Your message is kept; try again.")
    finally:
        db.execute(f"PRAGMA busy_timeout={int(previous)}")


def forget_session(db, native_id):
    """Drop a session that never got anything (an empty native visit)."""
    try:
        with db:
            db.execute("DELETE FROM agent_sessions WHERE native_id=?", (native_id,))
    except sqlite3.Error:
        pass


def folder_record(db, path):
    """XFRAME's own /trust decision for exactly this folder: {identity, fingerprint} or None."""
    try:
        row = db.execute("SELECT identity, fingerprint FROM trusted_folders WHERE path=?",
                         (path_key(path),)).fetchone()
    except sqlite3.Error:
        return None
    return None if row is None else {"identity": row[0] or "", "fingerprint": row[1] or ""}


def trust_folder(db, path, files, identity="", fingerprint=""):
    with db:
        db.execute("INSERT INTO trusted_folders(path, trusted_at, files, identity, fingerprint) "
                   "VALUES (?, ?, ?, ?, ?) ON CONFLICT(path) DO UPDATE SET trusted_at=excluded.trusted_at, "
                   "files=excluded.files, identity=excluded.identity, fingerprint=excluded.fingerprint",
                   stored((path_key(path), time.time(), "\n".join(files), identity, fingerprint)))


def outside_process(native_id):
    """Best effort: another live process (not ours) whose command line carries this session id,
    e.g. `claude --resume ID` started in another terminal. Returns "name (pid N)" or None."""
    mine = {os.getpid()}
    try:
        with os.scandir("/proc") as entries:
            found = _outside(entries, mine, native_id)
    except OSError:
        return None
    return found


def _outside(entries, mine, native_id):
    for entry in entries:
        if not entry.name.isdigit() or int(entry.name) in mine:
            continue
        try:
            with open(f"/proc/{entry.name}/cmdline", "rb") as handle:
                argv = handle.read().split(b"\0")
            with open(f"/proc/{entry.name}/stat", "rb") as handle:
                parent = int(handle.read().rsplit(b")", 1)[1].split()[1])
        except (OSError, IndexError, ValueError):
            continue
        # Anywhere in the command line: `--resume ID`, `--resume=ID`, `-rID`, a quoted script...
        if parent in mine or native_id.encode() not in b"\0".join(argv):
            continue
        name = os.path.basename(argv[0].decode(errors="replace")) or "a process"
        return f"{name} (pid {entry.name})"
    return None


def get_session(db, native_id):
    return db.execute("SELECT * FROM agent_sessions WHERE native_id=?", (native_id,)).fetchone()


def list_sessions(db, workspace=None, limit=None):
    query = "SELECT * FROM agent_sessions"
    params = []
    if workspace is not None:
        query += " WHERE workspace=?"
        params.append(path_key(workspace))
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
    """Run the interactive CLI in the foreground of this terminal.

    Returns (exit code, the last lines it wrote to stderr). Its stderr is passed through
    to the terminal as it comes and a copy of the tail is kept, because the screen is
    redrawn when XFRAME comes back and a fast failure would otherwise be wiped unseen.
    The lock handles are passed down: a native terminal can outlive XFRAME (it is in the
    foreground of the user's terminal) and keeps the session locked while it runs.
    """
    import threading
    tty_state = termios.tcgetattr(sys.stdin) if sys.stdin.isatty() else None
    # The foreground CLI receives terminal interrupts; this process just waits.
    # A Python handler (not SIG_IGN) so the child does not inherit "ignore".
    previous = signal.signal(signal.SIGINT, lambda *_: None)
    tail = bytearray()
    try:
        process = subprocess.Popen(argv, cwd=workspace, pass_fds=lock_fds, stderr=subprocess.PIPE)

        def tee():
            out = sys.__stderr__.buffer if hasattr(sys.__stderr__, "buffer") else None
            while True:
                chunk = os.read(process.stderr.fileno(), 4096)
                if not chunk:
                    return
                if out is not None:
                    try:
                        out.write(chunk)
                        out.flush()
                    except (OSError, ValueError):
                        pass
                tail.extend(chunk)
                del tail[:-4096]
        reader = threading.Thread(target=tee, daemon=True)
        reader.start()
        code = process.wait()
        reader.join(timeout=2)
        process.stderr.close()
    finally:
        signal.signal(signal.SIGINT, previous)
        if tty_state is not None:
            termios.tcsetattr(sys.stdin, termios.TCSANOW, tty_state)
    return code, tail.decode("utf-8", "replace")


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


def make_private(path, folder_too=False):
    """The database and its -wal/-shm files for the owner only; its folder too when XFRAME
    owns that folder. Existing files lose group/other permissions; nothing is added (a
    database the user made read-only stays read-only)."""
    path = Path(path)
    targets = [path.parent] if folder_too else []
    targets += [path.parent / (path.name + suffix) for suffix in ("", "-wal", "-shm", "-journal")]
    for target in targets:
        try:
            mode = target.stat().st_mode & 0o7777
            if mode & 0o077:
                os.chmod(target, mode & 0o700)       # drop group/other bits; never add any
        except OSError:
            pass
