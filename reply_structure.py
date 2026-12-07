"""The on-demand structure view for one saved reply."""

from contextlib import closing
from datetime import datetime
import math
import os
from pathlib import Path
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
import reply_places
import structure_symbols

HELP = ("Show changed code and check timing. Map leads can be out of date. "
        "They give no proof that tests passed.")
BUILD = "Run engram build . in the project folder to make a map."
LEADS = "Leads from the code map may be incomplete or out of date."
NO_LEADS = "the map gave no leads"
TIMEOUT = "the map did not answer in time"
LOOK_SECONDS = 1.65
MAP_BYTES = 64_000_000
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


def _map_files(folder):
    source = folder / ".engram" / "engram.db"
    if source.parent.is_symlink():
        raise ValueError("map directory unavailable")
    paths = (source, source.with_name(source.name + "-wal"), source.with_name(source.name + "-journal"))
    files = tuple((path, folder_snapshot._stat(path, strict=True)) for path in paths)
    if files[0][1] is None or any(info is not None and not stat.S_ISREG(info[4]) for _, info in files):
        raise ValueError("map file unavailable")
    return files


def _check_time(deadline, cancelled):
    if time.monotonic() >= deadline or (cancelled is not None and cancelled.is_set()):
        raise TimeoutError


def _copy_map(folder, target, files, deadline, cancelled):
    """Copy only the bytes reserved at preflight, even if a live file grows."""
    def open_map(name, flags):
        return os.open(name, flags | os.O_NOFOLLOW | os.O_NONBLOCK)

    if files != _map_files(folder):
        raise ValueError("map changed before copying")
    for path, stamp in files:
        if stamp is None:
            continue
        _check_time(deadline, cancelled)
        with open(path, "rb", opener=open_map) as reader:
            if folder_snapshot._stat_values(os.fstat(reader.fileno())) != stamp:
                raise ValueError("map changed while opening")
            remaining = stamp[0]
            with (target.parent / path.name).open("wb") as writer:
                while remaining:
                    _check_time(deadline, cancelled)
                    data = reader.read(min(remaining, 1 << 20))
                    if not data:
                        raise ValueError("map changed while reading")
                    writer.write(data)
                    remaining -= len(data)
    if files != _map_files(folder):
        raise ValueError("map changed while reading")


def _map_stamp(db_path, folder):
    with closing(sqlite3.connect(db_path.as_uri() + "?mode=ro", uri=True)) as db:
        meta = dict(db.execute("SELECT key, value FROM meta WHERE key IN ('root', 'last_build')"))
    built = float(meta["last_build"])
    if meta["root"] != str(folder) or not math.isfinite(built) or built <= 0:
        raise ValueError("map metadata unavailable for this folder")
    return built, datetime.fromtimestamp(built).astimezone().strftime("%Y-%m-%d %H:%M:%S %Z")


def _impact(executable, db, folder, name, deadline, cancelled):
    _check_time(deadline, cancelled)
    with tempfile.TemporaryFile(dir=db.parent) as output, subprocess.Popen(
            [executable, "--db", str(db), "impact", "--depth", "3", "--", name],
            cwd=folder, stdin=subprocess.DEVNULL, stdout=output, stderr=subprocess.DEVNULL,
            start_new_session=True) as process:
        try:
            while True:
                _check_time(deadline, cancelled)
                try:
                    status = process.wait(timeout=min(.04, max(0, deadline - time.monotonic())))
                    break
                except subprocess.TimeoutExpired:
                    continue
        finally:
            if process.poll() is None:
                try:
                    os.killpg(process.pid, signal.SIGKILL)
                except ProcessLookupError:
                    pass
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


def _nearest_map(folder, directory):
    while directory.is_relative_to(folder):
        map_dir = directory / ".engram"
        if map_dir.is_symlink() or folder_snapshot._stat(map_dir / "engram.db", strict=True) is not None:
            return directory
        if directory == folder:
            break
        directory = directory.parent


def _groups(book, folder):
    groups = {}
    for row in book["files"]:
        if not _source_file(row):
            continue
        name = reply_pack.file_name(row)
        path = None
        project = row.get("project", ".")
        try:
            if folder is not None and project is not None and _relative(row["path"]):
                base = folder if project == "." else _inside(folder, project)
                if base is not None:
                    path = _inside(base, row["path"])
                    if path is not None:
                        path = path.parent.resolve() / path.name
        except (OSError, RuntimeError, ValueError):
            path = None
        nearest = _nearest_map(folder, path.parent) if path is not None else None
        if nearest is not None:
            name = path.relative_to(nearest).as_posix()
        groups.setdefault(nearest, []).append((row, name, path))
    return groups


def _size(count):
    return f"{count / 10**9:.1f} GB" if count >= 10**9 else f"{count / 10**6:.0f} MB"


def _folder_label(folder, chat_folder):
    return chat_evidence.path_label(reply_places.label(folder.relative_to(chat_folder).as_posix()))


def _map_plan(groups, chat_folder):
    plans = {}
    remaining = MAP_BYTES
    for folder in groups:
        if folder is None:
            continue
        try:
            files = _map_files(folder)
        except (OSError, ValueError):
            plans[folder] = (None, f"The code map could not be read. {BUILD}")
            continue
        size = sum(info[0] for _, info in files if info is not None)
        if size > remaining:
            label = "this chat's folder" if folder == chat_folder else _folder_label(folder, chat_folder)
            plans[folder] = (None, f"The code map in {label} is too large for xframe to read ({_size(size)}).")
            continue
        plans[folder] = (files, "")
        remaining -= size
    return plans


def _lookup(folder, chat_folder, map_files, queries, deadline, cancelled):
    results = {}
    label, built = "", None
    try:
        _check_time(deadline, cancelled)
        executable = shutil.which("engram")
        if not executable:
            return results, "", None, f"engram is not on PATH. {BUILD}"
        executable = os.path.abspath(executable)
        with tempfile.TemporaryDirectory(prefix="xframe-structure-", dir=folder_snapshot.scratch_parent(
                chat_folder)) as tmp:
            copy = Path(tmp) / "engram.db"
            _copy_map(folder, copy, map_files, deadline, cancelled)
            built, label = _map_stamp(copy, folder)
            for name in queries:
                try:
                    results[name] = _impact(executable, copy, folder, name, deadline, cancelled)
                except TimeoutError:
                    raise
                except OSError:
                    results[name] = []
        return results, label, built, ""
    except TimeoutError:
        return results, label, built, TIMEOUT
    except (OSError, KeyError, OverflowError, RuntimeError, ValueError, sqlite3.Error, folder_snapshot.FolderLook):
        return results, "", None, f"The code map could not be read. {BUILD}"


def _file_sections(files, commands, parts, results, built, late):
    for row, name, path in files:
        items = [("", _timing(row, commands))]
        if built is not None:
            info = folder_snapshot._stat(path, strict=True)
            mtime = max(row.get("mtime_ns") or 0, info[1] if info else 0)
            if mtime > int(built * 10**9):
                items.append(("", "the map is older than this file"))
        symbols, note = parts[id(row)]
        if note:
            items.append(("", note))
        if not symbols.get("symbols") or symbols.get("symbols_partial"):
            items.append(("", "which part changed is not known"))
        for kind, symbol in symbols.get("symbols", ()):
            items.append((kind.capitalize(), chat_evidence.path_label(symbol)))
            if built is not None and kind == "function":
                query = f"{name}::{symbol}"
                if leads := results.get(query):
                    items.extend(leads)
                else:
                    items.append(("", TIMEOUT if late and query not in results else NO_LEADS))
        yield chat_evidence.path_label(name), items


def details(book, folder, *, started=None, cancelled=None):
    """Return ordinary evidence sections. Call from a worker when using a screen."""
    deadline = time.monotonic() + LOOK_SECONDS
    sections = [("Reply structure", [])]
    if book is None:
        return sections + [("xframe has no saved evidence for this reply.", [])]
    folder = book.get("folder") or folder
    try:
        folder = Path(folder).resolve() if folder is not None else None
    except (OSError, RuntimeError, ValueError):
        folder = None
    groups = _groups(book, folder)
    plans = _map_plan(groups, folder)

    commits, parts = {}, {}
    for files in groups.values():
        for row, _, path in files:
            if ("symbols" in row or "symbols_partial" in row or path is None
                    or time.monotonic() >= deadline or (cancelled is not None and cancelled.is_set())):
                parts[id(row)] = row, ""
            else:
                parts[id(row)] = structure_symbols.git_parts(path, row, started, folder, deadline, commits)

    for map_folder, files in groups.items():
        results, built, late = {}, None, False
        if map_folder is None:
            note = (f"No code map in this project folder. {BUILD}" if folder is not None
                    else f"The project folder is unavailable. {BUILD}")
            sections.append((note, []))
        else:
            map_files, note = plans[map_folder]
            label = _folder_label(map_folder, folder)
            stamp = ""
            if map_files is not None:
                queries = dict.fromkeys(f"{name}::{symbol}" for row, name, _ in files if _relative(name)
                                        for kind, symbol in parts[id(row)][0].get("symbols", ())
                                        if kind == "function")
                results, stamp, built, note = _lookup(map_folder, folder, map_files, queries, deadline, cancelled)
                late = note == TIMEOUT
            if stamp:
                sections.append((f"Map in {label} · Map built {stamp}.", []))
                sections.append((LEADS, []))
            elif not note.startswith("The code map in "):
                sections.append((f"Map in {label}", []))
            if note and not (late and stamp and queries):
                sections.append((note, []))
        sections.extend(_file_sections(files, book["commands"], parts, results, built, late))
    if not groups:
        sections.append(("No changed source files were recorded for this reply.", []))
    sections.extend((redact.terminal(line), []) for line in book.get("notes", ())
                    if line == history.OVERLAP_NOTE)
    return sections


def for_reply(db, turn_id, folder, *, cancelled=None):
    book = history.reply_evidence(db, turn_id)
    started = db.execute("SELECT started FROM turns WHERE id=?", (turn_id,)).fetchone()
    return details(book, folder, started=started[0] if started else None, cancelled=cancelled)
