"""The on-demand structure view for one saved reply."""

from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from datetime import datetime
import math
import os
from pathlib import Path
from queue import Empty, Queue
import re
import shutil
import signal
import sqlite3
import stat
import subprocess
import tempfile
import time

import chat_evidence
import folder_snapshot
import history
import redact
import reply_pack

HELP = ("Show changed code and check timing. Map leads can be out of date. "
        "They give no proof that tests passed.")
BUILD = "Run engram build . in the project folder to make a map."
LEADS = "Leads from the code map may be incomplete or out of date."
NO_LEADS = "the map gave no leads"
TIMEOUT = "the map did not answer in time"
LOOK_SECONDS = 1.65
_MAP_WORKERS = ThreadPoolExecutor(max_workers=4, thread_name_prefix="structure-map")
_EXTENSIONS = set((
    ".py .pyi .pyw .ipynb .js .jsx .mjs .cjs .ts .tsx .mts .cts .go .rs .c .h .cc .cpp .cxx .hh .hpp "
    ".cs .java .kt .kts .scala .swift .m .mm .rb .php .pl .pm .lua .sh .bash .zsh .fish .ps1 "
    ".r .jl .ex .exs .erl .hrl .fs .fsx .clj .cljs .groovy .dart .zig .nim .hs .ml .mli .sql "
    ".sol .vy .move .svelte .vue .html .css .scss .sass .less .proto .graphql .tf .nix"
).split())
_SOURCE_NAMES = {"Makefile", "GNUmakefile", "CMakeLists.txt", "Dockerfile", "Containerfile", "Rakefile", "Jenkinsfile"}
_DEPTH = re.compile(r"depth ([1-3]) — [0-9]+ dependent\(s\):")
_EDGE = re.compile(r"  (.+?)::(.+?)\s+--([\w-]+)-->\s+\((.+):([1-9][0-9]*)\)")
_TEST_NAMES = re.compile(r"(^test_|_test\.|\.test\.|\.spec\.|^spec_|_spec\.|Tests?\.[^.]+$)")


def _source_file(row):
    name = Path(row["path"]).name
    return row["kind"] != "reported" and (Path(name).suffix.lower() in _EXTENSIONS or name in _SOURCE_NAMES)


def _relative(name):
    path = Path(name)
    return bool(name and not path.is_absolute() and all(part not in ("", ".", "..") for part in name.split("/"))
                and redact.text(name) == name)


def _inside(folder, name):
    if _relative(name):
        path = folder / name
        if path.resolve().is_relative_to(folder):
            return path


def _check_order(command, changed):
    start, end = command.get("start"), command.get("end")
    if changed is None or end is None:
        return "unknown"
    if command.get("ended_reported"):
        # The agent protocol reports integer milliseconds. The file stat is in nanoseconds.
        before = (round(end * 1000) + 1) * 10**6 <= changed
    else:
        before = int(end) < changed // 10**9
    if before:
        return "before"
    if command.get("started_reported") and start is not None and start <= end:
        if round(start * 1000) * 10**6 > changed:
            return "after"
    return "unknown"


def _timing(row, commands):
    groups = {"before": [], "after": [], "unknown": []}
    for number, command in enumerate(commands, 1):
        if not command.get("check"):
            continue
        label = chat_evidence.command_label(command) or command.get("command") or "command text unavailable"
        label = redact.terminal(label).replace("\n", " ")
        label = f"#{number} {label}"
        foreground = command.get("foreground")
        if foreground is None:  # Older books only saved the already cleaned command.
            shell = command.get("shell", "")
            foreground = bool(shell and len(shell) < chat_evidence._COMMAND_LIMIT
                              and chat_evidence._read_checks(shell, command.get("exit_code")) == (True, False))
        order = _check_order(command, row.get("ctime_ns")) if foreground else "unknown"
        groups[order].append(label)
    titles = {"before": "Before the file's last change", "after": "After the file's last change",
              "unknown": "Timing could not be placed"}
    line = " · ".join(f"{titles[order]}: {', '.join(checks)}" for order, checks in groups.items() if checks)
    return line or "No command naming a test runner or check was recorded for this reply."


def _copy_map(source, target, deadline):
    """Give SQLite a private copy, including any WAL, so reads cannot touch the live map."""
    paths = (source, source.with_name(source.name + "-wal"))

    def stamps():
        return tuple(folder_snapshot._stat(path, strict=True) for path in paths)

    def open_map(name, flags):
        return os.open(name, flags | os.O_NOFOLLOW | os.O_NONBLOCK)

    before = stamps()
    for path, stamp in zip(paths, before):
        if stamp is None:
            continue
        if not stat.S_ISREG(stamp[4]):
            raise ValueError("map file unavailable")
        with open(path, "rb", opener=open_map) as reader, (target.parent / path.name).open("wb") as writer:
            if folder_snapshot._stat_values(os.fstat(reader.fileno())) != stamp:
                raise ValueError("map changed while opening")
            while data := reader.read(1 << 20):
                if time.monotonic() >= deadline:
                    raise TimeoutError
                writer.write(data)
    if before != stamps():
        raise ValueError("map changed while reading")


def _map_stamp(db_path, folder):
    with closing(sqlite3.connect(db_path.as_uri() + "?mode=ro", uri=True)) as db:
        meta = dict(db.execute("SELECT key, value FROM meta WHERE key IN ('root', 'last_build')"))
    built = float(meta["last_build"])
    if meta["root"] != str(folder) or not math.isfinite(built) or built <= 0:
        raise ValueError("map metadata unavailable for this folder")
    return built, datetime.fromtimestamp(built).astimezone().strftime("%Y-%m-%d %H:%M:%S %Z")


def _impact(executable, db, folder, name, deadline):
    remaining = deadline - time.monotonic()
    if remaining <= 0:
        raise TimeoutError
    with tempfile.TemporaryFile(dir=db.parent) as output, subprocess.Popen(
            [executable, "--db", str(db), "impact", "--depth", "3", "--", name],
            cwd=folder, stdin=subprocess.DEVNULL, stdout=output, stderr=subprocess.DEVNULL,
            start_new_session=True) as process:
        try:
            status = process.wait(timeout=remaining)
        except subprocess.TimeoutExpired:
            try:
                os.killpg(process.pid, signal.SIGKILL)
            except ProcessLookupError:
                pass
            raise TimeoutError from None
        if status != 0:
            return []
        output.seek(0)
        return _parse_impact(output.read(256 * 1024).decode("utf-8", errors="replace"), name)


def _parse_impact(output, name):
    lines = output.splitlines()
    path = name.split("::", 1)[0]
    header = rf"IMPACT of {re.escape(name)} \([^,]+, {re.escape(path)}:[1-9][0-9]*\)"
    if not lines or not re.fullmatch(header, lines[0]):
        return []
    depth = 0
    leads = {}
    for line in lines[1:]:
        if section := _DEPTH.fullmatch(line):
            depth = int(section[1])
        elif depth and (edge := _EDGE.fullmatch(line)):
            owner, symbol, relation, path, number = edge.groups()
            if owner != path or not _relative(path):
                continue
            test = (any(part in ("test", "tests", "spec", "specs", "__tests__") for part in Path(path).parts[:-1])
                    or _TEST_NAMES.search(Path(path).name) or symbol.rsplit(".", 1)[-1].startswith("test_"))
            if relation == "exercises" or relation == "calls" and test:
                leads[path, number] = "Test"
            elif relation == "calls" and depth == 1:
                leads.setdefault((path, number), "Caller")
        elif line and not line.startswith(" "):
            depth = 0
    # Retain a test lead when callers alone would fill the list.
    located = [(kind, f"{chat_evidence.path_label(path)}:{line}") for (path, line), kind in leads.items()]
    callers = [lead for lead in located if lead[0] == "Caller"]
    tests = [lead for lead in located if lead[0] == "Test"]
    return (callers[:4] + tests)[:5] if tests else callers[:5]


def _lookup(folder, files, queries, updates, deadline):
    try:
        executable = shutil.which("engram")
        if not executable:
            updates.put(("note", f"engram is not on PATH. {BUILD}"))
            return
        executable = os.path.abspath(executable)
        source = _inside(folder, ".engram/engram.db")
        if source is None or not source.is_file() or source.parent.is_symlink():
            updates.put(("note", f"No code map in this project folder. {BUILD}"))
            return
        with tempfile.TemporaryDirectory(prefix="xframe-structure-", dir=folder_snapshot.scratch_parent(folder)) as tmp:
            copy = Path(tmp) / source.name
            _copy_map(source, copy, deadline)
            built, label = _map_stamp(copy, folder)
            updates.put(("built", label))
            for row, name in files:
                path = _inside(folder, name)
                mtime = row.get("mtime_ns") or 0
                if path is not None and (info := folder_snapshot._stat(path, strict=True)) is not None:
                    mtime = max(mtime, info[1])
                if mtime > int(built * 10**9):
                    updates.put(("older", name))
            for name in queries:
                try:
                    leads = _impact(executable, copy, folder, name, deadline)
                except TimeoutError:
                    raise
                except OSError:
                    leads = []
                updates.put((name, leads))
    except TimeoutError:
        updates.put(("late", True))
    except (OSError, KeyError, OverflowError, RuntimeError, ValueError, sqlite3.Error, folder_snapshot.FolderLook):
        updates.put(("note", f"The code map could not be read. {BUILD}"))
    finally:
        updates.put(("done", None))


def _map_details(folder, files, queries):
    if folder is None:
        return {"note": f"The project folder is unavailable. {BUILD}"}, set()
    deadline = time.monotonic() + LOOK_SECONDS
    updates, results, older = Queue(), {}, set()
    worker = _MAP_WORKERS.submit(_lookup, folder, files, queries, updates, deadline)
    while True:
        try:
            key, data = updates.get(timeout=max(0, deadline - time.monotonic()))
        except Empty:
            results["late"] = True
            worker.cancel()
            break
        if key == "done":
            break
        if key == "older":
            older.add(data)
        else:
            results[key] = data
    return results, older


def details(book, folder):
    """Return ordinary evidence sections. Call from a worker when using a screen."""
    if book is None:
        return [("Reply structure", []), ("xframe has no saved evidence for this reply.", [])]
    if saved := book.get("folder"):
        folder = Path(saved)
    elif folder is not None:
        folder = Path(folder)
    files = [(row, reply_pack.file_name(row)) for row in book["files"] if _source_file(row)]
    queries = dict.fromkeys(f"{name}::{symbol}" for row, name in files if _relative(name)
                            and ("project" not in row or row["project"] is not None)
                            for kind, symbol in row.get("symbols", ()) if kind == "function")
    results, older = _map_details(folder, files, queries)
    sections = [("Reply structure", [])]
    note = results.get("note", "")
    if note:
        sections.append((note, []))
    if built := results.get("built"):
        sections.append((f"Map built {built}.", []))
        sections.append((LEADS, []))
    if results.get("late") and (not built or not queries):
        sections.append((TIMEOUT, []))
    for row, name in files:
        items = [("", _timing(row, book["commands"]))]
        if name in older:
            items.append(("", "the map is older than this file"))
        symbols = row.get("symbols", ())
        if not symbols or row.get("symbols_partial"):
            items.append(("", "which part changed is not known"))
        for kind, symbol in symbols:
            items.append((kind.capitalize(), chat_evidence.path_label(symbol)))
            query = f"{name}::{symbol}"
            if built and kind == "function":
                if leads := results.get(query):
                    items.extend(leads)
                else:
                    missing = TIMEOUT if results.get("late") and query in queries and query not in results else NO_LEADS
                    items.append(("", missing))
        sections.append((chat_evidence.path_label(name), items))
    if not files:
        sections.append(("No changed source files were recorded for this reply.", []))
    sections.extend((redact.terminal(line), []) for line in book.get("notes", ())
                    if line == history.OVERLAP_NOTE)
    return sections
