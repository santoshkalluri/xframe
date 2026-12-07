"""Bounded source comparisons for the reply evidence book."""

import private_files
import ast
from difflib import SequenceMatcher
from hashlib import sha256
import math
import os
from pathlib import Path
import re
import stat
import time

import folder_snapshot
import structure_scratch

PYTHON = {".py", ".pyi", ".pyw"}
FILE_BYTES = 64 * 1024
TOTAL_BYTES = 512 * 1024
LINE_LIMIT = 600
READ_SECONDS = .015
GIT_LINE_LIMIT = 20_000
GIT_LABEL = "changed since the last commit before this reply (can include earlier uncommitted changes)"
_HUNK = re.compile(rb"@@ -(\d+)(?:,(\d+))? \+(\d+)(?:,(\d+))? @@")


def read_source(path, expected):
    """Read the same small regular file described by the folder snapshot."""
    if (expected is None or not stat.S_ISREG(expected[4]) or expected[0] > FILE_BYTES
            or Path(path).suffix.lower() not in PYTHON):
        return None

    def open_source(name, flags):
        return os.open(name, flags | os.O_NOFOLLOW | os.O_NONBLOCK)

    try:
        with open(path, "rb", opener=open_source) as source:
            if folder_snapshot._stat_values(os.fstat(source.fileno())) != expected:
                return None
            data = source.read(FILE_BYTES + 1)
            if folder_snapshot._stat_values(os.fstat(source.fileno())) == expected and len(data) <= FILE_BYTES:
                return data
    except OSError:
        return None


def before_sources(folder, look):
    if look.get("kind") != "walk" or look.get("error") or look.get("over"):
        return {}
    deadline = time.monotonic() + READ_SECONDS
    budget = TOTAL_BYTES
    sources = {}
    for name, info in look["files"].items():
        if time.monotonic() >= deadline or budget <= 0:
            break
        if info[0] <= budget and (data := read_source(folder / name, info)) is not None:
            sources[name] = data
            budget -= len(data)
    return sources


def _line_symbols(source, size):
    lines = [None] * size

    def visit(node, prefix):
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            prefix = (*prefix, node.name)
            kind = "class" if isinstance(node, ast.ClassDef) else "function"
            first = min((d.lineno for d in node.decorator_list), default=node.lineno)
            lines[first - 1:node.end_lineno] = [(kind, ".".join(prefix))] * (node.end_lineno - first + 1)
        for child in ast.iter_child_nodes(node):
            visit(child, prefix)

    visit(ast.parse(source), ())
    return lines


def _changed_parts(before, after, old, new, changes):
    try:
        old_symbols, new_symbols = _line_symbols(before, len(old)), _line_symbols(after, len(new))
    except (SyntaxError, UnicodeError, ValueError, RecursionError):
        return {}
    changed = {}
    for old_start, old_end, new_start, new_end in changes:
        for lines, symbols, start, end in ((old, old_symbols, old_start, old_end),
                                           (new, new_symbols, new_start, new_end)):
            for index in range(start, end):
                if lines[index].strip():
                    changed[symbols[index]] = None
    return {"symbols": [list(symbol) for symbol in changed if symbol is not None],
            "symbols_partial": None in changed}


def changed_parts(before, after):
    """Use the innermost definition on each changed line, with no source text saved."""
    old, new = before.splitlines(keepends=True), after.splitlines(keepends=True)
    if max(len(old), len(new)) > LINE_LIMIT or old == new:
        return {}
    changes = (change[1:] for change in SequenceMatcher(None, old, new).get_opcodes() if change[0] != "equal")
    return _changed_parts(before, after, old, new, changes)


def _git_lines(data):
    # Git and Python both use LF after normalizing Python's universal newlines.
    lines = data.split(b"\n")
    if not lines[-1]:
        lines.pop()
    return lines


def _hunks(diff):
    for line in diff.splitlines():
        if match := _HUNK.match(line):
            old, old_count, new, new_count = (int(value) if value is not None else 1 for value in match.groups())
            yield max(0, old - 1), old + old_count - 1, max(0, new - 1), new + new_count - 1


def _matching_source(path, expected_hash, deadline):
    def open_source(name, flags):
        return os.open(name, flags | os.O_NOFOLLOW | os.O_NONBLOCK)

    with open(path, "rb", opener=open_source) as source:
        info = os.fstat(source.fileno())
        if not stat.S_ISREG(info.st_mode) or info.st_size > folder_snapshot.HASH_BYTES:
            return None, "The file could not be read for comparison."
        digest = sha256()
        data = bytearray()
        while chunk := source.read(1 << 20):
            if time.monotonic() >= deadline or len(data) + len(chunk) > folder_snapshot.HASH_BYTES:
                return None, "The file could not be read for comparison."
            data.extend(chunk)
            digest.update(chunk)
        if digest.hexdigest() != expected_hash:
            return None, "The file changed again after this reply."
        if folder_snapshot._stat_values(info) != folder_snapshot._stat(path, strict=True):
            return None, "The file changed while xframe was reading it."
        return bytes(data), ""


def git_root(path):
    return next((parent for parent in path.parents if (parent / ".git").exists()), None)


def saved_status(path, row, info, deadline):
    """Add the file status alongside names saved by the small-folder comparison."""
    if row["kind"] == "removed":
        return ["The file was removed in this reply."]
    notes = []
    if row["kind"] == "new":
        notes.append("The file was new in this reply.")
    if info is None:
        notes.append("The file is no longer there.")
    elif (row.get("hash") and info[1:3] != (row.get("mtime_ns"), row.get("ctime_ns"))
            and time.monotonic() < deadline):
        try:
            _, note = _matching_source(path, row["hash"], deadline)
            if note:
                notes.append(note)
        except OSError:
            notes.append("The file could not be read for comparison.")
    if git_root(path) is None:
        notes.append("The file is not in a Git repository.")
    return notes


def git_parts(path, row, started, chat_folder, deadline, commits):
    """Compare the saved file bytes with a committed version using read-only Git commands."""
    if row["kind"] == "removed":
        return {}, "The file was removed in this reply."
    if row["kind"] == "new":
        return {}, "The file was new in this reply."
    repo = git_root(path)
    if repo is None:
        return {}, "The file is not in a Git repository."
    if not row.get("hash"):
        return {}, "The reply has no saved hash for this file."
    if started is None:
        return {}, "The reply's start time is unavailable."

    def git(folder, *args):
        return folder_snapshot.git_result(folder, *args, deadline=deadline, isolated=True)

    try:
        after, note = _matching_source(path, row["hash"], deadline)
        if after is None:
            return {}, note
        if repo not in commits:
            # Git's cutoffs are inclusive and have whole-second precision.
            cutoff = math.ceil(started) - 1
            log = git(repo, "log", "-1", "--format=%H", f"--before=@{cutoff}", "HEAD")
            commits[repo] = log.stdout.decode("ascii").strip() if log.returncode == 0 else ""
        if not (commit := commits[repo]):
            return {}, "There is no Git commit available from before this reply."
        name = path.relative_to(repo).as_posix()
        blob = f"{commit}:{name}"
        size = git(repo, "cat-file", "-s", blob)
        if size.returncode:
            return {}, "The file was new since the last commit before this reply."
        if path.suffix.lower() not in PYTHON:
            return {}, "xframe only compares Python definitions."
        if int(size.stdout) > folder_snapshot.HASH_BYTES:
            return {}, "The committed file is too large to compare."
        old_blob = git(repo, "cat-file", "blob", blob)
        if old_blob.returncode:
            return {}, "The committed file could not be read."
        before = old_blob.stdout
        before, after = (data.replace(b"\r\n", b"\n").replace(b"\r", b"\n") for data in (before, after))
        if any(data.count(b"\n") + bool(data and not data.endswith(b"\n")) > GIT_LINE_LIMIT
               for data in (before, after)):
            return {}, "The file is over 20,000 lines."
        if before == after:
            return {}, "The file matches the last commit before this reply."
        with structure_scratch.directory(folder_snapshot.scratch_parent(chat_folder, repo)) as scratch:
            scratch = Path(scratch)
            private_files.write_bytes(scratch / "before", before)
            private_files.write_bytes(scratch / "after", after)
            diff = git(scratch, "diff", "--no-index", "--no-ext-diff", "--no-textconv", "--no-color",
                       "--no-indent-heuristic", "--diff-algorithm=myers", "--text", "--unified=0", "--",
                       "before", "after")
        if diff.returncode not in (0, 1):
            return {}, "Git could not compare this file."
        return _changed_parts(before, after, _git_lines(before), _git_lines(after), _hunks(diff.stdout)), GIT_LABEL
    except FileNotFoundError:
        return {}, "The file is no longer there."
    except (OSError, ValueError, OverflowError, folder_snapshot.FolderLook):
        return {}, "Git could not compare this file."
