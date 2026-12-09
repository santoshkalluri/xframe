"""The worker book: agents that run outside the chats (plain `codex exec` jobs, often systemd units).

For each worker run it keeps what the chat book keeps for a reply: what it ran (every command with its
folder, exit code and time), what changed (the files it patched, and the files in its folder that
changed while it ran), what it said at the end, and who looked at whose work.

Nothing changes in how workers are started. The agent itself writes a record of every session
(Codex: CODEX_HOME/sessions/YYYY/MM/DD/rollout-*.jsonl) and keeps that file open while it runs, so
xframe finds a running worker by its process (and takes its name from the systemd unit it runs in)
and a finished one by its record. Sessions that are xframe chats are already in the chat book and
are left out here.

The book is its own small database next to the main one (workers.db): reading hundreds of megabytes
of worker records never holds a lock a chat needs, and older xframe builds do not see it.

Limits, said where they show: "who checked whom" is what the commands show (a worker ran commands in
or on another worker's folder) plus the verdict line of its last message; a look without a command
is not seen. Files changed by shell commands are found by their change time, so two workers in one
folder share them. Only Codex exec workers are read for now.
"""

import datetime
import json
import os
import re
import shlex
import sqlite3
import time
from pathlib import Path

import private_files
import redact
from textsafe import one_line

SCHEMA = """
CREATE TABLE IF NOT EXISTS runs(
    id INTEGER PRIMARY KEY, agent TEXT NOT NULL, session TEXT, record TEXT NOT NULL UNIQUE, kind TEXT,
    parent TEXT, role TEXT, unit TEXT, folder TEXT, model TEXT, asked TEXT, started REAL, ended REAL,
    complete INTEGER NOT NULL DEFAULT 0, last_message TEXT, tokens INTEGER, position INTEGER NOT NULL DEFAULT 0,
    commands INTEGER NOT NULL DEFAULT 0, failed INTEGER NOT NULL DEFAULT 0, files TEXT, seen REAL);
CREATE TABLE IF NOT EXISTS events(
    run INTEGER NOT NULL, seq INTEGER NOT NULL, stamp REAL, kind TEXT NOT NULL, folder TEXT, text TEXT,
    exit_code INTEGER, seconds REAL, detail TEXT, PRIMARY KEY(run, seq));
CREATE INDEX IF NOT EXISTS runs_started ON runs(started);
"""
COMMAND_LIMIT = 600
OUTPUT_TAIL = 300
MESSAGE_LIMIT = 4000
ASKED_LIMIT = 400
KEEP_DAYS = 14
SKIP_FOLDERS = {"node_modules", "target", "__pycache__", "obj", "build", "dist", "venv"}
FILE_NAMES = 30
WALK_LIMIT = 20000
WALK_SECONDS = 0.4
LIST_ROWS = 40
COLUMNS = (30, 22, 14, 15, 9, 36, 6)     # the list fits a 146-column window
WANTED = (b"session_meta", b"turn_context", b"token_usage_record", b"event_msg")
RELATIVE = re.compile(r"(?<![\w/.-])(?:\.\./)+[\w./-]+")


def book_path(database):
    """workers.db next to the main database; None for a database that is not a file."""
    return Path(database).with_name("workers.db") if database and str(database) not in ("", ":memory:") else None


def open_book(path):
    book = private_files.connect(path, timeout=2.0, isolation_level=None)
    book.row_factory = sqlite3.Row
    try:
        book.execute("PRAGMA journal_mode=WAL")
        book.executescript(SCHEMA)
    except sqlite3.OperationalError:
        pass                             # another window is writing; the tables are there or come next time
    return book


def sessions_root():
    return Path(os.environ.get("CODEX_HOME") or Path.home() / ".codex") / "sessions"


def record_files(days, now):
    """The session records of the last days, oldest first."""
    found = []
    for back in range(days, -1, -1):
        day = datetime.date.fromtimestamp(now) - datetime.timedelta(days=back)
        folder = sessions_root() / f"{day.year:04d}" / f"{day.month:02d}" / f"{day.day:02d}"
        try:
            found += sorted(str(path) for path in folder.glob("rollout-*.jsonl"))
        except OSError:
            pass
    return found


def holders():
    """{record path: {"pid", "unit", "folder"}} for every running Codex of this user: the record a
    process holds open is the session it is writing."""
    import machine_watch
    found = {}
    # Only records in the agent home xframe itself uses (CODEX_HOME, else ~/.codex): a Codex that runs
    # with another home keeps its records to itself.
    home = os.path.realpath(sessions_root()) + os.sep
    try:
        entries = [entry for entry in os.listdir("/proc") if entry.isdigit()]
    except OSError:
        return found
    for entry in entries:
        try:
            with open(f"/proc/{entry}/comm", encoding="utf-8", errors="replace") as handle:
                if handle.read().strip() != "codex":
                    continue
            links = os.listdir(f"/proc/{entry}/fd")
        except OSError:
            continue
        for link in links:
            try:
                target = os.readlink(f"/proc/{entry}/fd/{link}")
            except OSError:
                continue
            if target.endswith(".jsonl") and "/rollout-" in target and os.path.realpath(target).startswith(home):
                try:
                    folder = os.readlink(f"/proc/{entry}/cwd")
                except OSError:
                    folder = ""
                found[target] = {"pid": int(entry), "unit": machine_watch.unit_of(entry), "folder": folder}
    return found


# -- reading one record ------------------------------------------------------------------------

def stamp_of(row):
    try:
        return datetime.datetime.fromisoformat(str(row.get("timestamp")).replace("Z", "+00:00")).timestamp()
    except (TypeError, ValueError):
        return None


def command_text(command):
    if isinstance(command, list):
        parts = [str(part) for part in command]
        if len(parts) == 3 and parts[1] in ("-lc", "-c"):
            return parts[2]                    # the script, without the shell that ran it
        return shlex.join(parts)
    return str(command or "")


def safe(text, limit):
    return one_line(redact.text(str(text or "")), limit)


def spoken(content):
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        return "\n".join(str(part.get("text", "")) if isinstance(part, dict) else str(part) for part in content)
    return ""


def changed_paths(changes):
    """[(path, kind)] from a file-change item, whatever container the agent used."""
    out = []
    if isinstance(changes, dict):
        for path, how in changes.items():
            kind = how.get("type") if isinstance(how, dict) else next(iter(how), "") if isinstance(how, (list, tuple)) else how
            out.append((str(path), str(kind or "changed")))
    elif isinstance(changes, list):
        for change in changes:
            if isinstance(change, dict):
                kind = change.get("kind") or change.get("type") or "changed"
                kind = kind.get("type") if isinstance(kind, dict) else kind
                out.append((str(change.get("path", "")), str(kind)))
    return [(path, kind) for path, kind in out if path]


def read_record(book, path, held=None, now=None):
    """Add what the record gained since the last look. One transaction: two windows never add a line twice."""
    now = now or time.time()
    try:
        size = os.path.getsize(path)
    except OSError:
        return False
    known = book.execute("SELECT position, unit FROM runs WHERE record=?", (path,)).fetchone()
    if known and known["position"] >= size and (not held or known["unit"] or not held.get("unit")):
        return False
    book.execute("BEGIN IMMEDIATE")
    try:
        run = book.execute("SELECT * FROM runs WHERE record=?", (path,)).fetchone()
        if run is None:
            book.execute("INSERT INTO runs(agent, record, seen) VALUES('codex', ?, ?)", (path, now))
            run = book.execute("SELECT * FROM runs WHERE record=?", (path,)).fetchone()
        fields = dict(run)
        seq = book.execute("SELECT coalesce(max(seq), 0) FROM events WHERE run=?", (run["id"],)).fetchone()[0]
        with open(path, "rb") as handle:
            handle.seek(fields["position"])
            while True:
                line = handle.readline()
                if not line.endswith(b"\n"):
                    break                      # the agent is in the middle of this line: next time
                fields["position"] += len(line)
                head = line[:300]
                if not any(mark in head for mark in WANTED) or b'"Reasoning"' in head or b'"token_count"' in head:
                    continue                   # model traffic (most of the bytes): not parsed
                try:
                    row = json.loads(line)
                    payload = row.get("payload")
                except (ValueError, AttributeError):
                    continue
                if not isinstance(payload, dict):
                    continue
                seq = take(book, fields, row, payload, seq)
        if held:
            fields["unit"] = fields["unit"] or held.get("unit") or None
            fields["folder"] = fields["folder"] or held.get("folder") or None
        fields["seen"] = now
        names = [name for name in fields if name not in ("id", "record", "agent")]
        book.execute(f"UPDATE runs SET {', '.join(name + '=?' for name in names)} WHERE id=?",
                     [fields[name] for name in names] + [run["id"]])
        book.execute("COMMIT")
    except BaseException:
        book.execute("ROLLBACK")
        raise
    return True


def take(book, run, row, payload, seq):
    kind, inner, at = row.get("type"), payload.get("type"), stamp_of(row)
    if kind == "session_meta":
        source = payload.get("source")
        run["session"] = payload.get("id") or payload.get("session_id")
        run["folder"] = run["folder"] or payload.get("cwd")
        if isinstance(source, dict):
            spawn = (source.get("subagent") or {}).get("thread_spawn") or {}
            run["kind"], run["parent"] = "subagent", spawn.get("parent_thread_id")
            run["role"] = safe(spawn.get("agent_role") or spawn.get("agent_nickname") or "", 60) or None
        else:
            run["kind"] = "worker" if source == "exec" else "chat"
        run["started"] = run["started"] or at
    elif kind == "turn_context":
        run["model"] = payload.get("model") or run["model"]
    elif kind == "token_usage_record":
        total = (payload.get("thread_token_usage") or {}).get("total_tokens")
        if isinstance(total, int):
            run["tokens"] = total
    elif kind == "event_msg" and inner == "task_started":
        run["complete"], run["started"] = 0, run["started"] or at
    elif kind == "event_msg" and inner == "task_complete":
        run["complete"], run["ended"] = 1, at
        if payload.get("last_agent_message"):
            run["last_message"] = redact.text(str(payload["last_agent_message"]))[-MESSAGE_LIMIT:]
    elif kind == "event_msg" and inner == "item_completed" and isinstance(payload.get("item"), dict):
        item = payload["item"]
        what = str(item.get("type", "")).replace("_", "").lower()
        if what == "commandexecution":
            code = item.get("exit_code") if isinstance(item.get("exit_code"), int) else None
            failed = item.get("status") == "failed" or bool(code)
            length = item.get("duration") or {}
            seconds = length.get("secs", 0) + length.get("nanos", 0) / 1e9 if isinstance(length, dict) else None
            tail = safe(str(item.get("aggregated_output") or "")[-4 * OUTPUT_TAIL:], 4 * OUTPUT_TAIL)[-OUTPUT_TAIL:] if failed else None
            seq += 1
            book.execute("INSERT INTO events VALUES(?,?,?,?,?,?,?,?,?)",
                         (run["id"], seq, at, "command", item.get("cwd"), safe(command_text(item.get("command")), COMMAND_LIMIT),
                          code, seconds, tail))
            run["commands"] += 1
            run["failed"] += 1 if failed else 0
        elif what == "filechange":
            for path, how in changed_paths(item.get("changes")):
                seq += 1
                book.execute("INSERT INTO events VALUES(?,?,?,?,?,?,?,?,?)",
                             (run["id"], seq, at, "file", None, safe(path, COMMAND_LIMIT), None, None, safe(how, 40)))
        elif what == "usermessage" and not run["asked"]:
            run["asked"] = safe(spoken(item.get("content")), ASKED_LIMIT) or None
        elif what == "agentmessage" and spoken(item.get("content")).strip():
            run["last_message"] = redact.text(spoken(item.get("content")))[-MESSAGE_LIMIT:]
    if at and not run["complete"]:
        run["ended"] = at                      # the last sign of life, until the task says it is done
    return seq


# -- what changed --------------------------------------------------------------------------------

def changed_files(folder, started, ended):
    """Files under the worker's folder whose change time lies in its run: {"count", "names", "partial"}.
    Bounded: big build folders are skipped and the walk stops after a short time (then "partial")."""
    if not folder or not started or not os.path.isdir(folder):
        return None
    deadline, visited, found, partial = time.monotonic() + WALK_SECONDS, 0, [], False
    low, high = started - 2, (ended or time.time()) + 2
    for root, folders, files in os.walk(folder):
        skipped = [name for name in folders if name.startswith(".") or name in SKIP_FOLDERS]
        partial = partial or any(name in SKIP_FOLDERS for name in skipped)
        folders[:] = [name for name in folders if name not in skipped]
        for name in files:
            visited += 1
            try:
                changed = os.lstat(os.path.join(root, name)).st_mtime
            except OSError:
                continue
            if low <= changed <= high:
                found.append((changed, os.path.relpath(os.path.join(root, name), folder)))
        if visited > WALK_LIMIT or time.monotonic() > deadline:
            partial = True
            break
    found.sort(reverse=True)
    return {"count": len(found), "names": [name for _, name in found[:FILE_NAMES]], "partial": partial}


# -- keeping the book ------------------------------------------------------------------------------

def refresh(book, *, days=1, seconds=20.0, now=None, running=None):
    """Read what the records gained. Returns how many records are still unread when the time ran out."""
    now = now or time.time()
    running = holders() if running is None else running
    deadline = time.monotonic() + seconds
    paths = list(dict.fromkeys(list(running) + record_files(days, now)[::-1]))    # running first, then the newest
    left = 0
    for index, path in enumerate(paths):
        if time.monotonic() > deadline:
            left = len(paths) - index
            break
        try:
            read_record(book, path, running.get(path), now)
        except (sqlite3.Error, OSError):
            left += 1                          # locked by another window, or the file went away: next time
    try:
        for run in book.execute("SELECT id, record, folder, started, ended FROM runs WHERE files IS NULL AND kind!='chat'").fetchall():
            if run["record"] in running or not run["started"]:
                continue
            if time.monotonic() > deadline + 1:
                break                          # the rest at the next look
            files = changed_files(run["folder"], run["started"], run["ended"])
            patched = [row[0] for row in book.execute("SELECT DISTINCT text FROM events WHERE run=? AND kind='file'", (run["id"],))]
            book.execute("UPDATE runs SET files=? WHERE id=?", (json.dumps({"seen": files, "patched": patched}), run["id"]))
        old = now - KEEP_DAYS * 86400
        book.execute("DELETE FROM events WHERE run IN (SELECT id FROM runs WHERE coalesce(ended, started, seen) < ?)", (old,))
        book.execute("DELETE FROM runs WHERE coalesce(ended, started, seen) < ?", (old,))
    except sqlite3.Error:
        pass
    return left


def chat_sessions(database):
    """Codex sessions that are xframe chats (already in the chat book)."""
    if not database:
        return set()
    try:
        main = sqlite3.connect(f"file:{database}?mode=ro", uri=True, timeout=0.2)
        try:
            return {row[0] for row in main.execute("SELECT DISTINCT native_id FROM turns WHERE agent='codex'")}
        finally:
            main.close()
    except sqlite3.Error:
        return set()


def short(folder):
    import machine_watch
    return machine_watch.short_folder(folder or "") or "?"


def looked_at(book, runs):
    """{run id: {other worker's name: commands}}: commands a worker ran inside another worker's folder, or
    that name that folder (also as ../name from its own). A worker's own folder and the folders above
    it do not count. Sub-agents work in their parent's folder and are not counted here."""
    workers = [run for run in runs if run["kind"] == "worker" and run["folder"]]
    folders = {}
    for run in workers:
        folders.setdefault(os.path.normpath(run["folder"]), run["name"])
    if len(folders) < 2:
        return {}
    longest = sorted(folders, key=len, reverse=True)
    pattern = re.compile("(" + "|".join(re.escape(path) for path in longest) + r")(?![\w.-])")

    def home_of(place):
        return next((path for path in longest if place == path or place.startswith(path + "/")), None)

    out = {}
    for run in workers:
        own = os.path.normpath(run["folder"])
        counts = {}
        for row in book.execute("SELECT folder, text FROM events WHERE run=? AND kind='command'", (run["id"],)):
            text = row["text"] or ""
            place = os.path.normpath(row["folder"]) if row["folder"] else ""
            hit = set(pattern.findall(text))
            hit.add(home_of(place))
            for step in RELATIVE.findall(text) if place else ():
                hit.add(home_of(os.path.normpath(os.path.join(place, step))))
            for path in hit:
                if path and path != own and not own.startswith(path + "/"):
                    counts[folders[path]] = counts.get(folders[path], 0) + 1
        if counts:
            out[run["id"]] = counts
    return out


def summary(book, database=None, *, days=1, now=None, running=None):
    """Everything the views show, as plain data (also `xframe workers --json`)."""
    import review
    now = now or time.time()
    running = holders() if running is None else running
    chats = chat_sessions(database)
    rows = book.execute("SELECT * FROM runs WHERE kind IN ('worker', 'subagent') AND coalesce(ended, started, seen) >= ? "
                        "ORDER BY started", (now - (days + 1) * 86400,)).fetchall()
    runs = []
    for row in rows:
        if row["session"] in chats:
            continue
        run = dict(row)
        run["state"] = "running" if row["record"] in running else "ended" if row["complete"] else "cut off"
        run["unit"] = run["unit"] or (running.get(row["record"]) or {}).get("unit") or None
        run["name"] = run["unit"] or short(run["folder"])
        try:
            run["files"] = json.loads(run["files"]) if run["files"] else None
        except ValueError:
            run["files"] = None
        verdict = review.verdict_for(run["last_message"]) if run["last_message"] else "none given"
        run["verdict"] = verdict if verdict in review.VERDICTS else None
        runs.append(run)
    units = {}
    for run in runs:                           # a unit is only known while it runs: its folder keeps the name
        if run["unit"] and run["kind"] == "worker" and run["folder"]:
            units[run["folder"]] = run["unit"]
    for run in runs:
        if run["kind"] == "worker" and not run["unit"] and run["folder"] in units:
            run["name"] = units[run["folder"]]
    by_session = {run["session"]: run for run in runs if run["session"]}
    for run in runs:
        if run["kind"] == "subagent" and run["parent"] in by_session:
            parent = by_session[run["parent"]]
            run["name"] = f"{parent['name']} › {run['role'] or 'sub-agent'}"
            run["under"] = parent["id"]
    looks = looked_at(book, runs)
    checked_by = {}
    for run in runs:
        run["looked_at"] = looks.get(run["id"], {})
        for name, count in run["looked_at"].items():
            checked_by.setdefault(name, {})[run["name"]] = {"commands": count, "verdict": run["verdict"]}
    for run in runs:
        run["checked_by"] = checked_by.get(run["name"], {})
    return {"at": now, "days": days, "runs": runs}


# -- words ---------------------------------------------------------------------------------------------

def span(seconds):
    seconds = max(0, int(seconds))
    if seconds < 90:
        return f"{seconds}s"
    if seconds < 5400:
        return f"{seconds // 60}m"
    return f"{seconds // 3600}h{seconds % 3600 // 60:02d}m"


def count_words(count):
    return f"{count / 1e6:.1f}M" if count >= 1e6 else f"{count / 1e3:.0f}k" if count >= 1000 else str(count)


def state_words(run, now):
    import machine_watch
    if run["state"] == "running":
        return "running " + span(now - (run["started"] or now))
    when = machine_watch.clock(run["ended"] or run["started"] or now, now)
    return ("ended " if run["state"] == "ended" else "cut off ") + when


def files_words(run):
    files = run["files"]
    if files is None:
        return "…" if run["state"] == "running" else "-"
    seen, patched = files.get("seen"), files.get("patched") or []
    if seen is None:
        return f"{len(patched)} patched" if patched else "-"
    return f"{seen['count']}{'+' if seen.get('partial') else ''}"


def look_words(run):
    """'needs revision · p-path-01, p-life-02': the verdict first (it must never be cut), names without their path."""
    if not run["looked_at"]:
        return ""
    top = sorted(run["looked_at"].items(), key=lambda item: -item[1])[:2]
    words = ", ".join(name.rsplit("/", 1)[-1] for name, _ in top) + (" …" if len(run["looked_at"]) > 2 else "")
    return (f"{run['verdict']} · " if run["verdict"] else "") + words


def newest_per_worker(runs):
    """The newest run of each worker, with how many earlier ones it had."""
    latest, earlier = {}, {}
    for run in runs:
        if run["name"] in latest:
            earlier[run["name"]] = earlier.get(run["name"], 0) + 1
        latest[run["name"]] = run
    return list(latest.values()), earlier


def render(data, *, everything=False, left=0):
    now = data["at"]
    helpers = {}
    for run in data["runs"]:
        if run.get("under"):
            helpers[run["under"]] = helpers.get(run["under"], 0) + 1
    runs, earlier = newest_per_worker([run for run in data["runs"] if not run.get("under")])
    if not runs:
        return ("Workers\n  No worker runs in the last days. xframe reads the records of `codex exec` jobs by itself; "
                "nothing has to be set up." + (f"\n  Still reading {left} records." if left else ""))
    runs.sort(key=lambda run: (run["state"] != "running", -(run["ended"] or run["started"] or 0)))
    live = sum(run["state"] == "running" for run in runs)
    cut = sum(run["state"] == "cut off" for run in runs)
    head = f"Workers · last {data['days'] + 1} days · {live} running · {len(runs) - live} ended" + (f" ({cut} cut off)" if cut else "")
    shown = runs if everything else runs[:LIST_ROWS]
    table = [("worker", "model", "state", "commands", "files", "verdict · looked at", "tokens")]
    for run in shown:
        name = run["name"] + (f" (+{earlier[run['name']]})" if run["name"] in earlier else "")
        name += f" · {helpers[run['id']]} sub" if run["id"] in helpers else ""
        commands = str(run["commands"]) + (f" ({run['failed']} failed)" if run["failed"] else "")
        table.append((name, run["model"] or "Codex", state_words(run, now), commands,
                      files_words(run), look_words(run) or "-", count_words(run["tokens"]) if run["tokens"] else "-"))
    widths = [min(limit, max(len(row[column]) for row in table)) for column, limit in enumerate(COLUMNS)]
    lines = [head] + ["  " + "  ".join(one_line(cell, widths[i]).ljust(widths[i]) for i, cell in enumerate(row)).rstrip() for row in table]
    if len(shown) < len(runs):
        lines.append(f"  … {len(runs) - len(shown)} more: /workers all")
    unchecked = [run["name"] for run in runs if run["kind"] == "worker" and not run["checked_by"] and run["state"] != "running"]
    if unchecked and any(run["checked_by"] or run["looked_at"] for run in runs):
        lines.append(f"  ended and looked at by no other worker: {len(unchecked)} · " + ", ".join(unchecked[:6]) + (" …" if len(unchecked) > 6 else ""))
    lines.append("  /workers NAME shows what one worker ran, what changed and who looked at it."
                 + (f" Still reading {left} records." if left else ""))
    return "\n".join(lines)


def find(data, name):
    """The newest run whose name, unit, folder or session matches."""
    wanted = name.strip().casefold()
    exact = [run for run in data["runs"] if wanted in (run["name"].casefold(), (run["unit"] or "").casefold(),
                                                        os.path.basename(run["folder"] or "").casefold())]
    close = exact or [run for run in data["runs"] if wanted in run["name"].casefold()
                      or (run["session"] or "").startswith(wanted)]
    return close[-1] if close else None


def render_one(book, data, name):
    run = find(data, name)
    if run is None:
        return f"No worker named “{one_line(name, 60)}” in the last {data['days'] + 1} days. /workers lists them."
    now = data["at"]
    runs_of = [other for other in data["runs"] if other["name"] == run["name"]]
    lines = [f"Worker {run['name']} · Codex" + (f" · {run['model']}" if run["model"] else "") + f" · {state_words(run, now)}"
             + (f" · run {len(runs_of)} of {len(runs_of)}" if len(runs_of) > 1 else "")]
    if run["folder"]:
        lines.append(f"  folder    {short(run['folder'])}")
    if run["asked"]:
        lines.append(f"  asked     {one_line(run['asked'], 200)}")
    started = run["started"] or now
    lines.append(f"  ran       {run['commands']} commands, {run['failed']} failed, over {span((run['ended'] or now) - started)}"
                 + (f" · {count_words(run['tokens'])} tokens" if run["tokens"] else ""))
    failed = book.execute("SELECT * FROM events WHERE run=? AND kind='command' AND (exit_code IS NOT NULL AND exit_code!=0 "
                          "OR detail IS NOT NULL) ORDER BY seq DESC LIMIT 6", (run["id"],)).fetchall()
    for row in reversed(failed):
        lines.append(f"    ✗ exit {row['exit_code']}  {one_line(row['text'], 110)}")
        if row["detail"]:
            lines.append(f"        {one_line(row['detail'], 120)}")
    last = book.execute("SELECT * FROM events WHERE run=? AND kind='command' ORDER BY seq DESC LIMIT 8", (run["id"],)).fetchall()
    if last:
        lines.append("  last commands")
        for row in reversed(last):
            mark = "✓" if row["exit_code"] == 0 else "✗" if row["exit_code"] else "·"
            lines.append(f"    {mark} {one_line(row['text'], 116)}")
    files = run["files"]
    if run["state"] == "running" and files is None:
        patched = [row[0] for row in book.execute("SELECT DISTINCT text FROM events WHERE run=? AND kind='file'", (run["id"],))]
        files = {"seen": changed_files(run["folder"], run["started"], None), "patched": patched}
    if files:
        seen, patched = files.get("seen"), files.get("patched") or []
        if seen is not None:
            lines.append(f"  changed   {seen['count']} files in its folder changed during the run"
                         + (" (big build folders were not looked into)" if seen.get("partial") else "")
                         + (": " + ", ".join(seen["names"][:8]) + (" …" if seen["count"] > 8 else "") if seen["names"] else ""))
        if patched:
            lines.append(f"  patched   {len(patched)} files by its own edits: " + ", ".join(short(path) for path in patched[:6])
                         + (" …" if len(patched) > 6 else ""))
    under = [other for other in data["runs"] if other.get("under") == run["id"]]
    if under:
        lines.append("  sub-agents " + ", ".join(
            f"{other['role'] or 'sub-agent'} ({other['state']}, {other['commands']} commands)" for other in under[:8]))
    if run["looked_at"]:
        lines.append("  looked at " + ", ".join(f"{other} ({count} commands)" for other, count in
                                              sorted(run["looked_at"].items(), key=lambda item: -item[1])[:6])
                     + (f" · its verdict: {run['verdict']}" if run["verdict"] else " · no verdict line in its last message"))
    if run["checked_by"]:
        lines.append("  looked at by " + ", ".join(
            f"{other} ({how['commands']} commands" + (f", verdict {how['verdict']})" if how["verdict"] else ", no verdict)")
            for other, how in list(run["checked_by"].items())[:6]))
    elif run["kind"] == "worker":
        lines.append("  looked at by no other worker" + (" yet" if run["state"] == "running" else ""))
    if run["last_message"]:
        lines.append("  said last (the worker's own account, not evidence)")
        for row in run["last_message"].strip().splitlines()[-8:]:
            lines.append("    " + one_line(row, 118))
    return "\n".join(lines)


def show(database, argument="", *, seconds=20.0, days=1):
    """`/workers [NAME|all]` and `xframe workers`: bring the book up to date, then the words."""
    path = book_path(database)
    if path is None:
        return "The worker book needs a saved database."
    book = open_book(path)
    try:
        left = refresh(book, days=days, seconds=seconds)
        data = summary(book, database, days=days)
        word = argument.strip()
        if word and word != "all":
            return render_one(book, data, word)
        return render(data, everything=word == "all", left=left)
    finally:
        book.close()


def note_running(database, seconds=3.0):
    """Called about once a minute by an open window: remember which unit each running worker belongs to
    (only knowable while it runs) and read what the records gained. Never an error."""
    path = book_path(database)
    if path is None:
        return
    try:
        book = open_book(path)
        try:
            refresh(book, days=1, seconds=seconds)
        finally:
            book.close()
    except (sqlite3.Error, OSError):
        pass
