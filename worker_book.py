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
or naming another worker's folder, after that worker's run started) plus the verdict line of the
looker's last message; a look without a command is not seen, and a command that copies into or
removes a folder counts like one that reads it. Files changed by shell commands are found by their
change time, so two workers in one folder share them. Only Codex exec workers are read for now.
"""

import datetime
import fnmatch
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
    exit_code INTEGER, seconds REAL, detail TEXT, places TEXT, PRIMARY KEY(run, seq));
CREATE INDEX IF NOT EXISTS runs_started ON runs(started);
"""
BOOK_VERSION = 2                         # the book is a copy of the records: another version is read again
COMMAND_LIMIT = 600
PLACES_LIMIT = 3000
OUTPUT_TAIL = 300
ASKED_LIMIT = 400
KEEP_DAYS = 14
SKIP_FOLDERS = {"node_modules", "target", "__pycache__", "obj", "build", "dist", "venv"}
FILE_NAMES = 30
WALK_LIMIT = 20000
WALK_SECONDS = 0.4
LIST_ROWS = 40
COLUMNS = (30, 22, 14, 15, 9, 36, 6)     # the list fits a 146-column window
WANTED = (b"session_meta", b"turn_context", b"token_usage_record", b"event_msg")
PLACE = re.compile(r"[~\w.@+*?-]*(?:/[\w.@+*?-]+)+/?")      # a word with a slash in it: a path, whole or relative
WORD = re.compile(r"[\w.@+-]+")
MOVE = re.compile(r"(?:^|[;&|(\s])cd\s+(?:--\s+)?[\"']?([~\w.@+/-]+)")
BIG_DOT_FOLDERS = {".git", ".venv", ".cache", ".tox", ".mypy_cache", ".pytest_cache", ".cargo", ".npm", ".gradle"}
LIVE_STATES = ("running", "paused")
PAUSED = "paused (frozen; it makes no progress until someone resumes it)"


def book_path(database):
    """workers.db next to the main database; None for a database that is not a file."""
    return Path(database).with_name("workers.db") if database and str(database) not in ("", ":memory:") else None


def open_book(path, *, timeout=2.0):
    book = private_files.connect(path, timeout=timeout, isolation_level=None)
    book.row_factory = sqlite3.Row
    try:
        book.execute("PRAGMA journal_mode=WAL")
        if book.execute("PRAGMA user_version").fetchone()[0] != BOOK_VERSION:
            book.executescript("BEGIN IMMEDIATE; DROP TABLE IF EXISTS events; DROP TABLE IF EXISTS runs; "
                               + SCHEMA + f"PRAGMA user_version={BOOK_VERSION}; COMMIT;")
        else:
            book.executescript(SCHEMA)
    except sqlite3.OperationalError:
        pass                             # another window is writing; the tables are there or come next time
    return book


def sessions_root():
    """One spelling of the folder, whatever CODEX_HOME looks like (a link, a relative path): the record a
    running worker holds open and the record in the day folder must be the same path."""
    return Path(os.path.realpath(Path(os.environ.get("CODEX_HOME") or Path.home() / ".codex") / "sessions"))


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


def holding_unit(pid, *, proc=Path("/proc"), cgroups=Path("/sys/fs/cgroup")):
    """Read the unit and its freezer state from the unified cgroup hierarchy."""
    from machine_watch import service_name

    try:
        with open(proc / str(pid) / "cgroup", encoding="utf-8", errors="replace") as handle:
            memberships = handle.read().splitlines()
    except (OSError, UnicodeError):
        return "", False
    unified = next((line[3:] for line in memberships if line.startswith("0::")), None)
    if unified is None:
        leaf = memberships[-1].rsplit("/", 1)[-1] if memberships else ""
        return service_name(leaf), False
    parts = Path(unified.lstrip("/")).parts
    if ".." in parts:
        return "", False
    for index in range(len(parts) - 1, -1, -1):
        if name := service_name(parts[index]):
            group = cgroups.joinpath(*parts[:index + 1])
            for file, mark in (("cgroup.events", "frozen 1"), ("cgroup.freeze", "1")):
                try:
                    if mark in (group / file).read_text().splitlines():
                        return name, True
                except (OSError, UnicodeError):
                    pass
            return name, False
    return "", False


def holders():
    """{record path: {"pid", "unit", "folder", "paused"}} for every running Codex of this user: the record a
    process holds open is the session it is writing."""
    found = {}
    # Only records in the agent home xframe itself uses (CODEX_HOME, else ~/.codex): a Codex that runs
    # with another home keeps its records to itself.
    home = str(sessions_root()) + os.sep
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
            if not (target.startswith(home) and target.endswith(".jsonl") and "/rollout-" in target):
                continue
            target = os.path.realpath(target)
            if target.startswith(home):
                try:
                    folder = os.readlink(f"/proc/{entry}/cwd")
                except OSError:
                    folder = ""
                unit, paused = holding_unit(entry)
                found[target] = {"pid": int(entry), "unit": unit, "folder": folder, "paused": paused}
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


def word(value):
    return value if isinstance(value, str) and value else None


def whole(value):
    return value if isinstance(value, int) and not isinstance(value, bool) and abs(value) < 2 ** 62 else None


def number(value):
    return float(value) if isinstance(value, (int, float)) and not isinstance(value, bool) and abs(value) < 1e12 else 0.0


def end_of(output, limit):
    """The masked end of a command's output. The cut is made at a word, before the masking: half a key
    would not be known as one."""
    output = str(output or "")
    if len(output) > 8 * limit:
        output = output[-8 * limit:]
        output = output.split(None, 1)[1] if len(output.split(None, 1)) > 1 else ""
    return one_line(redact.saved_output(output), len(output) + 1)[-limit:]


def places_of(command):
    """The path-like words of the whole (masked) command, for "who looked at whom": the stored command is cut."""
    found, size = [], 0
    for place in dict.fromkeys(PLACE.findall(command)):
        size += len(place) + 1
        if size > PLACES_LIMIT:
            break
        found.append(place)
    return "\n".join(found)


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


def read_record(book, path, held=None, now=None, *, deadline=None):
    """Add what the record gained since the last look. One transaction: two windows never add a line twice."""
    now = now or time.time()
    try:
        size = os.path.getsize(path)
    except OSError:
        return False
    known = book.execute("SELECT position, unit FROM runs WHERE record=?", (path,)).fetchone()
    if known and known["position"] == size and (not held or known["unit"] or not held.get("unit")):
        return False
    book.execute("BEGIN IMMEDIATE")
    try:
        run = book.execute("SELECT * FROM runs WHERE record=?", (path,)).fetchone()
        if run is None:
            book.execute("INSERT INTO runs(agent, record, seen) VALUES('codex', ?, ?)", (path, now))
            run = book.execute("SELECT * FROM runs WHERE record=?", (path,)).fetchone()
        fields = dict(run)
        if fields["position"] > size:          # the record became shorter: it was written again, read it again
            book.execute("DELETE FROM events WHERE run=?", (run["id"],))
            fields.update(position=0, commands=0, failed=0, complete=0, last_message=None, tokens=None, files=None,
                          asked=None, started=None, ended=None, model=None)
        seq = book.execute("SELECT coalesce(max(seq), 0) FROM events WHERE run=?", (run["id"],)).fetchone()[0]
        with open(path, "rb") as handle:
            handle.seek(fields["position"])
            while True:
                if deadline is not None and time.monotonic() >= deadline:
                    raise TimeoutError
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
                try:
                    seq = take(book, fields, row, payload, seq)
                except sqlite3.OperationalError:
                    raise                      # the book is locked or full: the whole record again next time
                except Exception:              # a line of a shape nobody expected is left out, never an error
                    seq = book.execute("SELECT coalesce(max(seq), 0) FROM events WHERE run=?", (run["id"],)).fetchone()[0]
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
        run["session"] = word(payload.get("id")) or word(payload.get("session_id"))
        run["folder"] = run["folder"] or word(payload.get("cwd"))
        if isinstance(source, dict):           # a helper another session started
            helper = source.get("subagent")
            spawn = helper.get("thread_spawn") if isinstance(helper, dict) else None
            spawn = spawn if isinstance(spawn, dict) else {}
            run["kind"], run["parent"] = "subagent", word(spawn.get("parent_thread_id"))
            role = word(spawn.get("agent_role")) or word(spawn.get("agent_nickname")) or word(helper) or ""
            run["role"] = safe(role, 60) or None
        else:
            run["kind"] = "worker" if source == "exec" else "chat"
        run["started"] = run["started"] or at
    elif kind == "turn_context":
        run["model"] = safe(word(payload.get("model")), 60) or run["model"]
    elif kind == "token_usage_record":
        usage = payload.get("thread_token_usage")
        total = whole(usage.get("total_tokens")) if isinstance(usage, dict) else None
        if total is not None:
            run["tokens"] = total
    elif kind == "event_msg" and inner == "task_started":
        run["complete"], run["started"] = 0, run["started"] or at
    elif kind == "event_msg" and inner == "task_complete":
        run["complete"], run["ended"] = 1, at
        if words := spoken(payload.get("last_agent_message")):
            run["last_message"] = redact.terminal(words)
    elif kind == "event_msg" and inner == "item_completed" and isinstance(payload.get("item"), dict):
        item = payload["item"]
        what = str(item.get("type", "")).replace("_", "").lower()
        if what == "commandexecution":
            code = whole(item.get("exit_code"))
            failed = item.get("status") == "failed" or bool(code)
            length = item.get("duration")
            seconds = number(length.get("secs")) + number(length.get("nanos")) / 1e9 if isinstance(length, dict) else None
            tail = end_of(item.get("aggregated_output"), OUTPUT_TAIL) if failed else None
            # Masked as a command line (short values of key-like flags too), like the commands of a chat.
            command = redact.command(command_text(item.get("command")))
            seq += 1
            book.execute("INSERT INTO events VALUES(?,?,?,?,?,?,?,?,?,?)",
                         (run["id"], seq, at, "command", word(item.get("cwd")), one_line(command, COMMAND_LIMIT),
                          code, seconds, tail, places_of(command)))
            run["commands"] += 1
            run["failed"] += 1 if failed else 0
        elif what == "filechange":
            for path, how in changed_paths(item.get("changes")):
                seq += 1
                book.execute("INSERT INTO events VALUES(?,?,?,?,?,?,?,?,?,?)",
                             (run["id"], seq, at, "file", None, safe(path, COMMAND_LIMIT), None, None, safe(how, 40), None))
        elif what == "usermessage" and not run["asked"]:
            run["asked"] = one_line(redact.command(spoken(item.get("content"))), ASKED_LIMIT) or None
        elif what == "agentmessage" and spoken(item.get("content")).strip():
            run["last_message"] = redact.terminal(spoken(item.get("content")))
    if at and not run["complete"]:
        run["ended"] = at                      # the last sign of life, until the task says it is done
    return seq


# -- what changed --------------------------------------------------------------------------------

def changed_files(folder, started, ended):
    """Files under the worker's folder whose change time lies in its run: {"count", "names", "partial"}.
    Bounded: big build folders are skipped ("partial": "build") and the walk stops after a short time
    ("partial": "large"). Folders of tools (.git, .venv, caches) are not the worker's work and not counted."""
    if not folder or not started or not os.path.isdir(folder):
        return None
    deadline, visited, found, partial = time.monotonic() + WALK_SECONDS, 0, [], False
    low, high = started - 2, (ended or time.time()) + 2
    for root, folders, files in os.walk(folder):
        skipped = [name for name in folders if name in BIG_DOT_FOLDERS or name in SKIP_FOLDERS]
        partial = partial or ("build" if any(name in SKIP_FOLDERS for name in skipped) else False)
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
            partial = "large"
            break
    found.sort(reverse=True)
    return {"count": len(found), "names": [name for _, name in found[:FILE_NAMES]], "partial": partial}


# -- keeping the book ------------------------------------------------------------------------------

def records_to_read(book, dated, running):
    paths = dict.fromkeys((*running, *reversed(dated)))
    home = str(sessions_root()) + os.sep
    # A run can outlast the date folders we scan. Its last lines still belong in the book.
    for (record,) in book.execute("SELECT record FROM runs WHERE kind='worker' AND complete=0"):
        if record not in paths and record.startswith(home) and os.path.realpath(record).startswith(home):
            paths[record] = None
    return paths


def refresh(book, *, days=1, seconds=20.0, now=None, running=None):
    """Read what the records gained. Returns how many records are still unread when the time ran out."""
    now = now or time.time()
    running = holders() if running is None else running
    deadline = time.monotonic() + seconds
    dated = record_files(days, now)
    try:
        paths = list(records_to_read(book, dated, running))
    except sqlite3.OperationalError:
        paths = list(dict.fromkeys((*running, *reversed(dated))))
    left = 0
    for index, path in enumerate(paths):
        if time.monotonic() > deadline:
            left = len(paths) - index
            break
        try:
            read_record(book, path, running.get(path), now)
        except Exception:                      # locked by another window, the file went away, a record of a shape
            left += 1                          # nobody expected: next time, and never an error for the window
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
        expired = [(row["id"],) for row in book.execute(
            "SELECT id, record FROM runs WHERE coalesce(ended, started, seen) < ?", (old,)) if row["record"] not in running]
        book.executemany("DELETE FROM events WHERE run=?", expired)
        book.executemany("DELETE FROM runs WHERE id=?", expired)
    except Exception:
        pass
    return left


def chat_sessions(database, *, timeout=0.2):
    """Codex sessions that are xframe chats (already in the chat book)."""
    if not database:
        return set()
    try:
        main = sqlite3.connect(f"file:{database}?mode=ro", uri=True, timeout=timeout)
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
    """{run id: {other worker's key: [when, ...]}}: the commands a worker ran inside another worker's folder,
    or that name a path in it: whole, from its home (~/), relative to where the command ran or to where a
    `cd` in it went, with * and ?, and by the folder's bare name when the command ran in the folder above.
    A worker's own folder and the folders above it do not count. Sub-agents work in their parent's
    folder and are not counted here. Not seen: a path behind a link or in a variable."""
    workers = [run for run in runs if run["kind"] == "worker" and run["folder"]]
    folders = {}
    for run in workers:
        folders.setdefault(os.path.normpath(run["folder"]), run["key"])
    if len(folders) < 2:
        return {}
    inside, parts, homes = {}, {}, {}
    for path in folders:
        inside.setdefault(os.path.dirname(path), {})[os.path.basename(path)] = path
        parts[path] = path.split("/")

    def home_of(place):
        if place not in homes:
            step, found = place, None
            while step and step != "/":
                if step in folders:
                    found = step
                    break
                step = os.path.dirname(step)
            homes[place] = found
        return homes[place]

    def wild(pattern):
        want = pattern.split("/")
        return {path for path, have in parts.items() if len(want) >= len(have)
                and all(fnmatch.fnmatchcase(have[i], want[i]) for i in range(len(have)))}

    out = {}
    for run in workers:
        own = os.path.normpath(run["folder"])
        counts = {}
        for row in book.execute("SELECT stamp, folder, text, places FROM events WHERE run=? AND kind='command'", (run["id"],)):
            text = row["text"] or ""
            place = os.path.normpath(row["folder"]) if row["folder"] else ""
            bases = [place] if place else []
            if place and "cd " in text:
                bases += [os.path.normpath(os.path.join(place, os.path.expanduser(target))) for target in MOVE.findall(text)]
            hit = {home_of(place)} if place else set()
            for token in row["places"].split("\n") if row["places"] is not None else PLACE.findall(text):
                if not token:
                    continue
                if token.startswith("~"):
                    spots = [os.path.expanduser(token)]
                elif token.startswith("/"):
                    spots = [token]
                else:
                    spots = [os.path.join(base, token) for base in bases]
                for spot in spots:
                    spot = os.path.normpath(spot)
                    if "*" in spot or "?" in spot:
                        hit |= wild(spot)
                    else:
                        hit.add(home_of(spot))
            named = None
            for base in bases:
                below = inside.get(base)
                if below:
                    named = set(WORD.findall(text)) if named is None else named
                    hit.update(path for name, path in below.items() if name in named)
            for path in hit:
                if path and path != own and not own.startswith(path + "/"):
                    counts.setdefault(folders[path], []).append(row["stamp"])
        if counts:
            out[run["id"]] = counts
    return out


def whole_folder(folder):
    home = str(Path.home())
    return "~" + folder[len(home):] if folder == home or folder.startswith(home + "/") else folder


def run_states(rows, chats, running, cutoff):
    runs = []
    for row in rows:
        held = running.get(row["record"])
        if row["session"] in chats or (held is None and (row["ended"] or row["started"] or row["seen"] or 0) < cutoff):
            continue
        run = dict(row)
        if held is None:
            run["state"] = "ended" if row["complete"] else "cut off"
        else:
            run["state"] = "paused" if held.get("paused") else "running"
            run["unit"] = held.get("unit") or run["unit"]
        runs.append(run)
    return runs


def name_workers(workers):
    units = {}
    for run in workers:                        # a unit is only known while it runs: its folder keeps the name
        if run["unit"] and run["folder"]:
            units[run["folder"]] = run["unit"]
    # One worker = one unit, else one folder (the whole path: two folders may end alike).
    for run in workers:
        unit = run["unit"] or units.get(run["folder"])
        run["key"] = unit or os.path.normpath(run["folder"] or "?")
        run["name"] = unit or short(run["folder"])
    alike = {}
    for run in workers:
        alike.setdefault(run["name"], set()).add(run["key"])
    for run in workers:
        if len(alike[run["name"]]) > 1 and run["folder"]:
            run["name"] = whole_folder(os.path.normpath(run["folder"]))


def prompt_snapshot(database, since, deadline):
    """Read recent worker state without walking work folders or loading command evidence."""
    path = book_path(database)
    now = time.time()
    if path is None:
        return now, []
    paths = record_files(1, now)
    running = holders() if paths or path.exists() or sessions_root().is_dir() else {}
    if not (paths or running or path.exists()) or time.monotonic() >= deadline:
        return now, []
    book = open_book(path, timeout=0.02)
    try:
        for record in records_to_read(book, paths, running):
            if time.monotonic() >= deadline:
                raise TimeoutError
            read_record(book, record, running.get(record), now, deadline=deadline)
        rows = book.execute("SELECT id, session, record, unit, folder, started, ended, seen, complete, last_message "
                            "FROM runs WHERE kind='worker' ORDER BY started")
        # Keep older rows for workers that were live in the previous note and may have cut off.
        cutoff = min(now - KEEP_DAYS * 86400, since) if since is not None else now - 2 * 86400
        runs = run_states(rows, chat_sessions(database, timeout=0.02), running, cutoff)
        name_workers(runs)
        return time.time(), runs
    finally:
        book.close()


def summary(book, database=None, *, days=1, now=None, running=None):
    """Everything the views show, as plain data (also `xframe workers --json`)."""
    import review
    now = now or time.time()
    running = holders() if running is None else running
    rows = book.execute("SELECT * FROM runs WHERE kind IN ('worker', 'subagent') ORDER BY started")
    runs = run_states(rows, chat_sessions(database), running, now - (days + 1) * 86400)
    for run in runs:
        try:
            run["files"] = json.loads(run["files"]) if run["files"] else None
        except ValueError:
            run["files"] = None
        verdict = review.verdict_for(run["last_message"]) if run["last_message"] else "none given"
        run["verdict"] = verdict if verdict in review.VERDICTS else None
    workers = [run for run in runs if run["kind"] == "worker"]
    name_workers(workers)
    # A sub-agent is listed under the worker that started it. One whose parent is not a worker here (a
    # chat's helper, a parent that is gone) is not a worker and is left out.
    by_session = {run["session"]: run for run in workers if run["session"]}
    waiting = [run for run in runs if run["kind"] == "subagent"]
    while waiting:
        placed = [run for run in waiting if run["parent"] in by_session]
        if not placed:
            break
        for run in placed:
            parent = by_session[run["parent"]]
            run["name"] = f"{parent['name']} › {run['role'] or 'sub-agent'}"
            run["under"], run["key"] = parent.get("under") or parent["id"], f"sub:{run['id']}"
            if run["session"]:
                by_session.setdefault(run["session"], run)
        waiting = [run for run in waiting if "under" not in run]
    runs = [run for run in runs if run["kind"] == "worker" or run.get("under")]
    # A look counts for a run when it was made after that run started; the looker's verdict line is its
    # own last word, and says for how many workers it stands.
    looks = looked_at(book, runs)
    names = {run["key"]: run["name"] for run in runs}
    incoming = {}
    for run in runs:
        mine = looks.get(run["id"], {})
        run["looked_at"] = {names[key]: len(stamps) for key, stamps in mine.items()}
        for key, stamps in mine.items():
            incoming.setdefault(key, []).append((run, stamps, len(mine)))
    for run in runs:
        seen, since = {}, run["started"] or 0
        for other, stamps, together in incoming.get(run["key"], []) if run["kind"] == "worker" else ():
            if other["key"] == run["key"]:
                continue
            after = sum(1 for at in stamps if at is None or at >= since)
            how = seen.setdefault(other["name"], {"commands": 0, "before": 0, "verdict": None, "together": 1})
            how["commands"] += after
            how["before"] += len(stamps) - after
            if after:
                how["verdict"], how["together"] = other["verdict"], together
        run["checked_by"] = seen
        run["checked"] = any(how["commands"] for how in seen.values())
    return {"at": now, "days": days, "runs": runs}


def one(book, data, name):
    """One worker's newest run with every command it ran (`xframe workers NAME --json`)."""
    run = find(data, name)
    if run is None:
        return None
    rows = book.execute("SELECT seq, stamp, kind, folder, text, exit_code, seconds, detail FROM events WHERE run=? ORDER BY seq",
                        (run["id"],)).fetchall()
    return {"at": data["at"], "run": dict(run, last_message=last_message(run)), "events": [dict(row) for row in rows]}


def last_message(run):
    """Older books only saved the last 4000 characters. Recover the rest on a detail request."""
    kept = run["last_message"]
    if not kept or len(kept) != 4000:
        return kept
    try:
        record = Path(run["record"]).resolve()
        if not record.is_relative_to(sessions_root()):
            return kept
        with record.open("rb") as handle:
            for line in handle:
                if b"task_complete" not in line[:300] and b"item_completed" not in line[:300]:
                    continue
                try:
                    row = json.loads(line)
                    payload = row.get("payload") or {}
                    if row.get("type") != "event_msg":
                        continue
                    if payload.get("type") == "task_complete":
                        value = payload.get("last_agent_message")
                    elif payload.get("type") == "item_completed":
                        item = payload.get("item") or {}
                        kind = str(item.get("type", "")).replace("_", "").lower()
                        value = item.get("content") if kind == "agentmessage" else None
                    else:
                        continue
                    words = spoken(value)
                    if words.strip():
                        kept = redact.terminal(words)
                except (ValueError, AttributeError):
                    continue
    except OSError:
        pass
    return kept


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
    if run["state"] in LIVE_STATES:
        return run["state"] + " " + span(now - (run["started"] or now))
    when = machine_watch.clock(run["ended"] or run["started"] or now, now)
    return ("ended " if run["state"] == "ended" else "cut off ") + when


def files_words(run):
    files = run["files"]
    if files is None:
        return "…" if run["state"] in LIVE_STATES else "-"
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
        if run["key"] in latest:
            earlier[run["key"]] = earlier.get(run["key"], 0) + 1
        latest[run["key"]] = run
    return list(latest.values()), earlier


def fitting(table, width):
    """The columns that fit the window, and their widths: a row that wraps puts a verdict under the wrong worker."""
    for columns in (range(7), (0, 2, 3, 4, 5), (0, 2, 3, 5), (0, 2, 5)):
        widths = {column: min(COLUMNS[column], max(len(row[column]) for row in table)) for column in columns}
        if not width or 2 + sum(widths.values()) + 2 * (len(widths) - 1) < width:
            return list(columns), widths
    widths[0] = min(widths[0], 20)             # a very narrow window: the name gives way, the verdict comes first in its cell
    widths[5] = max(10, width - 7 - widths[0] - widths[2])
    return list(columns), widths


def render(data, *, everything=False, left=0, width=None):
    now = data["at"]
    helpers = {}
    for run in data["runs"]:
        if run.get("under"):
            helpers[run["under"]] = helpers.get(run["under"], 0) + 1
    runs, earlier = newest_per_worker([run for run in data["runs"] if not run.get("under")])
    if not runs:
        return ("Workers\n  No worker runs in the last days. xframe reads the records of `codex exec` jobs by itself; "
                "nothing has to be set up." + (f"\n  Still reading {left} records." if left else ""))
    runs.sort(key=lambda run: (run["state"] not in LIVE_STATES, -(run["ended"] or run["started"] or 0)))
    live = sum(run["state"] == "running" for run in runs)
    paused = sum(run["state"] == "paused" for run in runs)
    cut = sum(run["state"] == "cut off" for run in runs)
    head = f"Workers · last {data['days'] + 1} days · {live} running"
    if paused:
        head += f" · {paused} paused"
    head += f" · {len(runs) - live - paused} ended" + (f" ({cut} cut off)" if cut else "")
    shown = runs if everything else runs[:LIST_ROWS]
    table = [("worker", "model", "state", "commands", "files", "verdict · looked at", "tokens")]
    for run in shown:
        name = run["name"] + (f" (+{earlier[run['key']]})" if run["key"] in earlier else "")
        name += f" · {helpers[run['id']]} sub" if run["id"] in helpers else ""
        commands = str(run["commands"]) + (f" ({run['failed']} failed)" if run["failed"] else "")
        table.append((name, run["model"] or "Codex", state_words(run, now), commands,
                      files_words(run), look_words(run) or "-", count_words(run["tokens"]) if run["tokens"] else "-"))
    columns, widths = fitting(table, width)
    lines = [head] + [("  " + "  ".join(one_line(row[i], widths[i]).ljust(widths[i]) for i in columns).rstrip())[:width or None]
                      for row in table]
    if len(shown) < len(runs):
        lines.append(f"  … {len(runs) - len(shown)} more: /workers all")
    if paused:
        lines.append("  " + PAUSED)
    unchecked = [run["name"] for run in runs if run["kind"] == "worker" and not run["checked"] and run["state"] not in LIVE_STATES]
    if unchecked and any(run["checked"] or run["looked_at"] for run in runs):
        lines.append(f"  ended, and no look at this run by another worker was seen: {len(unchecked)} · " + ", ".join(unchecked[:6])
                     + (" …" if len(unchecked) > 6 else ""))
    lines.append("  A look is a command in or naming a worker's folder; the verdict is the looker's own last line."
                 " /workers NAME shows one worker."
                 + (f" Still reading {left} records." if left else ""))
    return "\n".join(lines)


def find(data, name):
    """The newest run whose name, unit, folder or session matches."""
    wanted = name.strip().casefold()
    exact = [run for run in data["runs"] if wanted in (run["name"].casefold(), (run["unit"] or "").casefold(),
                                                        os.path.basename(run["folder"] or "").casefold())]
    close = exact or [run for run in data["runs"] if wanted in run["name"].casefold()
                      or (run["session"] or "").casefold().startswith(wanted)]
    return close[-1] if close else None


def render_one(book, data, name, *, full=False):
    import machine_watch
    run = find(data, name)
    if run is None:
        return f"No worker named “{one_line(name, 60)}” in the last {data['days'] + 1} days. /workers lists them."
    now = data["at"]
    runs_of = [other for other in data["runs"] if other["key"] == run["key"]]
    lines = [f"Worker {run['name']} · Codex" + (f" · {run['model']}" if run["model"] else "") + f" · {state_words(run, now)}"
             + (f" · run {len(runs_of)} of {len(runs_of)}" if len(runs_of) > 1 else "")]
    if run["folder"]:
        lines.append(f"  folder    {short(run['folder'])}")
    if run["asked"]:
        lines.append(f"  asked     {one_line(run['asked'], 200)}")
    started = run["started"] or now
    if run["started"]:
        lines.append(f"  started   {machine_watch.clock(started, now)}")
    if run["state"] == "ended" and run["ended"]:
        lines.append(f"  ended     {machine_watch.clock(run['ended'], now)} · task completed")
    elif run["state"] == "cut off":
        at = f" · last activity {machine_watch.clock(run['ended'], now)}" if run["ended"] else ""
        lines.append(f"  cut off   no completion recorded{at}")
    elif run["state"] == "paused":
        lines.append("  " + PAUSED)
    finish = now if run["state"] in LIVE_STATES else run["ended"] or now
    lines.append(f"  ran       {run['commands']} commands, {run['failed']} failed, over {span(finish - started)}"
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
    if run["state"] in LIVE_STATES and files is None:
        patched = [row[0] for row in book.execute("SELECT DISTINCT text FROM events WHERE run=? AND kind='file'", (run["id"],))]
        files = {"seen": changed_files(run["folder"], run["started"], None), "patched": patched}
    if files:
        seen, patched = files.get("seen"), files.get("patched") or []
        if seen is not None:
            lines.append(f"  changed   {seen['count']} files in its folder changed during the run"
                         + (" (at least: the folder is large, the count stopped early)" if seen.get("partial") == "large"
                            else " (build folders were not looked into)" if seen.get("partial") else "")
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
        pieces = []
        for other, how in list(run["checked_by"].items())[:6]:
            if not how["commands"]:
                pieces.append(f"{other} ({how['before']} commands, all before this run started: not a look at this run)")
                continue
            verdict = "no verdict line" if not how["verdict"] else f"its verdict line: {how['verdict']}" + (
                f", one line for the {how['together']} workers it looked at" if how["together"] > 1 else "")
            pieces.append(f"{other} ({how['commands']} commands since this run started; {verdict})")
        lines.append("  looked at by " + "; ".join(pieces))
        lines.append("    (a look is a command in or naming this folder, also one that copies into it or removes it;"
                     " the verdict is the looker's own last line)")
    elif run["kind"] == "worker":
        lines.append("  no look by another worker was seen" + (" yet" if run["state"] in LIVE_STATES else "")
                     + " (a look is a command in or naming this folder)")
    if full and (message := last_message(run)):
        # Whole, for a reader that is a program (an agent that would otherwise tail the worker's files).
        lines.append("  said last (the worker's own account, not evidence)")
        lines.extend("    " + row for row in message.splitlines())
    elif run["last_message"]:
        lines.append("  said last (the worker's own account, not evidence)")
        rows = run["last_message"].strip().splitlines()
        if len(rows) > 8:
            lines.append(f"    … {len(rows) - 8} earlier lines (xframe workers NAME | cat shows all)")
        for row in rows[-8:]:
            lines.append("    " + one_line(row, 118))
    return "\n".join(lines)


def show(database, argument="", *, seconds=20.0, days=1, width=None, full=False):
    """`/workers [NAME|all]` and `xframe workers`: bring the book up to date, then the words."""
    path = book_path(database)
    if path is None:
        return "The worker book needs a saved database."
    if not path.parent.is_dir():
        return f"There is no xframe database in {one_line(str(path.parent), 120)}."
    book = open_book(path)
    try:
        running = holders()
        left = refresh(book, days=days, seconds=seconds, running=running)
        data = summary(book, database, days=days, running=running)
        word = argument.strip()
        if word and word != "all":
            return render_one(book, data, word, full=full)
        return render(data, everything=word == "all", left=left, width=width)
    except (sqlite3.Error, OSError):
        raise
    except Exception as exc:                   # the list is a view: a fault in it never closes a window
        return f"xframe could not put the worker list together ({type(exc).__name__}). Nothing else is affected."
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
    except Exception:
        pass
