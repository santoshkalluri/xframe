"""Native sessions as XFRAME records them, locks, settings and input history.

Agent-neutral: everything specific to one agent CLI lives in its adapter (agents/).
This module does no printing. Callers decide how to show results.
"""
import private_files
from contextlib import closing, contextmanager
import fcntl
import json
import os
from pathlib import Path
import signal
import sqlite3
import subprocess
import sys
import termios
import time
import threading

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
            last_exit INTEGER, conversation TEXT, model TEXT, effort TEXT);
        CREATE TABLE IF NOT EXISTS settings (key TEXT PRIMARY KEY, value TEXT NOT NULL);
        CREATE TABLE IF NOT EXISTS trusted_folders (
            path TEXT PRIMARY KEY, trusted_at REAL NOT NULL, files TEXT NOT NULL);
        CREATE TABLE IF NOT EXISTS terminal_runs (
            id INTEGER PRIMARY KEY, conversation TEXT NOT NULL, started REAL NOT NULL,
            finished REAL NOT NULL, cwd TEXT NOT NULL, command TEXT NOT NULL, output TEXT NOT NULL,
            state TEXT NOT NULL, code INTEGER);
        CREATE INDEX IF NOT EXISTS terminal_runs_conversation ON terminal_runs(conversation, finished);
        CREATE TABLE IF NOT EXISTS context (
            native_id TEXT PRIMARY KEY, agent TEXT NOT NULL, used INTEGER NOT NULL,
            size INTEGER NOT NULL, observed REAL NOT NULL);
        CREATE TABLE IF NOT EXISTS draft_originals (
            slot TEXT PRIMARY KEY, display_value TEXT NOT NULL, original TEXT NOT NULL);
        CREATE TRIGGER IF NOT EXISTS draft_original_updated AFTER UPDATE OF value ON settings
            WHEN OLD.key LIKE 'draft:%' BEGIN DELETE FROM draft_originals WHERE slot=OLD.key; END;
        CREATE TRIGGER IF NOT EXISTS draft_original_deleted AFTER DELETE ON settings
            WHEN OLD.key LIKE 'draft:%' BEGIN DELETE FROM draft_originals WHERE slot=OLD.key; END;
        CREATE TABLE IF NOT EXISTS waiting_messages (
            id TEXT PRIMARY KEY, conversation TEXT NOT NULL, folder TEXT NOT NULL, owner TEXT NOT NULL,
            target TEXT NOT NULL, message TEXT NOT NULL, created REAL NOT NULL, position INTEGER NOT NULL,
            send_now INTEGER NOT NULL, receipt TEXT);
        CREATE INDEX IF NOT EXISTS waiting_chat ON waiting_messages(conversation, position);
        CREATE TABLE IF NOT EXISTS input_history (
            id INTEGER PRIMARY KEY, workspace TEXT NOT NULL, text TEXT NOT NULL,
            stamp REAL NOT NULL);
    """)
    columns = {row[1] for row in db.execute("PRAGMA table_info(trusted_folders)")}
    for column in ("identity", "fingerprint"):
        if column not in columns:      # a decision from before these existed is re-asked
            db.execute(f"ALTER TABLE trusted_folders ADD COLUMN {column} TEXT NOT NULL DEFAULT ''")


def backup(db, why):
    """A copy of the database file before a migration changes it: <file>.before-<why>-<time>,
    readable by you only. Returns its path (None for a database without a file)."""
    path = db.execute("PRAGMA database_list").fetchone()[2]
    if not path:
        return None
    target = f"{path}.before-{why}-{time.strftime('%Y%m%d-%H%M%S')}"
    copy = private_files.connect(target)
    try:
        make_private(target)
        db.backup(copy)
    finally:
        copy.close()
    return target


def migrate_conversations(db):
    """A conversation is what was said in one window: at most one session per agent. Sessions
    and turns get its id. Rows from before it existed: one conversation per old session (its
    id is the session's own). The file is backed up first; no row is removed or changed
    other than the new column. Needs sessions.initialize and history.initialize first."""
    def columns(table):
        return {row[1] for row in db.execute(f"PRAGMA table_info({table})")}
    missing = [t for t in ("agent_sessions", "turns") if "conversation" not in columns(t)]
    if missing:
        if any(db.execute(f"SELECT 1 FROM {t} LIMIT 1").fetchone() for t in missing):
            db.commit()
            backup(db, "conversations")
        db.commit()
        db.execute("BEGIN IMMEDIATE")
        try:
            for table in missing:
                db.execute(f"ALTER TABLE {table} ADD COLUMN conversation TEXT")
            db.execute("UPDATE agent_sessions SET conversation=native_id WHERE conversation IS NULL")
            db.execute("UPDATE turns SET conversation=native_id WHERE conversation IS NULL")
            db.commit()
        except BaseException:
            db.rollback()
            raise
    db.execute("CREATE INDEX IF NOT EXISTS sessions_conversation ON agent_sessions(conversation)")
    db.execute("CREATE INDEX IF NOT EXISTS turns_conversation ON turns(conversation, id)")
    db.commit()
    migrate_entries(db)
    if missing:
        import chat_memory
        chat_memory.initialize(db)


def migrate_entries(db):
    """An entry is an agent + a model + its own session: a conversation can hold several
    sessions of one agent, each with its model and effort. Sessions from before keep what their
    next turn would have used (the agent's chosen model then, "" for its default). The file is
    backed up first; no row is removed."""
    columns = {row[1] for row in db.execute("PRAGMA table_info(agent_sessions)")}
    if "model" in columns:
        return
    if db.execute("SELECT 1 FROM agent_sessions LIMIT 1").fetchone():
        db.commit()
        backup(db, "entries")
    db.commit()
    db.execute("BEGIN IMMEDIATE")
    try:
        db.execute("ALTER TABLE agent_sessions ADD COLUMN model TEXT")
        db.execute("ALTER TABLE agent_sessions ADD COLUMN effort TEXT")
        for (agent,) in db.execute("SELECT DISTINCT agent FROM agent_sessions").fetchall():
            chosen = [db.execute("SELECT value FROM settings WHERE key=?", (f"{what}:{agent}",)).fetchone()
                      for what in ("model", "effort")]
            db.execute("UPDATE agent_sessions SET model=?, effort=? WHERE agent=?",
                       (chosen[0][0] if chosen[0] else "", chosen[1][0] if chosen[1] else "", agent))
        db.commit()
    except BaseException:
        db.rollback()
        raise


def set_entry(db, native_id, model=None, effort=None):
    """A session's model and effort (what its entry uses). Never raises."""
    try:
        with db:
            if model is not None:
                db.execute("UPDATE agent_sessions SET model=? WHERE native_id=?", (model, native_id))
            if effort is not None:
                db.execute("UPDATE agent_sessions SET effort=? WHERE native_id=?", (effort, native_id))
    except sqlite3.Error:
        pass


def unused_entries(db, conversation):
    prefix = f"chat.unused:{conversation}:"
    rows = db.execute("SELECT key, value FROM settings WHERE substr(key, 1, ?)=? ORDER BY rowid",
                      (len(prefix), prefix))
    for key, value in rows:
        try:
            entry = json.loads(value)
        except ValueError:
            continue
        if isinstance(entry, list) and len(entry) == 3 and all(isinstance(v, str) for v in entry):
            yield key, *entry


def conversation_of(db, native_id):
    row = db.execute("SELECT conversation FROM agent_sessions WHERE native_id=?", (native_id,)).fetchone()
    return (row[0] or native_id) if row else None


JOB_THREAD = "job:"        # the conversation of a job task's own session: not a chat, never listed


def fresh_sessions(db, conversation=None):
    """Map sessions in each fresh-session chain to the entry's active native ID."""
    prefix = f"fresh.session:{conversation}:" if conversation else "fresh.session:"
    rows = db.execute(
        "SELECT substr(s.key, -36), s.value, EXISTS (SELECT 1 FROM turns t "
        "JOIN turn_events e ON e.turn_id=t.id AND e.kind='user' "
        "WHERE t.native_id=substr(s.key, -36) AND t.outcome='completed' "
        "AND (json_extract(e.payload, '$.fresh_divider') IS NOT NULL "
        "OR json_extract(e.payload, '$.edit_replaces') IS NOT NULL)) "
        "FROM settings s WHERE s.key >= ? AND s.key < ? ORDER BY s.rowid",
        (prefix, prefix[:-1] + ";"))
    roots, active = {}, {}
    for candidate, previous, completed in rows:
        root = roots.setdefault(previous, previous)
        roots[candidate] = root
        active.setdefault(root, previous)
        if completed:
            active[root] = candidate
    return {sid: active[root] for sid, root in roots.items()}


def entry_sessions(db, conversation, native_id):
    """The selected session and its predecessors in the same entry."""
    return [native_id, *(candidate for candidate, active in fresh_sessions(db, conversation).items()
                         if candidate != native_id and active == native_id)]


def rename_session(db, old, new):
    """Replace a reserved session id with the native id an agent assigned to its fork."""
    if old == new:
        return
    with db:
        db.execute("UPDATE agent_sessions SET native_id=? WHERE native_id=?", (new, old))
        db.execute("UPDATE turns SET native_id=? WHERE native_id=?", (new, old))
        db.execute("UPDATE context SET native_id=? WHERE native_id=?", (new, old))
        db.execute("UPDATE memory_boundary SET session=? WHERE session=?", (new, old))
        rows = db.execute("SELECT key,value FROM settings WHERE key LIKE ? OR value=?",
                          (f"%:{old}", old)).fetchall()
        for key, value in rows:
            changed = key[:-len(old)] + new if key.endswith(old) else key
            if changed != key:
                db.execute("DELETE FROM settings WHERE key=?", (key,))
            db.execute("INSERT OR REPLACE INTO settings(key,value) VALUES(?,?)",
                       (changed, new if value == old else value))


def fresh_was_cut(db, conversation, active):
    """Whether reopening the active entry should mention a hand-over cut by an app exit."""
    prefix = f"fresh.session:{conversation}:"
    return db.execute("""
        SELECT 1 FROM settings AS s JOIN turns AS t ON t.native_id=substr(s.key, -36)
        WHERE s.key >= ? AND s.key < ? AND s.value=? AND t.outcome IN ('running', 'interrupted')
          AND (t.outcome='running' OR NOT EXISTS (
            SELECT 1 FROM turn_events WHERE turn_id=t.id AND kind='exit'))
          AND NOT EXISTS (SELECT 1 FROM turns WHERE native_id=? AND started > t.started)
        LIMIT 1
        """, (prefix, prefix[:-1] + ";", active, active)).fetchone() is not None


def list_conversations(db, workspace=None, limit=None):
    """Conversations, latest first: {"id", "title" (its first message), "agents" (each once, in
    the order they joined), "entries" [{"agent", "session", "title", "model", "effort"}] (every session,
    in the order first used), "sessions" {agent: its first native id}, "updated", "workspace",
    "task_id", "last_agent" (who spoke last), "last_session"}."""
    query = "SELECT * FROM agent_sessions"
    params = []
    if workspace is not None:
        query += " WHERE workspace=?"
        params.append(path_key(workspace))
    rows = [r for r in db.execute(query, params).fetchall()
            if not (r["conversation"] or "").startswith(JOB_THREAD)]
    firsts = {r[0]: (r[1], r[2]) for r in db.execute(
        "SELECT native_id, MIN(started), MAX(started) FROM turns GROUP BY native_id")}
    fresh = fresh_sessions(db)
    by_id = {row["native_id"]: row for row in rows}
    groups = {}
    for row in rows:
        groups.setdefault(row["conversation"] or row["native_id"], []).append(row)
    out = []
    for key, members in groups.items():
        members.sort(key=lambda r: firsts.get(r["native_id"], (r["updated"], r["updated"]))[0] or r["updated"])
        last = max(members, key=lambda r: (firsts.get(r["native_id"], (0, 0))[1] or 0, r["updated"]))
        names = list(dict.fromkeys(r["agent"] for r in members))
        entry_ids = dict.fromkeys(fresh.get(r["native_id"], r["native_id"]) for r in members)
        entries = [by_id[sid] for sid in entry_ids if sid in by_id]
        first = {}
        for r in entries:
            first.setdefault(r["agent"], r["native_id"])
        out.append({"id": key, "title": members[0]["title"], "agents": names,
                    "entries": [{"agent": r["agent"], "session": r["native_id"], "title": r["title"],
                                 "model": (r["model"] if "model" in r.keys() else "") or "",
                                 "effort": (r["effort"] if "effort" in r.keys() else "") or ""} for r in entries],
                    "sessions": first, "last_session": fresh.get(last["native_id"], last["native_id"]),
                    "updated": max(r["updated"] for r in members), "workspace": members[0]["workspace"],
                    "task_id": next((r["task_id"] for r in members if r["task_id"]), None),
                    "last_agent": last["agent"]})
    # A follow-up can arrive before the first native session has been created.
    query = "SELECT conversation,folder,target,created FROM waiting_messages"
    if workspace is not None:
        query += " WHERE folder=?"
    for chat, folder, target, created in db.execute(query + " ORDER BY created", params):
        if chat in groups:
            continue
        groups[chat] = []
        agent = json.loads(target)[2]
        out.append(dict(id=chat, workspace=folder, title="Waiting messages", updated=created,
                        agents=[agent], entries=[], sessions={}, task_id=None, last_agent=agent, last_session=None))
    out.sort(key=lambda c: -c["updated"])
    return out[:limit] if limit is not None else out


def conversation_name(db, conversation, original=None):
    """The shown name, with the stored first title as a fallback."""
    import history
    import redact
    from textsafe import clean

    if original is None:
        row = db.execute("""
            SELECT title FROM agent_sessions AS s
            WHERE conversation=? OR (native_id=? AND COALESCE(conversation, '')='')
            ORDER BY COALESCE(NULLIF((SELECT MIN(started) FROM turns WHERE native_id=s.native_id), 0),
                              s.updated), s.rowid LIMIT 1
        """, (conversation, conversation)).fetchone()
        original = row[0] if row is not None else ""
    original = clean(original)
    if history.is_chat_filler(original):
        prompt = history.first_chat_message(db, conversation)
        if prompt is not None:
            return title_for(prompt, "Chat")
    return redact.text(original)


def turn_models_by_conversation(db):
    """Every reported turn model, including models no entry uses anymore."""
    models = {}
    for conversation, model in db.execute("""
        SELECT DISTINCT COALESCE(NULLIF(t.conversation, ''), NULLIF(s.conversation, ''), s.native_id), t.model
        FROM turns AS t LEFT JOIN agent_sessions AS s ON t.native_id=s.native_id
        WHERE t.model IS NOT NULL AND t.model<>''
    """):
        models.setdefault(conversation, set()).add(model)
    return models


def store_context(db, native_id, agent, used, size):
    """The last context reading of a session (how full its window is). Never raises."""
    try:
        with db:
            db.execute("INSERT INTO context(native_id, agent, used, size, observed) VALUES (?, ?, ?, ?, ?) "
                       "ON CONFLICT(native_id) DO UPDATE SET used=excluded.used, size=excluded.size, "
                       "observed=excluded.observed", (native_id, agent, int(used), int(size), time.time()))
    except (sqlite3.Error, TypeError, ValueError):
        pass


def store_terminal_run(db, conversation, started, finished, cwd, command, output, state, code):
    """A terminal-mode command of a conversation, as shown (never sent to an agent). Returns an
    error text, or None."""
    import redact
    try:
        with db:
            db.execute("INSERT INTO terminal_runs(conversation, started, finished, cwd, command, output, state, code) "
                       "VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                       stored((conversation, started, finished, path_key(cwd), redact.command(command),
                               redact.text(output), state, code)))
    except sqlite3.Error as exc:
        return str(exc)
    return None


def terminal_runs(db, conversation):
    try:
        return db.execute("SELECT * FROM terminal_runs WHERE conversation=? ORDER BY finished",
                          (conversation,)).fetchall()
    except sqlite3.Error:
        return []


def context_of(db, native_id):
    """(used, size) last seen for this session, or None."""
    if not native_id:
        return None
    try:
        row = db.execute("SELECT used, size FROM context WHERE native_id=?", (native_id,)).fetchone()
    except sqlite3.Error:
        return None
    return (row[0], row[1]) if row and row[1] else None


def setting(db, key, default=None):
    row = db.execute("SELECT value FROM settings WHERE key=?", (key,)).fetchone()
    return row[0] if row else default


def set_setting(db, key, value):
    """Returns False when the database refused the write (locked, read-only, full)."""
    return set_settings(db, [(key, value)])


def set_settings(db, pairs):
    """Save related choices together so another window sees the whole change."""
    try:
        with db:
            _put_settings(db, pairs)
        return True
    except sqlite3.Error:
        return False


def _put_settings(db, pairs):
    db.executemany("INSERT INTO settings(key, value) VALUES (?, ?) "
                   "ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                   (stored(pair) for pair in pairs))


_checkpoint_requests = {}


@contextmanager
def checkpoints(db):
    """Truncate old WAL frames after committed deletes, with a separate connection."""
    path = db.execute("PRAGMA database_list").fetchone()[2]
    if not path:
        yield
        return
    uri = Path(path).as_uri() + "?mode=rw"
    request = threading.Event()
    closing_window = threading.Event()

    def worker():
        while request.wait():
            request.clear()
            last = closing_window.is_set()
            try:
                with closing(sqlite3.connect(uri, uri=True, timeout=0)) as writer:
                    # Copy the backlog without holding the writer lock. Only the final
                    # reset needs that lock. A pinned snapshot can wait until next time.
                    busy, frames, copied = writer.execute("PRAGMA wal_checkpoint(PASSIVE)").fetchone()
                    if not busy and frames == copied:
                        writer.execute("PRAGMA wal_checkpoint(TRUNCATE)").fetchone()
            except sqlite3.Error:
                pass  # A busy reader or writer can leave frames for the next attempt.
            if last:
                return

    thread = threading.Thread(target=worker, name="xframe-wal", daemon=True)
    thread.start()
    _checkpoint_requests[db] = request
    request.set()  # A hard close may have interrupted the previous window's cleanup.
    try:
        yield
    finally:
        del _checkpoint_requests[db]
        closing_window.set()
        request.set()
        thread.join()


def checkpoint_after_delete(db):
    if request := _checkpoint_requests.get(db):
        request.set()


def draft_original(db, key, value):
    if value is None:
        return None
    row = db.execute("SELECT original FROM draft_originals WHERE slot=? AND display_value=?", (key, value)).fetchone()
    return row[0] if row else value


def put_draft(db, key, value, original=None):
    """Inside the caller's transaction. Older windows continue to see their masked draft."""
    if value is None:
        return db.execute("DELETE FROM settings WHERE key=?", (key,)).rowcount
    else:
        db.execute("INSERT INTO settings(key,value) VALUES (?,?) ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                   (key, value))
        if original is not None and original != value:
            db.execute("INSERT OR REPLACE INTO draft_originals VALUES (?,?,?)", (key, value, original))


def write_draft(db, key, value, moved_from=None, *, settings=(), returned=(), original=None):
    """Write or clear a draft and its related settings in one transaction.

    When a draft moves, clear the old slot if nobody else saved there.
    """
    try:
        with db:
            deleted = put_draft(db, key, value, original)
            if returned:
                db.executemany("DELETE FROM waiting_messages WHERE id=?", ((key,) for key in returned))
            if moved_from is not None:
                db.execute("DELETE FROM settings WHERE key=? AND value=?", moved_from)
            if settings:
                _put_settings(db, settings)
        if deleted or returned or moved_from:
            checkpoint_after_delete(db)
        return True
    except sqlite3.Error:
        return False


def history(db, workspace, limit=200):
    rows = db.execute("SELECT text FROM input_history WHERE workspace=? ORDER BY id DESC LIMIT ?",
                      (path_key(workspace), limit)).fetchall()
    return [row[0] for row in reversed(rows)]


def append_input(db, workspace, text):
    import redact
    db.execute("INSERT INTO input_history(workspace, text, stamp) VALUES (?, ?, ?)",
               stored((path_key(workspace), redact.text(text), time.time())))


def remember_input(db, workspace, text):
    try:
        with db:
            append_input(db, workspace, text)
    except sqlite3.Error:
        pass     # input history is a convenience; never block a message on it


def state_dir():
    """Per-user state (session locks). XFRAME_STATE_DIR overrides it, for tests."""
    override = os.environ.get("XFRAME_STATE_DIR")
    return Path(override) if override else Path.home() / ".local/state/xframe"


def database_lock_dir(db):
    database = Path(db.execute("PRAGMA database_list").fetchone()[2])
    return database.parent / (database.name + ".locks")


class SessionLock:
    """Exclusive per-session lock in two places: per user, and next to the database."""

    def __init__(self, db, native_id):
        try:
            native_id = str(uuid.UUID(str(native_id)))
        except ValueError:
            raise StaleSession(f"This conversation's stored id ({str(native_id)[:40]!r}) is not a valid session "
                               f"id, so it cannot be continued.") from None
        self.paths = [directory / native_id for directory in
                      (state_dir() / "session-locks", database_lock_dir(db))]
        self.handles = []

    def acquire(self):
        try:
            for path in self.paths:
                try:
                    private_files.directory(path.parent)
                    handle = private_files.open_file(path, "a")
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
    return " ".join(redact.terminal(prompt)[:400].split())[:72] or f"{name} session"


def create_session(db, agent, workspace, title, task_id=None, native_id=None, conversation=None,
                   model=None, effort=None, entry_choice=None, fresh_from=None, *, awareness=False):
    """Save a native ID the agent's adapter reserved (agents.get(agent).start_session), in a
    conversation (its own when none is named), with the model and effort of its entry."""
    if native_id is None:
        import agents
        native_id = agents.get(agent).start_session(workspace, title)
    with db:
        db.execute("INSERT INTO agent_sessions(native_id, agent, workspace, title, task_id, updated, last_exit, "
                   "conversation, model, effort) VALUES (?, ?, ?, ?, ?, ?, NULL, ?, ?, ?)",
                   stored((native_id, agent, path_key(workspace), title, task_id, time.time(),
                           conversation or native_id, model or "", effort or "")))
        if entry_choice:
            db.execute("UPDATE waiting_messages SET target=json_set(target,'$[0]',?) WHERE conversation=? "
                       "AND json_extract(target,'$[1]')=?", (native_id, conversation, entry_choice))
            db.execute("DELETE FROM settings WHERE key=?", (entry_choice,))
        if fresh_from:
            db.execute("INSERT INTO settings(key, value) VALUES (?, ?)",
                       (f"fresh.session:{conversation}:{native_id}", fresh_from))
        if awareness:
            db.execute("INSERT INTO settings(key, value) VALUES (?, '1')", (f"aware.session:{native_id}",))
    return native_id


async def save_session(db, agent, workspace, title, task_id, native_id, attempts=20, conversation=None,
                       model=None, effort=None, entry_choice=None, fresh_from=None, *, awareness=False):
    """create_session, but patient with a database another process holds: short busy waits
    between pauses that let the screen keep working. Raises ProtocolError in plain words."""
    import asyncio
    previous = db.execute("PRAGMA busy_timeout").fetchone()[0]
    db.execute("PRAGMA busy_timeout=150")
    try:
        for attempt in range(attempts):
            try:
                return create_session(db, agent, workspace, title, task_id, native_id, conversation,
                                      model, effort, entry_choice, fresh_from, awareness=awareness)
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
            db.execute("DELETE FROM settings WHERE key=?", (f"aware.session:{native_id}",))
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
    query += (" AND" if workspace is not None else " WHERE") + " COALESCE(conversation, '') NOT LIKE 'job:%'"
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


last_closed = []     # what the keeper closed after the last native run (agents/keeper.py)


def native_error_tail(tail):
    """Redact before selecting the last nonempty lines, including folded headers."""
    import redact

    return "\n".join([line for line in redact.terminal(tail).splitlines() if line.strip()][-3:])


def run_native(argv, workspace, lock_fds, *, echo_stderr=True):
    """Run the interactive CLI in the foreground of this terminal.

    Returns (exit code, the last lines it wrote to stderr). The native window can show
    stderr as it comes. Line mode keeps it off the chat terminal and shows a masked tail
    if the program fails.
    The lock handles are passed down: a native terminal can outlive XFRAME (it is in the
    foreground of the user's terminal) and keeps the session locked while it runs.
    """
    import threading
    tty_state = termios.tcgetattr(sys.stdin) if sys.stdin.isatty() else None
    # The foreground CLI receives terminal interrupts; this process just waits.
    # A Python handler (not SIG_IGN) so the child does not inherit "ignore".
    previous = signal.signal(signal.SIGINT, lambda *_: None)
    tail = bytearray()
    global last_closed
    last_closed = []
    report = None
    try:
        from agents.base import kept           # what it leaves running is closed when it ends
        argv, report = kept(argv, die=False, native=True)
        process = subprocess.Popen(argv, cwd=workspace, pass_fds=lock_fds, stderr=subprocess.PIPE)

        def tee():
            out = sys.__stderr__.buffer if echo_stderr and hasattr(sys.__stderr__, "buffer") else None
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
        from agents.base import closed_names
        last_closed = closed_names(report)
    finally:
        signal.signal(signal.SIGINT, previous)
        if tty_state is not None:
            termios.tcsetattr(sys.stdin, termios.TCSANOW, tty_state)
    return code, tail.decode("utf-8", "replace")


def is_locked(native_id):
    """True when some process holds this session's per-user lock right now."""
    return _lock_held(state_dir() / "session-locks" / str(native_id)) is True


def database_lock_held(db, native_id):
    """Check the session lock shared by windows on this database. None means unknown."""
    try:
        native_id = str(uuid.UUID(str(native_id)))
    except ValueError:
        return None
    return _lock_held(database_lock_dir(db) / native_id)


def _lock_held(path):
    try:
        with path.open("r") as handle:
            fcntl.flock(handle, fcntl.LOCK_SH | fcntl.LOCK_NB)
    except BlockingIOError:
        return True
    except OSError:
        return None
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
