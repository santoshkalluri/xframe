"""One saved wake request per chat entry, with delivery through an ordinary chat turn."""
from contextlib import closing
import json
import os
from pathlib import Path
import re
import sqlite3
import time
import uuid

import redact
import review
import sessions
from textsafe import one_line, path_key
import waiting
import worker_book
import worker_note

TURN_ENV = "XFRAME_WAKE_TURN"
SECONDS = 10
FLOOR = 60
OUTSIDE = "xframe wake must be run inside a chat turn."
INTRO = "xframe: you asked to be woken. "
AFTER = ("The owner did not type this. Carry on with what you were waiting for. "
         "If you need to wait again, run xframe wake again and end your turn.")


class Skipped(sessions.ProtocolError):
    """A request changed or could no longer be sent before the turn started."""


def database_path(db):
    return db.execute("PRAGMA database_list").fetchone()[2]


def connect(path, *, timeout):
    db = sqlite3.connect(Path(path).resolve().as_uri() + "?mode=rw", uri=True, timeout=timeout)
    db.row_factory = sqlite3.Row
    return db


def safe_name(value):
    return one_line(redact.terminal(value), 120)


def clock(stamp):
    return time.strftime("%H:%M", time.localtime(stamp))


def duration(seconds, short=False):
    for size, unit, mark in ((3600, "hour", "h"), (60, "minute", "min"), (1, "second", "s")):
        if seconds % size == 0:
            amount = seconds // size
            return f"{amount} {mark if short else unit + ('s' if amount != 1 else '')}"


def reason(run, stamp):
    return f"{safe_name(run['name'])} {run['state']} {clock(stamp)}"


def trigger(names):
    if not names:
        return "a running worker ends"
    return " or ".join(names) + " ends"


def _condition(names, deadline, limit=None):
    if deadline is None:
        return "when " + trigger(names)
    when = duration(limit, short=True) if limit else clock(deadline)
    if limit:
        when = "in " + when
    return f"when {trigger(names)} (or {when})" if names else (when if limit else "at " + when)


def _running_turn(db, selected):
    if selected is not None and not re.fullmatch(r"[0-9]{1,18}", selected):
        return None
    match = "t.id=?" if selected is not None else "s.workspace=?"
    rows = db.execute(f"""SELECT t.id, t.native_id, t.conversation FROM turns t
        JOIN agent_sessions s ON s.native_id=t.native_id
        WHERE {match} AND t.outcome='running' AND t.task_id IS NULL AND t.conversation NOT LIKE 'job:%'
        AND EXISTS (SELECT 1 FROM turn_events e WHERE e.turn_id=t.id AND e.kind='wake_context')""",
                      (selected if selected is not None else path_key(Path.cwd().resolve()),)).fetchall()
    active = [row for row in rows if sessions.database_lock_held(db, row["native_id"])]
    return active[0] if len(active) == 1 else None


def register(path, names, limit):
    """Called by the agent's CLI. A failed replacement leaves its previous request intact."""
    delay = None
    if limit is not None:
        match = re.fullmatch(r"([0-9]{1,9})([smh])", limit)
        if not match or not int(match[1]):
            return 1, "Give a positive wake time like 45s, 30m or 2h."
        delay = int(match[1]) * {"s": 1, "m": 60, "h": 3600}[match[2]]
    if not path:
        return 1, OUTSIDE
    try:
        with closing(connect(path, timeout=.2)) as db:
            turn = _running_turn(db, os.environ.get(TURN_ENV))
            if turn is None or review.job_active(db, turn["conversation"]):
                return 1, OUTSIDE
            return _register(db, path, turn, names, delay)
    except (OSError, sqlite3.Error, TimeoutError):
        if not Path(path).is_file():
            return 1, OUTSIDE
        return 1, "xframe could not save the wake. Try again."


def _register(db, path, turn, names, delay):
    now = time.time()
    targets, ready = [], []
    if names or delay is None:
        now, runs = worker_book.prompt_snapshot(path, None, time.monotonic() + 2)
        live = [run for run in runs if run["state"] == "running"]
        if names:
            matched = []
            for name in names:
                run = worker_book.find({"runs": runs}, name)
                if run is None:
                    known = ", ".join(sorted({safe_name(run["name"]) for run in live})) or "none"
                    return 1, f"Unknown worker {safe_name(name)}. Running workers: {known}."
                if run not in matched:
                    matched.append(run)
        else:
            matched, _ = worker_book.newest_per_worker(live)
            if not matched:
                return 1, "No workers are running. Use xframe wake --in 30m for a timer."

        cutoff, told = worker_note.previous_note(db, turn["native_id"])
        cutoff = cutoff if cutoff is not None else now - 86400
        before = {run_id for run_id, _, state in told if state == "running"}
        for run in matched:
            name = safe_name(run["name"])
            if run["state"] == "running":
                targets.append((run["record"], run["key"], name))
                continue
            stamp = run["ended"] or run["started"] or 0
            if run["state"] == "paused" or (
                    run["id"] in before and (run["state"] == "cut off" or stamp <= cutoff)):
                stamp = now
            if stamp > cutoff:
                ready.append(reason(run, stamp))
            # An old ending was already known. Watch this worker's next run.
            targets.append((None, run["key"], name))

    deadline = now + delay if delay is not None else None
    due = ready[0] if ready else None
    with db:
        saved = db.execute("""INSERT INTO chat_wakes(native_id,conversation,turn_id,token,requested,deadline,delay,targets,due,reason)
            SELECT ?,?,?,?,?,?,?,?,?,? WHERE EXISTS(SELECT 1 FROM turns WHERE id=? AND outcome='running')
            ON CONFLICT(native_id) DO UPDATE SET
            conversation=excluded.conversation, turn_id=excluded.turn_id, token=excluded.token,
            requested=excluded.requested, deadline=excluded.deadline, delay=excluded.delay,
            targets=excluded.targets, due=excluded.due, reason=excluded.reason""",
                   (turn["native_id"], turn["conversation"], turn["id"], uuid.uuid4().hex, now, deadline,
                    delay, json.dumps(targets), now if due else None, due, turn["id"])).rowcount
    if not saved:
        return 1, OUTSIDE
    condition = _condition([name for _, _, name in targets], deadline, delay)
    when = f"after this turn ({due})" if due else condition
    return 0, f"xframe will send this chat a message {when}. End your turn now: do not wait or poll."


def pending(db, conversation):
    if not conversation:
        return []
    return db.execute("""SELECT w.*, s.agent FROM chat_wakes w JOIN agent_sessions s USING(native_id)
                         WHERE w.conversation=? AND w.token IS NOT NULL ORDER BY w.requested""",
                      (conversation,)).fetchall()


def pending_line(row, name):
    if row["due"] is not None:
        when = "after the entry is free · " + row["reason"]
    else:
        when = _condition([name for _, _, name in json.loads(row["targets"])], row["deadline"])
    return f"will wake {name} {when} · /wake off cancels"


def cancel(db, conversation, *, token=None):
    with db:
        return db.execute("""UPDATE chat_wakes SET token=NULL, targets='[]', reason=NULL, deadline=NULL, due=NULL, delay=NULL
                             WHERE conversation=? AND token IS NOT NULL
                             AND (? IS NULL OR token=?)""", (conversation, token, token)).rowcount


def command(db, conversation, argument, name):
    if argument == "off":
        return ["Wakes canceled." if cancel(db, conversation) else "No wakes are pending for this chat."]
    if argument:
        return ["Use /wake to list pending wakes or /wake off to cancel them."]
    return [pending_line(row, name(row)) for row in pending(db, conversation)] or ["No wakes are pending for this chat."]


class Message(str):
    automatic = True

    def __new__(cls, text, row, details, note, since):
        made = super().__new__(cls, text)
        made.native_id, made.token = row["native_id"], row["token"]
        made.reason, made.note, made.since = details, note, since
        return made


def quiet(name, details):
    return f"woke {name} · {details}"


def claim(db, conversation, entry, prompt):
    """The session lock is held here. A second window or a replaced request cannot send."""
    if prompt.native_id != entry or review.job_active(db, conversation):
        return False
    if worker_note.previous(db, entry)[0] != prompt.since:
        return False                    # a newer message went out while this note was being prepared
    now = time.time()
    with db:
        return db.execute("""UPDATE chat_wakes SET token=NULL,last_sent=?,targets='[]',reason=NULL,deadline=NULL,due=NULL,delay=NULL
            WHERE native_id=? AND conversation=?
            AND token=? AND due<=? AND (last_sent IS NULL OR last_sent<=?)""",
                          (now, entry, conversation, prompt.token, now, now - FLOOR)).rowcount == 1


def move(db, old, new):
    if old != new:
        with db:
            db.execute("UPDATE chat_wakes SET native_id=? WHERE native_id=?", (new, old))


def cancel_due(db, conversation):
    for request in reversed(pending(db, conversation)):
        if request["due"] is not None and cancel(db, conversation, token=request["token"]):
            return request
    return None


def _due(row, runs, now, opened, first):
    deadline = row["deadline"]
    ready = [(deadline, f"{duration(row['delay'])} passed, nothing ended")] if deadline and deadline <= now else []
    by_record = {run["record"]: run for run in runs}
    for record, key, name in json.loads(row["targets"]):
        matches = ([by_record[record]] if record in by_record else []) if record else [
            run for run in runs if run["key"] == key and (run["started"] or 0) > row["requested"]]
        for run in matches:
            if run["state"] == "running":
                continue
            stamp = run["ended"] if run["state"] == "ended" else None
            # A freeze or a disappearance can lack a recorded time. The first look
            # after a reopen can discover one that took place while nobody was watching.
            observed = opened - .001 if first and row["requested"] < opened else now
            ready.append((max(row["requested"], stamp or observed), reason({**run, "name": name}, stamp or now)))
    return min(ready, default=(None, None))


def scan(path, conversation, opened, *, first=False):
    """Refresh only the worker state. Called off the screen thread while a chat is open."""
    if not path or not conversation:
        return []
    try:
        with closing(connect(path, timeout=.08)) as db:
            rows = pending(db, conversation)
            if not rows:
                return []
            job = review.job_active(db, conversation)
            opened = waiting.oldest_chat_view(db, conversation, opened)
            now = time.time()
            runs = []
            if any(row["targets"] != "[]" or (row["deadline"] or now + 1) <= now for row in rows):
                try:
                    now, runs = worker_book.prompt_snapshot(path, min(row["requested"] for row in rows),
                                                           time.monotonic() + worker_note.TIME_LIMIT)
                except (sqlite3.Error, OSError, TimeoutError):
                    pass     # a timer can still fire when the book is unavailable
            messages = []
            for row in rows:
                due, details = row["due"], row["reason"]
                if due is None:
                    due, details = _due(row, runs, now, opened, first)
                    if due is None:
                        continue
                    with db:
                        if not db.execute("UPDATE chat_wakes SET due=?, reason=? WHERE token=? AND due IS NULL",
                                          (due, details, row["token"])).rowcount:
                            continue
                if job or (row["last_sent"] is not None and now < row["last_sent"] + FLOOR):
                    continue
                if sessions.database_lock_held(db, row["native_id"]) or sessions.setting(db, f"closed:{row['native_id']}"):
                    continue
                if due < opened:
                    details += " (late: the window was closed)"
                since, told = worker_note.previous(db, row["native_id"])
                note = worker_note.make_note(now, runs, since, told, force=True)
                text = f"{INTRO}{details}\n{note.text}\n{AFTER}"
                messages.append(Message(text, row, details, note, since))
            return messages
    except (sqlite3.Error, OSError):
        return []
