"""Event log of interactive turns: what the agent CLI reported, per session and attempt.

One row per turn (an execution attempt) and one row per event in it. Only what
the CLI streams really expose is stored; nothing is invented. Turns typed in
the agent's own terminal are not captured: a "native" turn row records only
that the native terminal ran, when, and its exit code.

Outcomes: running (not finished yet, or XFRAME died), completed, failed,
interrupted, crashed (no result from the agent, or killed by a signal), native.

Writes never raise: a full disk or a locked database must not break a running
turn. The caller gets the error message instead.
"""

import asyncio
import json
import re
import sqlite3
import time
from weakref import WeakValueDictionary

import chat_memory
import redact
import sessions
import textsafe

OVERLAP_NOTE = "Another agent was also working during this reply; some of these changes may be its."
TURN_NEVER_FINISHED = "This turn never finished: XFRAME stopped while it ran."
_RETIRED_EVIDENCE_SUFFIX = re.compile(
    r"(?: · (?:no test run seen|last test run failed|tests (?:last ran before|ran after) the last change"
    r"(?: xframe saw)?))+$")


def initialize(db):
    import time as _time
    existed = db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='turns'").fetchone()
    db.executescript("""
        CREATE TABLE IF NOT EXISTS turns (
            id INTEGER PRIMARY KEY, native_id TEXT NOT NULL, agent TEXT NOT NULL,
            task_id INTEGER, model TEXT, started REAL NOT NULL, finished REAL,
            exit_code INTEGER, outcome TEXT NOT NULL DEFAULT 'running', conversation TEXT);
        CREATE INDEX IF NOT EXISTS turns_session ON turns(native_id, id);
        CREATE TABLE IF NOT EXISTS turn_events (
            id INTEGER PRIMARY KEY, turn_id INTEGER NOT NULL REFERENCES turns(id),
            seq INTEGER NOT NULL, stamp REAL NOT NULL, kind TEXT NOT NULL, payload TEXT NOT NULL);
        CREATE INDEX IF NOT EXISTS turn_events_turn ON turn_events(turn_id, seq);
        -- The saved-chats list counts open reviews: it must find them without reading every message.
        CREATE INDEX IF NOT EXISTS turn_events_review ON turn_events(turn_id) WHERE kind='chat_review';
        CREATE INDEX IF NOT EXISTS turn_events_review_offer ON turn_events(turn_id) WHERE kind='chat_review_offer';
        CREATE TABLE IF NOT EXISTS chat_wakes (
            native_id TEXT PRIMARY KEY, conversation TEXT NOT NULL, turn_id INTEGER NOT NULL,
            token TEXT UNIQUE, requested REAL NOT NULL, deadline REAL, delay INTEGER,
            targets TEXT NOT NULL, due REAL, reason TEXT, last_sent REAL);
        CREATE INDEX IF NOT EXISTS chat_wakes_chat ON chat_wakes(conversation) WHERE token IS NOT NULL;
    """)
    if db.execute("SELECT 1 FROM pragma_table_info('turns') WHERE name='conversation'").fetchone():
        chat_memory.initialize(db)
    # When this database started keeping turns: a conversation last used before that comes
    # from an XFRAME that kept no history (0.2.0), which is said instead of a wrong reason.
    try:
        if db.execute("SELECT 1 FROM settings WHERE key='history-since'").fetchone() is None:
            first = db.execute("SELECT MIN(started) FROM turns").fetchone()[0] if existed else None
            with db:
                db.execute("INSERT OR IGNORE INTO settings(key, value) VALUES ('history-since', ?)",
                           (str(first or _time.time()),))
    except Exception:          # no settings table (sessions not initialized): nothing to note
        pass


def outcome(code, interrupted, done):
    """How a turn ended. A turn without the agent's own result is never 'completed'."""
    if interrupted:
        return "interrupted"
    if code is None or code < 0 or done is None:
        return "crashed"
    if code == 0 and done.ok:
        return "completed"
    return "failed"


class TurnLog:
    """Writes one turn. Interactive writers can hold failed writes and retry them in order."""

    RETRY_SECONDS = 2
    LOCK_RETRY_SECONDS = .2
    LOCK_PATIENCE = 5

    # The window shares one connection for its turns. A row left open by another
    # connection or by a previous process does not have a live log here.
    _active = WeakValueDictionary()

    def __init__(self, db, native_id, agent, task_id=None, kind="interactive", *, on_save=None):
        self.db = db
        self.turn_id = None
        self.seq = 0
        self.deferred_memory = False
        self.error = None
        self.on_save = on_save
        self.pending = {}
        self.retry_timer = None
        self.failed_at = None        # when the writes began to fail
        self.told = False            # the caller has been told that saving fails
        self.lock_wait = False       # another writer holds the database: retried quietly for a while
        started = time.time()

        def opening():
            self._open(native_id, agent, task_id, kind, started)
        # The turn's own row waits for another writer like any write did before: its id is needed now.
        if not self._try(opening) and self.on_save is not None:
            self.pending[object()] = opening
            self._retry_later()

    @classmethod
    def active_turns(cls, db):
        return {turn_id for connection, turn_id in list(cls._active) if connection is db}

    def _open(self, native_id, agent, task_id, kind, started):
        with self.db:
            # The turn belongs to its session's conversation.
            turn_id = self.db.execute(
                "INSERT INTO turns(native_id, agent, task_id, started, outcome, conversation) VALUES "
                "(?, ?, ?, ?, ?, COALESCE((SELECT conversation FROM agent_sessions WHERE native_id=?), ?))",
                (native_id, agent, task_id, started, "native" if kind == "native" else "running",
                 native_id, native_id),
            ).lastrowid
        self.turn_id = turn_id
        if task_id is None and kind != "native":
            self._active[self.db, turn_id] = self

    def _try(self, action):
        try:
            action()
        except sqlite3.Error as exc:
            now = time.monotonic()
            if self.error is None:
                self.error, self.failed_at = str(exc), now
            # Another window or a job writing at the same moment is not a failed save: the write
            # is tried again quietly, and said only when it has not worked for LOCK_PATIENCE.
            locked = ((getattr(exc, "sqlite_errorcode", None) or 0) & 0xff) in (5, 6)   # busy, locked
            self.lock_wait = locked and now - self.failed_at < self.LOCK_PATIENCE
            if self.on_save is not None and not self.told and not self.lock_wait:
                self.told = True
                self.on_save(self, self.error)
            return False
        return True

    def _retry_later(self, delay=None):
        if delay is None:
            delay = self.LOCK_RETRY_SECONDS if self.lock_wait else self.RETRY_SECONDS
        self.retry_timer = asyncio.get_running_loop().call_later(delay, self.retry)

    def _submit(self, action, key=None):
        if self.on_save is None:
            if not self.error:
                self._try(action)
            return
        self.pending[object() if key is None else key] = action
        if self.retry_timer is None:
            self.retry()

    def retry(self, *, drain=False):
        if self.retry_timer is not None:
            self.retry_timer.cancel()
            self.retry_timer = None
        if not self.pending:
            return
        # A competing SQLite writer must not block typing or interrupt for the
        # connection's usual timeout. The next retry can take the lock instead.
        timeout = self.db.execute("PRAGMA busy_timeout").fetchone()[0]
        self.db.execute("PRAGMA busy_timeout=0")
        deadline = time.monotonic() + .01
        delay = None
        try:
            while self.pending:
                key = next(iter(self.pending))
                if not self._try(self.pending[key]):
                    break
                del self.pending[key]
                if not drain and time.monotonic() >= deadline:
                    delay = 0
                    break
        finally:
            self.db.execute(f"PRAGMA busy_timeout={int(timeout)}")
        if self.pending:
            self._retry_later(delay)
        elif self.error is not None:
            self.error, self.failed_at, self.lock_wait, self.told = None, None, False, False
            self.on_save(self, None)

    def next_seq(self):
        self.seq += 1
        return self.seq

    def event(self, kind, *, for_turn=None, replace_seq=None, waiting_id=None, **payload):
        if self.on_save is None and (self.turn_id is None or self.error):
            return

        if kind == "chat_evidence":
            # Keep exact lookup names alongside the labels older readers use.
            payload["exact_paths"] = True
            for group in ("files", "projects", "start_commits"):
                if group in payload:
                    payload[group] = [dict(row) for row in payload[group]]
            for item, key in _evidence_paths(payload):
                path = item[key]
                label = textsafe.clean(path, tab=None)
                redacted = redact.path(path)
                if redacted != path or redact.path(label) != label:
                    item[key] = redact.path(textsafe.clean(redacted, tab=None))
                elif (encoded := textsafe.path_key(path)) != path:
                    item[key + "_key"] = encoded
        if kind in ("tool_start", "tool_end") and payload.get("paths"):
            payload["paths"] = [dict(row, path=redact.path(row["path"])) for row in payload["paths"]]
        saved = redact.deep(payload)
        if kind in ("tool_start", "tool_end") and saved.get("summary") and (shell := saved.get("shell")):
            # The whole command still has the line breaks that delimit headers.
            saved["summary"] = textsafe.one_line(redact.command(shell), 400)
        fields = textsafe.stored(saved)   # no secrets, no control bytes stored
        return self._event(kind, json.dumps(fields), replace_seq, for_turn, fields, waiting_id)

    def text_event(self, data, replace_seq):
        """Write a reply payload already cleaned and encoded by the recorder."""
        if self.on_save is None and (self.turn_id is None or self.error):
            return
        self._event("text", data, replace_seq, None)

    def _event(self, kind, data, replace_seq, for_turn, fields=None, waiting_id=None):
        seq = self.next_seq() if replace_seq is None else replace_seq
        stamp = time.time()

        def write():
            with self.db:
                if waiting_id:
                    self.db.execute("DELETE FROM waiting_messages WHERE id=?", (waiting_id,))
                if kind == "user" and (boundary := fields.get("memory_boundary")):
                    self.db.execute("DELETE FROM memory_boundary WHERE session=(SELECT native_id FROM turns WHERE id=?) "
                                    "AND event=?", (self.turn_id, boundary))
                if for_turn is None:
                    if replace_seq is not None and self.db.execute(
                            "UPDATE turn_events SET payload=? WHERE turn_id=? AND seq=?",
                            (data, self.turn_id, seq)).rowcount:
                        return
                    inserted = self.db.execute(
                        "INSERT INTO turn_events(turn_id, seq, stamp, kind, payload) VALUES (?, ?, ?, ?, ?)",
                        (self.turn_id, seq, stamp, kind, data))
                    if kind == "user":
                        if chat_memory.sync_turn(self.db, self.turn_id, inserted.lastrowid, fields):
                            self.deferred_memory = True
                    elif kind == "notice" and (fields.get("compaction") or {}).get("boundary_id"):
                        self.db.execute("INSERT OR REPLACE INTO memory_boundary SELECT native_id,? FROM turns WHERE id=?",
                                        (inserted.lastrowid, self.turn_id))
                else:
                    self.db.execute("INSERT INTO turn_events(turn_id, seq, stamp, kind, payload) "
                                    "SELECT ?, COALESCE(MAX(seq), 0)+1, ?, ?, ? FROM turn_events WHERE turn_id=?",
                                    (for_turn, stamp, kind, data, for_turn))
                    if kind == "chat_review":
                        chat_memory.review_question(self.db, for_turn, fields)
        def deliver():
            write()
            sessions.checkpoint_after_delete(self.db)

        self._submit(deliver if waiting_id else write, None if waiting_id else replace_seq)
        return seq

    def model(self, name):
        self._submit(lambda: self._update("model=?", name))

    def finish(self, code, result, *, immediate=False):
        if self.turn_id is not None:
            self._active.pop((self.db, self.turn_id), None)
        finished = time.time()

        def write():
            self._active.pop((self.db, self.turn_id), None)
            with self.db:
                self.db.execute("UPDATE turns SET finished=?, exit_code=?, outcome=? WHERE id=?",
                                (finished, code, result, self.turn_id))
                chat_memory.sync_turn(self.db, self.turn_id)

        if immediate:
            self.retry(drain=True)
            # A fresh session may switch only while this writer still holds its locks.
            return not self.pending and self.turn_id is not None and self._try(write)
        if self.on_save is not None:
            self._submit(write)
        elif self.turn_id is not None:
            self._try(write)

    def _update(self, columns, *values):
        with self.db:
            self.db.execute(f"UPDATE turns SET {columns} WHERE id=?", (*textsafe.stored(values), self.turn_id))


def interrupt_running_turn(db, turn_id, finished):
    """Close a linked turn during recovery, inside the caller's transaction."""
    if turn_id is not None:
        changed = db.execute("UPDATE turns SET outcome='interrupted', finished=? WHERE id=? AND outcome='running'",
                             (finished, turn_id)).rowcount
        if changed:
            # Keep the last-seen time for overlap checks. It is not a measured finish.
            db.execute("INSERT INTO turn_events(turn_id,seq,stamp,kind,payload) "
                       "SELECT ?, coalesce(max(seq),0)+1, ?, 'recovered', '{}' FROM turn_events WHERE turn_id=?",
                       (turn_id, finished, turn_id))
            chat_memory.sync_turn(db, turn_id)
        return changed
    return 0


def recover_running_turns(db, conversation=None):
    """Close turns whose session locks were released, inside the caller's transaction."""
    from sessions import database_lock_held

    query = "SELECT id, native_id FROM turns WHERE outcome='running'"
    params = ()
    if conversation is not None:
        query += (" AND (conversation=? OR (conversation IS NULL AND native_id IN "
                  "(SELECT native_id FROM agent_sessions WHERE conversation=?)))")
        params = (conversation, conversation)
    # The end is the last moment the turn is known to have lived (its last saved event), not the
    # time of this recovery: a later end would overlap turns that ran after it died.
    last = "SELECT max(t.started, coalesce((SELECT max(stamp) FROM turn_events WHERE turn_id=t.id), 0)) FROM turns t WHERE t.id=?"
    return sum(interrupt_running_turn(db, turn_id, db.execute(last, (turn_id,)).fetchone()[0])
               for turn_id, native_id in db.execute(query, params).fetchall()
               if database_lock_held(db, native_id) is False)


def overlapping_turn(db, turn_id, *, pending=(), observed_end=None):
    """Check saved time ranges and unfinished turns known to be running in this window."""
    if not isinstance(turn_id, int):
        return False
    rows = db.execute("""
        SELECT other.id, other.finished FROM turns t JOIN turns other
          ON other.conversation = t.conversation AND other.native_id != t.native_id
        WHERE t.id = ? AND t.started < COALESCE(t.finished, ?)
          AND other.task_id IS NULL AND other.started < COALESCE(t.finished, ?)
          AND (other.finished IS NULL OR (other.finished > t.started AND other.finished > other.started))
        """, (turn_id, observed_end, observed_end))
    return any(finished is not None or other in pending for other, finished in rows)


def _evidence_paths(book):
    if book.get("folder"):
        yield book, "folder"
    for row in book.get("files", ()):
        yield row, "path"
        if row.get("renamed_from"):
            yield row, "renamed_from"
        if row.get("project") is not None:
            yield row, "project"
    for project in book.get("projects", ()):
        yield project, "path"
    for repo in book.get("start_commits", ()):
        yield repo, "path"


def _event_payload(kind, payload):
    # A database from before storage cleaning may hold escapes.
    data = textsafe.stored(json.loads(payload))
    if kind == "chat_evidence":
        if isinstance(data.get("text"), str):
            data["text"] = _RETIRED_EVIDENCE_SUFFIX.sub("", data["text"])
        for item, key in _evidence_paths(data):
            if encoded := item.pop(key + "_key", None):
                item[key] = textsafe.path_from_key(encoded)
    return data


def review_change_line(count):
    files = f"{count:,} file{'' if count == 1 else 's'}"
    return f"{files} changed during the review, which was look-only"


def merge_hook(rows, hook):
    """Join a lifecycle update and a tool denial when the agent supplies both IDs."""
    hook_id, tool_id = hook.get("id"), hook.get("tool_id")
    if not isinstance(hook_id, str):
        hook_id = ""
    if not isinstance(tool_id, str):
        tool_id = ""
    if not hook_id and not tool_id:
        return
    if hook_id and tool_id:
        rows.pop(("tool", tool_id), None)
    key = ("hook", hook_id) if hook_id else ("tool", tool_id)
    previous = rows.get(key, {})
    if hook.get("blocked") is not None or previous.get("blocked") is None:
        for field in ("tool", "message"):
            if not hook.get(field) and previous.get(field):
                hook[field] = previous[field]
        rows[key] = hook


def legacy_hook_block(tool):
    # Claude's tool result identifies both the hook event and the denied tool.
    name, output = tool.get("name"), tool.get("output")
    return (tool.get("state") == "error" and "hook_blocked" not in tool and
            isinstance(name, str) and bool(name) and isinstance(output, str)
            and output.startswith(f"PreToolUse:{name} hook error:"))


def _saved_book(db, turn_id, book, *, details=False):
    # Older books called a blocked Bash invocation a failed command. The original
    # Claude tool result still distinguishes these denials from a command that ran.
    if "hooks" not in book and any(cmd.get("state") == "error" for cmd in book.get("commands", ())):
        results = db.execute("""
            SELECT e.payload FROM turn_events e JOIN turns t ON t.id=e.turn_id
            WHERE t.id=? AND t.agent='claude' AND e.kind='tool_end'
              AND json_extract(e.payload, '$.state')='error'
        """, (turn_id,))
        blocked = set()
        for (raw,) in results:
            item = json.loads(raw)
            if item.get("hook_blocked") is True or legacy_hook_block(item):
                blocked.add(item["id"])
        if blocked:
            import chat_evidence
            book["commands"] = [cmd for cmd in book["commands"] if cmd.get("id") not in blocked]
            changed = [row for row in book["files"] if row["kind"] != "reported"]
            book["text"] = chat_evidence.summary(book, changed)
    reviewing = book.get("reviewing")
    if not book.get("exact_paths") and (details or reviewing) and overlapping_turn(db, turn_id):
        notes = book.setdefault("notes", [])
        if OVERLAP_NOTE not in notes:
            notes.append(OVERLAP_NOTE)
    if reviewing and (count := sum(row["kind"] != "reported" for row in book["files"])):
        _, separator, suffix = book.get("text", "").partition(" · ")
        book["text"] = review_change_line(count) + separator + suffix
    return book


def load(db, native_id, max_turns=40):
    """The last max_turns turns: [(turn row, [(kind, payload)])], and how many older ones were left out."""
    total = db.execute("SELECT count(*) FROM turns WHERE native_id=?", (native_id,)).fetchone()[0]
    rows = db.execute("SELECT * FROM turns WHERE native_id=? ORDER BY id DESC LIMIT ?",
                      (native_id, max_turns)).fetchall()[::-1]
    result = []
    for row in rows:
        result.append((row, turn_events(db, row["id"])))
    return result, max(0, total - len(rows))


def folder_user_values(db, folder, field):
    path = "$." + field
    return db.execute("""
        SELECT json_extract(e.payload, ?) FROM agent_sessions s
          JOIN turns t ON t.native_id=s.native_id JOIN turn_events e ON e.turn_id=t.id
         WHERE s.workspace=? AND e.kind='user' AND
               json_type(CASE WHEN json_valid(e.payload) THEN e.payload ELSE '{}' END, ?) IS NOT NULL
         ORDER BY t.id DESC, e.seq DESC
    """, (path, textsafe.path_key(folder), path))


def turn_events(db, turn_id):
    """Read chat events. Configuration snapshots are used to compare instructions."""
    logged = []
    for kind, payload in db.execute("SELECT kind, payload FROM turn_events "
                                    "WHERE turn_id=? AND kind!='config_snapshot' ORDER BY seq", (turn_id,)):
        data = _event_payload(kind, payload)
        logged.append((kind, _saved_book(db, turn_id, data) if kind == "chat_evidence" else data))
    return logged


def is_replaced(db, turn_id):
    return db.execute("SELECT 1 FROM turn_events WHERE turn_id=? AND kind='replaced' LIMIT 1",
                      (turn_id,)).fetchone() is not None


def present_turn_sql(turn_id="t.id"):
    """SQL predicate for a turn in the chat's current state.

    Replaced source turns and edit-fork turns that never committed stay in the record, but
    hand-overs and memory do not treat them as current chat history.
    """
    return f"""NOT EXISTS (
        SELECT 1 FROM turn_events replaced
        WHERE replaced.turn_id={turn_id} AND replaced.kind='replaced')
      AND NOT (
        EXISTS (SELECT 1 FROM turn_events attempt
                WHERE attempt.turn_id={turn_id} AND attempt.kind='user'
                  AND json_valid(attempt.payload)
                  AND json_extract(attempt.payload,'$.edit_original') IS NOT NULL)
        AND NOT EXISTS (SELECT 1 FROM turn_events source
                        WHERE source.kind='replaced' AND json_valid(source.payload)
                          AND json_extract(source.payload,'$.by')={turn_id}))"""


def user_messages(db, turn_id):
    """Owner and xframe prompts in a turn, including messages read mid-reply."""
    for stamp, payload in db.execute("SELECT stamp, payload FROM turn_events WHERE turn_id=? "
                                     "AND kind='user' ORDER BY seq", (turn_id,)):
        yield stamp, _event_payload("user", payload)


def command_events(db, turn_id):
    """Saved observations, including when xframe received each tool event."""
    for kind, stamp, payload in db.execute(
            "SELECT kind, stamp, json_remove(payload, '$.output') FROM turn_events WHERE turn_id=? "
            "AND kind IN ('tool_start', 'tool_end') AND json_extract(payload, '$.name') IN ('Bash', 'Shell') "
            "ORDER BY seq", (turn_id,)):
        yield kind, stamp, textsafe.stored(json.loads(payload))


def exit_recorded(db, turn_id):
    return db.execute("SELECT 1 FROM turn_events WHERE turn_id=? AND kind='exit' LIMIT 1",
                      (turn_id,)).fetchone() is not None


def evidence_replies(db, conversation, limit=-1, *, native_id=None, finished_only=True, entry_history=False):
    """Reply identities and first owner message, including reviews attached to the entry."""
    entry = sessions.entry_sessions(db, conversation, native_id) if native_id and entry_history else [native_id]
    return db.execute("""
        SELECT t.id, t.agent, t.started, t.outcome,
               (SELECT json_extract(u.payload, '$.text') FROM turn_events u
                WHERE u.turn_id=t.id AND u.kind='user' ORDER BY u.seq LIMIT 1) AS prompt
        FROM turns t
        WHERE (t.conversation=:conversation OR (t.conversation IS NULL AND t.native_id IN
               (SELECT native_id FROM agent_sessions WHERE conversation=:conversation)))
          AND t.task_id IS NULL AND t.outcome NOT IN ('running', 'native')
          AND (NOT :finished_only OR t.outcome='completed')
          AND (:native_id IS NULL OR t.native_id IN (SELECT value FROM json_each(:entry)) OR EXISTS (
               SELECT 1 FROM turn_events r
               JOIN turns source ON source.id=json_extract(r.payload, '$.review_turn')
               WHERE r.turn_id=t.id AND r.kind='user'
                 AND source.native_id IN (SELECT value FROM json_each(:entry))))
          AND NOT EXISTS (SELECT 1 FROM turn_events u WHERE u.turn_id=t.id AND u.kind='user'
               AND (json_extract(u.payload, '$.plan') OR json_extract(u.payload, '$.advice')))
        ORDER BY COALESCE(t.finished, t.started) DESC, t.id DESC LIMIT :limit
        """, dict(conversation=conversation, finished_only=finished_only, native_id=native_id,
                  entry=json.dumps(entry), limit=limit)).fetchall()


def reply_evidence(db, turn_id):
    row = db.execute("SELECT payload FROM turn_events WHERE turn_id=? AND kind='chat_evidence'",
                     (turn_id,)).fetchone()
    return _saved_book(db, turn_id, _event_payload("chat_evidence", row[0]), details=True) if row else None


def evidence_review_events(db, turn_id):
    for kind, payload in db.execute("SELECT kind, payload FROM turn_events WHERE turn_id=? "
                                    "AND kind IN ('user', 'chat_review') ORDER BY seq", (turn_id,)):
        yield kind, _event_payload(kind, payload)


def final_answers(db, turn_id):
    """Completed text segments, newest first."""
    for (raw,) in db.execute("SELECT payload FROM turn_events WHERE turn_id=? AND kind='text' "
                             "AND json_extract(payload, '$.partial') IS NOT TRUE ORDER BY seq DESC", (turn_id,)):
        data = textsafe.stored(json.loads(raw))
        if data.get("text", "").strip():
            yield data


def final_answer(db, turn_id):
    """The last final answer, leaving out commentary saved as partial text."""
    return next(final_answers(db, turn_id), {})


def chat_reviews(db, turn_id):
    for (raw,) in db.execute("SELECT payload FROM turn_events WHERE turn_id=? AND kind='chat_review' ORDER BY seq",
                             (turn_id,)):
        yield textsafe.stored(json.loads(raw))


_FILLER = {"hi", "hello", "hey", "boss", "yo", "ok", "okay", "test", "clear"}
_COMMAND = re.compile(r"^/[\w-]+(?![\w/-])")
_WORD = re.compile(r"[^\W_]+")


def is_chat_filler(text):
    words = _WORD.findall(_COMMAND.sub("", text.lstrip(), count=1).lower())
    return sum(map(len, words)) < 4 or all(word in _FILLER for word in words)


def first_chat_message(db, conversation):
    """First substantial owner message by event time, including across concurrent turns."""
    turns = db.execute("""
        SELECT id, started FROM turns WHERE conversation=?
        UNION ALL
        SELECT id, started FROM turns
        WHERE COALESCE(conversation, '')='' AND native_id IN (
            SELECT native_id FROM agent_sessions WHERE conversation=?
            UNION SELECT native_id FROM agent_sessions WHERE native_id=? AND COALESCE(conversation, '')='')
        ORDER BY started, id
    """, (conversation, conversation, conversation))
    first = None
    for turn_id, started in turns:
        if first is not None and started > first[0]:
            break
        # Seek by turn_id. Once a name is found there is no need to read later turns' events.
        events = db.execute(
            "SELECT stamp, seq, payload FROM turn_events WHERE turn_id=? AND kind='user' ORDER BY seq",
            (turn_id,))
        for stamp, seq, raw in events:
            try:
                payload = json.loads(raw)
            except ValueError:
                continue
            if not isinstance(payload, dict) or payload.get("advice") or payload.get("review_turn") or payload.get("wake"):
                continue
            words = payload.get("shown", "" if payload.get("relay") else payload.get("text", ""))
            if not isinstance(words, str):
                continue
            if payload.get("mid") and "shown" not in payload:
                # A steered event can have an agent reply attached to the owner's words.
                words = "" if words.startswith("[Reply from ") else words.partition("\n\n[Reply from ")[0]
            words = textsafe.clean(words)
            if is_chat_filler(words):
                continue
            if first is None or (stamp, turn_id, seq) < first[:3]:
                first = (stamp, turn_id, seq, words)
            break
    return first[3] if first is not None else None


UNKNOWN_CONTEXT_WINDOW = 2_000_000


def observe_context_window(db, agent, model, size):
    if not model or not 0 < size < 2**63:
        return
    try:
        with db:
            db.execute(
                """INSERT INTO settings(key, value) VALUES (?, ?)
                   ON CONFLICT(key) DO UPDATE SET value=excluded.value
                   WHERE CAST(excluded.value AS INTEGER) > CAST(settings.value AS INTEGER)""",
                (f"context-window:{agent}:{model}", str(size)))
    except sqlite3.Error:
        pass


def reported_context_window(db, agent, model):
    try:
        row = db.execute("SELECT value FROM settings WHERE key=?",
                         (f"context-window:{agent}:{model}",)).fetchone()
        if row:
            return int(row[0])
    except (sqlite3.Error, ValueError):
        pass
    return None


def compaction_window(db, agent, model):
    return reported_context_window(db, agent, model) or UNKNOWN_CONTEXT_WINDOW


COMPACTION_DROP_FROM = 60_000


def last_context_used(db, native_id):
    """The newest context reading saved for this agent session, or None."""
    try:
        row = db.execute(
            """SELECT json_extract(e.payload, '$.used') FROM turns t JOIN turn_events e ON e.turn_id=t.id
               WHERE t.native_id=? AND e.kind='context' AND json_valid(e.payload)
               ORDER BY e.id DESC LIMIT 1""", (native_id,)).fetchone()
    except sqlite3.Error:
        return None
    return row[0] if row and type(row[0]) is int and row[0] > 0 else None


def compacted_since_reading(db, native_id):
    """True when this session's newest saved compaction is newer than its newest saved context reading."""
    try:
        row = db.execute(
            """SELECT e.kind FROM turns t JOIN turn_events e ON e.turn_id=t.id
               WHERE t.native_id=? AND json_valid(e.payload) AND
                 (e.kind='context' OR
                  (e.kind='notice' AND json_type(e.payload, '$.compaction.boundary_id')='text'))
               ORDER BY e.id DESC LIMIT 1""", (native_id,)).fetchone()
    except sqlite3.Error:
        return False
    return bool(row) and row[0] == "notice"


def compaction_drop(before, after):
    """A large context that lost 40% or more between two readings was compacted, reported or not.
    (Real Claude Code compactions have gone unreported: 25 in one long chat, none saved.)"""
    return (type(before) is int and type(after) is int
            and before >= COMPACTION_DROP_FROM and 0 < after * 10 <= before * 6)


def compaction_point(db, agent, model):
    """The last automatic compaction with a reported count for this exact agent and model."""
    if not model:
        return None
    try:
        row = db.execute(
            """SELECT json_extract(e.payload, '$.compaction.pre_tokens')
               FROM turns t CROSS JOIN turn_events e ON t.id=e.turn_id
               WHERE t.agent=? AND e.kind='notice'
                 AND json_extract(e.payload, '$.compaction.model')=?
                 AND json_extract(e.payload, '$.compaction.learn')=1
                 AND json_extract(e.payload, '$.compaction.pre_tokens')<=?
               ORDER BY e.id DESC LIMIT 1""", (agent, model, compaction_window(db, agent, model))).fetchone()
    except sqlite3.Error:
        return None
    return row[0] if row else None


def compaction_warning_due(db, native_id, used, point):
    if point is None or used * 100 < point * 85:
        return False
    reset = point * 80 // 100
    try:
        warning = db.execute(
            """SELECT e.id
               FROM turns t JOIN turn_events e ON e.turn_id=t.id
               WHERE t.native_id=? AND e.kind='notice'
                 AND json_extract(e.payload, '$.compaction.warning')=1
               ORDER BY e.id DESC LIMIT 1""", (native_id,)).fetchone()
        if warning is None:
            return True
        return db.execute(
            """SELECT 1 FROM turns t JOIN turn_events e ON e.turn_id=t.id
               WHERE t.native_id=? AND e.id>? AND
                 ((e.kind='context' AND json_extract(e.payload, '$.used') <= ?) OR
                  (e.kind='notice' AND json_type(e.payload, '$.compaction.boundary_id')='text'
                   AND json_extract(e.payload, '$.compaction.post_tokens') <= ?))
               LIMIT 1""", (native_id, warning[0], reset, reset)).fetchone() is not None
    except sqlite3.Error:
        return False


def context_model(db, native_id):
    """Model for the session's last full reading, if the reading still follows its last boundary."""
    try:
        row = db.execute(
            """SELECT t.model, e.kind FROM turns t JOIN turn_events e ON e.turn_id=t.id
               WHERE t.native_id=? AND
                 ((e.kind='context' AND json_type(e.payload, '$.size')='integer') OR
                  (e.kind='notice' AND
                   (json_type(e.payload, '$.compaction.boundary_id')='text' OR
                    json_type(e.payload, '$.compaction.pre_tokens')='integer')))
               ORDER BY e.id DESC LIMIT 1""", (native_id,)).fetchone()
    except sqlite3.Error:
        return None
    return row[0] if row and row[1] == "context" else None


def conversation_turns(db, conversation, max_turns=None):
    """Turn headers in the order replies finished, including older session-linked rows."""
    where = ("(conversation=? OR (conversation IS NULL AND native_id IN "
             "(SELECT native_id FROM agent_sessions WHERE conversation=?)))")
    query = f"SELECT * FROM turns WHERE {where}"
    if max_turns is None:
        return db.execute(query + " ORDER BY COALESCE(finished, started), id",
                          (conversation, conversation)).fetchall()
    return db.execute(query + " ORDER BY COALESCE(finished, started) DESC, id DESC LIMIT ?",
                      (conversation, conversation, max_turns)).fetchall()[::-1]


def catchup_headers(db, conversation, native_ids):
    """Read turn headers newest first without loading the saved prompts or evidence."""
    return db.execute(f"""
        WITH focus AS (SELECT value FROM json_each(?))
        SELECT t.*,
               (json_extract(e.payload, '$.plan') OR json_extract(e.payload, '$.advice')) AS job_prompt,
               CASE WHEN t.native_id IN focus AND t.outcome = 'completed' THEN
                   COALESCE(json_extract(e.payload, '$.fresh_turns'),
                            json_extract(e.payload, '$.catchup_turns')) END AS carried_turns,
               CASE WHEN t.native_id IN focus AND t.outcome = 'completed' THEN
                   COALESCE(json_extract(e.payload, '$.fresh_left_out'),
                            json_extract(e.payload, '$.catchup_left_out')) END AS omitted_turns,
               CASE WHEN t.native_id IN focus AND t.outcome = 'completed' THEN (
                   SELECT json_group_array(value)
                   FROM turn_events u, json_each(u.payload, '$.aware_turns')
                   WHERE u.turn_id=t.id AND u.kind='user'
               ) END AS aware_turns
        FROM turns t LEFT JOIN turn_events e ON e.id = (
            SELECT id FROM turn_events WHERE turn_id = t.id AND kind = 'user' ORDER BY seq LIMIT 1)
        WHERE t.task_id IS NULL AND (t.conversation = ? OR (t.conversation IS NULL AND t.native_id IN
            (SELECT native_id FROM agent_sessions WHERE conversation = ?)))
          AND {present_turn_sql('t.id')}
        ORDER BY COALESCE(t.finished, t.started) DESC, t.id DESC
        """, (json.dumps(native_ids), conversation, conversation))


def load_conversation(db, conversation, max_turns=40):
    """As load, for every session of a conversation, merged in time order."""
    rows = conversation_turns(db, conversation, max_turns)
    total = len(conversation_turns(db, conversation)) if len(rows) == max_turns else len(rows)
    return [(row, turn_events(db, row["id"])) for row in rows], total - len(rows)


def received(db, native_id, item):
    """A reply is delivered only when the receiving turn completes."""
    return relay_delivery(db, native_id, item) == "completed"


def relay_delivery(db, native_id, item):
    """A completed delivery wins over retries. Otherwise return the latest attempt's outcome."""
    for payload, outcome in db.execute(
            "SELECT e.payload, t.outcome FROM turn_events e JOIN turns t ON t.id = e.turn_id "
            "WHERE t.native_id=? AND e.kind='user' ORDER BY (t.outcome='completed') DESC, t.id DESC",
            (native_id,)):
        try:
            asked = json.loads(payload)
        except ValueError:
            continue
        if not asked.get("relay"):
            continue
        if asked.get("relay_turn") == item["id"] or ("relay_turn" not in asked and item["text"]
                                                      and item["text"] in textsafe.stored(asked.get("text", ""))):
            return outcome
    return None


def last_owner_recipient(db, session_ids):
    """The last owner message to these sessions, including a message read mid-reply."""
    if not session_ids:
        return None
    placeholders = ",".join("?" for _ in session_ids)
    for native_id, raw in db.execute(
            f"SELECT t.native_id, e.payload FROM turns t JOIN turn_events e ON e.turn_id=t.id "
            f"WHERE t.native_id IN ({placeholders}) AND e.kind='user' ORDER BY e.id DESC", session_ids):
        try:
            asked = json.loads(raw)
        except ValueError:
            continue
        if not isinstance(asked, dict) or asked.get("plan") or asked.get("advice") or asked.get("review_turn"):
            continue
        if asked.get("relay") and not asked.get("shown") and "\n\n(xframe auto:" in asked.get("text", ""):
            continue
        return native_id
    return None


def finished_replies(db, conversation, limit=20, chat_only=False):
    """The last `limit` finished (completed) replies of a conversation, newest first:
    [{"id", "agent", "model", "text", "finished"}], the text being only the agent's words (no
    tools, no meta line). chat_only: never a turn xframe asked for itself (a plan, the
    supervisor's advice, a job's task try): only replies to the owner's messages and relays."""
    return list(_finished_replies(db, conversation, limit, chat_only))


def has_chat_reply(db, conversation, session):
    return next(_finished_replies(db, conversation, -1, True, session), None) is not None


def _finished_replies(db, conversation, limit, chat_only, session=None):
    where = ("(conversation=? OR (conversation IS NULL AND native_id IN "
             "(SELECT native_id FROM agent_sessions WHERE conversation=?)))")
    params = (conversation, conversation)
    if session is not None:
        where += " AND native_id=?"
        params += (session,)
    try:
        rows = db.execute(f"SELECT * FROM turns WHERE {where} AND outcome='completed' "
                          f"AND {present_turn_sql('turns.id')} "
                          "ORDER BY COALESCE(finished, started) DESC, id DESC LIMIT ?",
                          (*params, limit))
    except sqlite3.Error:
        return
    asked_by_xframe = set()
    if chat_only:
        try:
            asked_by_xframe = {turn for (turn,) in db.execute("SELECT turn_id FROM attempts WHERE turn_id IS NOT NULL")}
        except sqlite3.Error:
            pass                                       # no jobs yet
    for row in rows:
        if chat_only:
            if row["id"] in asked_by_xframe:
                continue
            first = db.execute("SELECT payload FROM turn_events WHERE turn_id=? AND kind='user' ORDER BY seq LIMIT 1",
                               (row["id"],)).fetchone()
            try:
                asked = json.loads(first[0]) if first else {}
            except ValueError:
                asked = {}
            if asked.get("plan") or asked.get("advice"):
                continue
        said = [textsafe.stored(json.loads(payload)) for (payload,) in db.execute(
            "SELECT payload FROM turn_events WHERE turn_id=? AND kind='text' ORDER BY seq", (row["id"],))]
        whole = [s.get("text", "") for s in said if not s.get("partial")] or [s.get("text", "") for s in said]
        text = "\n\n".join(t for t in whole if t.strip()).strip()
        if text:
            yield {"id": row["id"], "agent": row["agent"], "finished": row["finished"],
                   "session": row["native_id"],
                   "model": (row["model"] or "").partition(" · ")[0], "text": text}


def last_model(db, native_id=None, agent=None, since=0.0):
    """The model the stream last reported on a turn that completed: for this session, or
    for this agent (any session) since a moment. None when there is none. A model named
    by a turn that failed (e.g. one that does not exist) is never reported as seen."""
    where, values = ("native_id=?", [native_id]) if native_id else ("agent=?", [agent])
    try:
        row = db.execute(f"SELECT model FROM turns WHERE {where} AND model IS NOT NULL AND outcome='completed' "
                         "AND started>=? ORDER BY id DESC LIMIT 1", (*values, since)).fetchone()
    except sqlite3.Error:
        return None
    return row[0] if row else None


def has_turns(db, native_id):
    """Whether any interactive turn was ever logged for this session."""
    try:
        return db.execute("SELECT 1 FROM turns WHERE native_id=? AND outcome!='native' LIMIT 1",
                          (native_id,)).fetchone() is not None
    except sqlite3.Error:
        return True
