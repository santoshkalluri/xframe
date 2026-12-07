"""The on-demand structure view for one saved reply."""

from contextlib import closing
from datetime import datetime
from hashlib import sha256
import private_files
import math
import os
from pathlib import Path
import re
import shlex
import shutil
import signal
import sqlite3
import stat
import subprocess
import time

import chat_evidence
import folder_snapshot
import history
import redact
import reply_pack
import reply_places
import structure_scratch
import structure_symbols
import structure_timing

BUILD = "Run engram build . in the project folder to make a map."
LEADS = "Leads from the code map may be incomplete or out of date."
PROOF = "They give no proof that tests passed."
HELP = f"Show changed code and check timing. {LEADS} {PROOF}"
STOPPED = "The newest turn was stopped; this is the reply before it."
NO_LEADS = "the map gave no leads"
FAILED = "the map lookup failed"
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
    names = (Path(row["path"]), Path(row.get("renamed_from", "")))
    return row["kind"] != "reported" and any(path.suffix.lower() in _EXTENSIONS or path.name in _SOURCE_NAMES
                                             for path in names)


def _relative(name):
    path = Path(name)
    return bool(name and not path.is_absolute() and all(part not in ("", ".", "..") for part in name.split("/"))
                and redact.text(name) == name)


def _inside(folder, name):
    if _relative(name):
        path = folder / name
        if path.resolve().is_relative_to(folder):
            return path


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
            with private_files.open_file(target.parent / path.name, "wb") as writer:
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
    args = [executable, "--db", str(db), "impact", "--depth", "3", "--", name]
    with private_files.temporary_file(dir=db.parent) as output, subprocess.Popen(
            structure_scratch.map_command(args),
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
            return None
        output.seek(0)
        data = output.read(256 * 1024 + 1)
        return _parse_impact(data.decode("utf-8"), name) if len(data) <= 256 * 1024 else None


def _parse_impact(output, name):
    lines = output.splitlines()
    path = name.split("::", 1)[0]
    header = rf"IMPACT of {re.escape(name)} \([^,]+, {re.escape(path)}:[1-9][0-9]*\)"
    if len(lines) == 1 and lines[0].lower().startswith("no symbol is named exactly"):
        return {}
    if not lines or not re.fullmatch(header, lines[0]):
        return None
    depth = 0
    leads = {}
    for line in lines[1:]:
        if section := _DEPTH.fullmatch(line):
            depth = int(section[1])
        elif depth and (edge := _EDGE.fullmatch(line)):
            owner, symbol, relation, path, number = edge.groups()
            if len(number) > 12:
                return None
            number = int(number)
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
    return leads


def _line_count(folder, name, deadline, cancelled):
    def open_source(path, flags):
        return os.open(path, flags | os.O_NOFOLLOW | os.O_NONBLOCK)

    try:
        if not (path := _inside(folder, name)):
            return None
        with open(path, "rb", opener=open_source) as file:
            info = os.fstat(file.fileno())
            if not stat.S_ISREG(info.st_mode) or info.st_size > folder_snapshot.HASH_BYTES:
                return None
            lines, last, remaining = 0, b"", info.st_size
            while remaining:
                _check_time(deadline, cancelled)
                block = file.read(min(remaining, 1 << 16))
                if not block:
                    return None
                lines += block.count(b"\n") + block.count(b"\r") - block.count(b"\r\n")
                if last == b"\r" and block.startswith(b"\n"):
                    lines -= 1
                last = block[-1:]
                remaining -= len(block)
            if folder_snapshot._stat_values(os.fstat(file.fileno())) == folder_snapshot._stat(path, strict=True):
                return lines + bool(last and last not in (b"\n", b"\r"))
    except TimeoutError:
        raise
    except (OSError, RuntimeError, ValueError):
        return None


def _located_leads(leads, folder, lengths, past_end, deadline, cancelled):
    if leads is None:
        return None
    callers, tests = [], []
    for (name, line), kind in leads.items():
        if name not in lengths:
            lengths[name] = _line_count(folder, name, deadline, cancelled)
        if lengths[name] is None:
            continue
        if line > lengths[name]:
            past_end.add((folder / name, line))
        else:
            (tests if kind == "Test" else callers).append((kind, f"{chat_evidence.path_label(name)}:{line}"))
    return (callers[:4] + tests)[:5] if tests else callers[:5]


def _nearest_map(folder, directory):
    while directory.is_relative_to(folder):
        map_dir = directory / ".engram"
        if map_dir.is_symlink() or folder_snapshot._stat(map_dir / "engram.db", strict=True) is not None:
            return directory
        if directory == folder:
            break
        directory = directory.parent


def _move_paths(step, folder):
    if step.state != "ok" or not step.end:
        return
    if len(step.paths) == 2:
        (old, old_kind), (new, new_kind) = step.paths
        old, new = (os.path.relpath(folder / name, folder) for name in (old, new))
        # Codex lists the original path alone in the summary of a single move.
        if (old_kind, new_kind) == ("removed", "new") and step.summary == old:
            return old, new, False
    if not step.shell or not step.start:
        return
    entered, command = reply_places._leading_cd(step.shell)
    base = folder / step.cwd if step.cwd else folder
    if entered:
        base = reply_places._from_working_folder(base, entered)
    try:
        words = shlex.split(command)
    except ValueError:
        return
    if words[:2] == ["git", "mv"]:
        words = words[1:]
    if words[:2] == ["mv", "--"]:
        words = [words[0], *words[2:]]
    if (base is not None and len(words) == 3 and words[0] == "mv"
            and all(word and not word.startswith("-") for word in words[1:])):
        old, new = (os.path.relpath(base / word, folder) for word in words[1:])
        return old, new, True


def _rename_rows(rows, folder, steps, book, deadline):
    removed = {reply_pack.file_name(row): row for row in rows if row["kind"] == "removed"}
    added = {reply_pack.file_name(row): row for row in rows if row["kind"] == "new"}
    if not removed or not added or folder is None:
        return rows
    moves, destinations = {}, {}
    for step in steps.values():
        if not (pair := _move_paths(step, folder)):
            continue
        old, new, shell = pair
        if old in removed and new in added:
            if new in destinations:
                moves.pop(destinations[new], None)
            destinations[new] = old
            changed = added[new].get("ctime_ns")
            moves[old] = new, bool(shell and changed and step.start[1] <= changed <= step.end[1])

    # A starting Git blob can also identify an unchanged rename without a saved mv command.
    commits = {entry["path"]: entry["commit"] for entry in book.get("start_commits", ())}
    if book.get("start_commit"):
        commits["."] = book["start_commit"]
    candidates, matches = {}, {}
    for name, row in added.items():
        if name not in destinations and row.get("hash"):
            candidates.setdefault(row["hash"], []).append(name)
    for old in removed:
        if not candidates or time.monotonic() >= deadline:
            break
        if old in moves:
            continue
        try:
            if not (path := _inside(folder, old)) or not (repo := structure_symbols.git_root(path)):
                continue
            commit = commits.get(repo.relative_to(folder).as_posix(), "")
            if not re.fullmatch(r"[a-f0-9]{40,64}", commit):
                continue
            blob = f"{commit}:{path.relative_to(repo).as_posix()}"

            def git(*args):
                return folder_snapshot.git_result(repo, *args, deadline=deadline, isolated=True)

            size = git("cat-file", "-s", blob)
            if size.returncode or int(size.stdout) > folder_snapshot.HASH_BYTES:
                continue
            content = git("cat-file", "blob", blob)
            if content.returncode:
                continue
            digest = sha256(content.stdout).hexdigest()
            if digest in candidates:
                matches.setdefault(digest, []).append(old)
        except (OSError, ValueError, RuntimeError, folder_snapshot.FolderLook):
            continue
    for digest, olds in matches.items():
        if len(olds) == len(candidates[digest]) == 1:
            moves[olds[0]] = candidates[digest][0], True
    renamed = {new: (old, unchanged) for old, (new, unchanged) in moves.items()}
    return [dict(row, kind="renamed", renamed_from=renamed[name][0], rename_only=renamed[name][1])
            if name in renamed else row for row in rows
            if (name := reply_pack.file_name(row)) not in moves]


def _groups(rows, folder):
    groups = {}
    for row in rows:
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


def _lookup(folder, scratch, map_files, queries, past_end, deadline, cancelled):
    results = {}
    lengths = {}
    label, built = "", None
    try:
        _check_time(deadline, cancelled)
        executable = shutil.which("engram")
        if not executable:
            return results, "", None, f"engram is not on PATH. {BUILD}"
        executable = os.path.abspath(executable)
        with structure_scratch.directory(scratch) as tmp:
            copy = Path(tmp) / "engram.db"
            _copy_map(folder, copy, map_files, deadline, cancelled)
            built, label = _map_stamp(copy, folder)
            for name in queries:
                try:
                    answer = _impact(executable, copy, folder, name, deadline, cancelled)
                    results[name] = _located_leads(answer, folder, lengths, past_end, deadline, cancelled)
                except TimeoutError:
                    raise
                except (OSError, UnicodeError):
                    results[name] = None
        return results, label, built, ""
    except TimeoutError:
        return results, label, built, TIMEOUT
    except (OSError, KeyError, OverflowError, RuntimeError, ValueError, sqlite3.Error, folder_snapshot.FolderLook):
        return results, "", None, f"The code map could not be read. {BUILD}"


def _file_sections(files, commands, steps, write_steps, removals, parts, results, built, late):
    for row, name, path in files:
        symbols, notes = parts[id(row)]
        info = folder_snapshot._stat(path, strict=True) if path is not None else None
        removed = row["kind"] == "removed"
        changed = None if removed else max(row.get("ctime_ns") or 0, info[2] if info else 0) or None
        items = [("", structure_timing.line(path, changed, commands, steps, write_steps,
                                            removals.get(path) if removed else None))]
        if built is not None:
            mtime = max(row.get("mtime_ns") or 0, info[1] if info else 0)
            if mtime > int(built * 10**9):
                items.append(("", "the map is older than this file"))
        items.extend(("", note) for note in notes)
        if not row.get("rename_only") and (not symbols.get("symbols") or symbols.get("symbols_partial")):
            items.append(("", "which part changed is not known"))
        for kind, symbol in symbols.get("symbols", ()):
            items.append((kind.capitalize(), chat_evidence.path_label(symbol)))
            if built is not None and kind == "function":
                query = f"{name}::{symbol}"
                if leads := results.get(query):
                    items.extend(leads)
                elif query in results and results[query] is None:
                    items.append(("", FAILED))
                else:
                    items.append(("", TIMEOUT if late and query not in results else NO_LEADS))
        label = chat_evidence.path_label(name)
        if old := row.get("renamed_from"):
            label = f"{chat_evidence.path_label(old)} -> {chat_evidence.path_label(reply_pack.file_name(row))}"
        yield label, items


def details(book, folder, *, started=None, steps=None, stopped=False, cancelled=None):
    """Return ordinary evidence sections. Call from a worker when using a screen."""
    deadline = time.monotonic() + LOOK_SECONDS
    sections = [("Reply structure", [])]
    warnings = [(LEADS, []), (PROOF, [])]
    if stopped:
        sections.append((STOPPED, []))
    folder = (book or {}).get("folder") or folder
    try:
        folder = Path(folder).resolve() if folder is not None else None
    except (OSError, RuntimeError, ValueError):
        folder = None
    scratch = None
    try:
        scratch = folder_snapshot.scratch_parent(*(folder,) if folder is not None else ())
        structure_scratch.clean(scratch, deadline)
    except folder_snapshot.FolderLook:
        pass
    if book is None:
        return sections + [("xframe has no saved evidence for this reply.", []), *warnings]
    steps = steps or {}
    commands = tuple(structure_timing.checks(book["commands"]))
    write_steps = tuple(structure_timing.write_steps(steps)) if commands else ()
    groups = _groups(_rename_rows(book["files"], folder, steps, book, deadline), folder)
    removals = (structure_timing.removals(steps, folder)
                if folder is not None and commands and any(row["kind"] == "removed" for row in book["files"])
                else {})
    plans = _map_plan(groups, folder)

    commits, parts, past_end = {}, {}, set()
    for files in groups.values():
        for row, _, path in files:
            if path is None or time.monotonic() >= deadline or (cancelled is not None and cancelled.is_set()):
                parts[id(row)] = row, []
            elif row.get("rename_only") or "symbols" in row or "symbols_partial" in row:
                symbols = {} if row.get("rename_only") else row
                info = folder_snapshot._stat(path, strict=True)
                parts[id(row)] = symbols, structure_symbols.saved_status(path, row, info, deadline)
            else:
                symbols, note = structure_symbols.git_parts(path, row, started, folder, deadline, commits)
                parts[id(row)] = symbols, [note] if note else []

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
            if map_files is not None and scratch is None:
                note = f"The code map could not be read. {BUILD}"
            elif map_files is not None:
                queries = dict.fromkeys(f"{name}::{symbol}" for row, name, _ in files if _relative(name)
                                        for kind, symbol in parts[id(row)][0].get("symbols", ())
                                        if kind == "function")
                results, stamp, built, note = _lookup(map_folder, scratch, map_files, queries, past_end,
                                                      deadline, cancelled)
                late = note == TIMEOUT
            if stamp:
                sections.append((f"Map in {label} · Map built {stamp}.", []))
            elif not note.startswith("The code map in "):
                sections.append((f"Map in {label}", []))
            if note and not (late and stamp and queries):
                sections.append((note, []))
        sections.extend(_file_sections(files, commands, steps, write_steps, removals, parts, results, built, late))
    if not groups:
        sections.append(("No changed source files were recorded for this reply.", []))
    sections.extend((redact.terminal(line), []) for line in book.get("notes", ())
                    if line == history.OVERLAP_NOTE)
    if past_end:
        count = len(past_end)
        sections.append((f"{count} {'lead' if count == 1 else 'leads'} pointed past the end of the file: "
                         "the map is out of date", []))
    return sections + warnings


def for_reply(db, turn_id, folder, *, cancelled=None):
    book = history.reply_evidence(db, turn_id)
    turn = db.execute("""
        SELECT t.started, COALESCE(t.conversation,
            (SELECT s.conversation FROM agent_sessions s WHERE s.native_id=t.native_id)), t.native_id
        FROM turns t WHERE t.id=?
        """, (turn_id,)).fetchone()
    started, stopped = None, False
    if turn:
        started, conversation, native_id = turn
        newest = history.evidence_replies(db, conversation, 1, native_id=native_id, finished_only=False)
        if newest and newest[0]["outcome"] == "interrupted":
            finished = history.evidence_replies(db, conversation, 1, native_id=native_id)
            stopped = bool(finished and finished[0]["id"] == turn_id)
    return details(book, folder, started=started, steps=structure_timing.observed_steps(db, turn_id),
                   stopped=stopped, cancelled=cancelled)
