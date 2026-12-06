"""Saved reply facts formatted for review and catch-up packs."""

import os
from pathlib import Path
import stat
import time

import chat_evidence
import folder_snapshot
import history
import redact
import reply_places
from textsafe import clean

CHANGE_LIMIT = 8_000
OUTPUT_LIMIT = 1_200
OUTPUT_LINES = 12
FILE_READ_LIMIT = 1 << 20
GIT_SECONDS = 2

DIFF_NOTE = ("A diff against the last commit can include earlier uncommitted changes. "
             "Diffs and untracked content are read from the folder when this pack is built.")


def owner_words(asked):
    owner = asked.get("text", "")
    if asked.get("relay"):
        # Older attachments may only have the assembled prompt in history.
        owner = asked.get("shown", owner.partition("\n\n[Reply from ")[0]
                          if "\n\n[Reply from " in owner else "")
    return owner


def failed_output(db, turn_id, book):
    commands = book.get("commands", ())
    if not any(chat_evidence._failed(row) for row in commands):
        return {}
    old_rows = None
    if any("id" not in row for row in commands):
        old_rows, _ = chat_evidence.commands(db, turn_id, {})
    failed = {row.get("id") if old_rows is None else old_rows[index]["id"]: index
              for index, row in enumerate(commands)
              if chat_evidence._failed(row) and (old_rows is None or index < len(old_rows))}
    return {failed[data["id"]]: data.get("output", "") for kind, data in history.turn_events(db, turn_id)
            if kind == "tool_end" and data.get("id") in failed}


def safe(text):
    return redact.text(clean(text, tab=None))


def bounded(text, limit, *, tail=False, max_lines=None, omitted=0):
    text = safe(text)
    lines = text.split("\n") if text else []
    if not omitted and len(text) <= limit and (max_lines is None or len(lines) <= max_lines):
        return text
    kept = []
    size = 0
    ordered = reversed(lines) if tail else iter(lines)
    for line in ordered:
        mark = f"cut here: {omitted + len(lines) - len(kept)} more lines"
        if (size + len(line) + 1 + len(mark) > limit
                or max_lines is not None and len(kept) >= max_lines):
            if not kept and (room := limit - len(mark) - 1) > 0:
                fragment = line[-room:] if tail else line[:room]
                return f"{mark}\n{fragment}" if tail else f"{fragment}\n{mark}"
            break
        kept.append(line)
        size += len(line) + 1
    mark = f"cut here: {omitted + len(lines) - len(kept)} more lines"
    if tail:
        return "\n".join([mark, *reversed(kept)])
    return "\n".join([*kept, mark])


def _git(folder, deadline, *args):
    return folder_snapshot.git_result(folder, *args,
                                      deadline=deadline, read_only=True, snapshot_seconds=GIT_SECONDS)


def _diff_excerpt(data):
    if len(data) <= FILE_READ_LIMIT:
        return bounded(data.decode("utf-8", "replace").rstrip("\n"), CHANGE_LIMIT)
    end = data.rfind(b"\n", 0, FILE_READ_LIMIT)
    if end < 0:
        return f"diff too large to include ({len(data)} bytes)"
    omitted = data.count(b"\n", end + 1) + (not data.endswith(b"\n"))
    return bounded(data[:end].decode("utf-8", "replace"), CHANGE_LIMIT, omitted=omitted)


def _untracked(path, deadline):
    def open_file(name, flags):
        return os.open(name, flags | os.O_NOFOLLOW | os.O_NONBLOCK)

    with open(path, "rb", opener=open_file) as handle:
        info = os.fstat(handle.fileno())
        if not stat.S_ISREG(info.st_mode):
            return "Untracked file content unavailable for this file type."
        if info.st_size > folder_snapshot.HASH_BYTES:
            return "Untracked file content unavailable above 50 MiB."
        data = handle.read(FILE_READ_LIMIT)
        if b"\0" in data:
            return "Untracked file content is binary."
        omitted = 0
        if len(data) == FILE_READ_LIMIT and (rest := handle.read(FILE_READ_LIMIT)):
            data = data.rpartition(b"\n")[0]
            while rest:
                if time.monotonic() >= deadline:
                    return "Untracked file content could not be read in time."
                if b"\0" in rest:
                    return "Untracked file content is binary."
                omitted += rest.count(b"\n")
                last = rest[-1:]
                rest = handle.read(FILE_READ_LIMIT)
            omitted += last != b"\n"
    heading = "Untracked content:\n"
    text = data.decode("utf-8", "replace")
    if not omitted:
        text = text.removesuffix("\n")
    return heading + bounded(text, CHANGE_LIMIT - len(heading), omitted=omitted)


def file_name(row):
    project = row.get("project")
    return f"{project}/{row['path']}" if project and project != "." else row["path"]


def _change(root, name, row, repos, deadline):
    if (any(part in ("", ".", "..") for part in name.split("/")) or "[redacted:" in name):
        return "File details unavailable."
    path = root / name
    lines = []
    try:
        parent = path.parent
        if parent.resolve() != parent:
            return "File details unavailable."
        try:
            info = path.lstat()
        except (FileNotFoundError, NotADirectoryError):
            info = None
        if info is None and row["kind"] != "removed":
            lines.append("no longer there")
        elif info is not None and row["kind"] == "removed":
            lines.append("there again now")
        elif info is not None and row.get("hash"):
            expected = folder_snapshot._stat(path, strict=True) if time.monotonic() < deadline else None
            digest = folder_snapshot.describe(path, expected=expected, deadline=deadline)[1] if expected else None
            if digest is None:
                lines.append("File details unavailable.")
            elif digest != row["hash"]:
                lines.append("changed again since the reply")
        if "project" in row and not reply_places._git_marker(root / (row.get("project") or ".")):
            return "\n".join(lines)
        folder = next((p for p in (parent, *parent.parents) if p.is_dir()), root)
        if folder not in repos:
            probe = _git(folder, deadline, "rev-parse", "--show-toplevel")
            repos[folder] = (Path(os.fsdecode(probe.stdout.removesuffix(b"\n"))) if probe.returncode == 0 else None)
        repo = repos[folder]
        if repo is None:
            return "\n".join(lines)
        git_name = path.relative_to(repo).as_posix()
        paths = ("--", f":(literal){git_name}", f":(exclude,literal){git_name}/")
        diff = _git(repo, deadline, "diff", "--no-ext-diff", "--no-textconv", "--no-renames", "--no-color",
                    "--ignore-submodules=all", "HEAD", *paths)
        lines.append(_diff_excerpt(diff.stdout) if diff.returncode == 0 else "Diff against the last commit unavailable.")
        if info is not None:
            tracked = _git(repo, deadline, "ls-files", "-z", "--cached", *paths)
            if tracked.returncode != 0:
                lines.append("File details unavailable.")
            elif os.fsencode(git_name) not in tracked.stdout.split(b"\0"):
                lines.append("Untracked file content unavailable for this file type." if not stat.S_ISREG(info.st_mode)
                             else _untracked(path, deadline))
    except (OSError, ValueError, RuntimeError, folder_snapshot.FolderLook):
        lines.append("File details unavailable.")
    return "\n".join(filter(None, dict.fromkeys(lines)))


def look_only_note(book, *, review_request=False):
    if book.get("look_only") and (changed := sum(row["kind"] != "reported" for row in book["files"])):
        count = chat_evidence._count(changed, "file")
        request = ("xframe asked the reviewer to look only." if review_request
                   else "xframe read the owner's message as a request to look only.")
        return f"{request} {count} changed during the reply."
    return ""


def folder_note(book):
    if book.get("method") == reply_places.METHOD and book["notes"]:
        return book["notes"][0]
    if book.get("files_note"):
        return f"xframe {book['files_note']}."
    return ""


def file_lines(entries):
    """Summary lines and current details for each (folder, row, exact_paths)."""
    listed, changes, repos = [], [], {}
    deadline = time.monotonic() + GIT_SECONDS
    for root, row, exact_paths in entries:
        name = file_name(row)
        label = chat_evidence.path_label(name)
        digest = f" · SHA-256 {row['hash']}" if row.get("hash") else ""
        note = f" · {row['note']}" if row.get("note") else ""
        listed.append(f"{row['kind']} {label}{digest}{note}")
        if row["kind"] != "reported":
            # Older books may have had control characters stripped from these labels.
            change = (_change(root, name, row, repos, deadline) if root is not None and exact_paths
                      else "File details unavailable.")
            if change:
                changes.append(f"{label}\n{change}")
    return listed, changes


def command_lines(index, cmd, output=""):
    code = "no exit code reported" if cmd["exit_code"] is None else f"exit {cmd['exit_code']}"
    marks = [mark for mark in ("check", "stale") if cmd.get(mark)]
    line = " · ".join([f"{index + 1}. {cmd['command']}", code, *marks])
    if output := output.rstrip("\n"):
        line += "\nSaved failure output:\n" + bounded(output, OUTPUT_LIMIT, tail=True, max_lines=OUTPUT_LINES)
    return line
