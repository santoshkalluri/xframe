"""Build a manual review from the ordinary chat's saved observations."""

from dataclasses import dataclass
import json
import os
from pathlib import Path
import stat
import time

import agents
import chat_evidence
import folder_snapshot
import history
import redact
import reply_places
import sessions
from textsafe import clean, one_line, path_from_key

PACK_LIMIT = 60_000
OWNER_LIMIT = 8_000
CLAIM_LIMIT = 10_000
COMMANDS_LIMIT = 12_000
FILES_LIMIT = PACK_LIMIT - OWNER_LIMIT - CLAIM_LIMIT - COMMANDS_LIMIT - 2_000
CHANGE_LIMIT = 8_000
OUTPUT_LIMIT = 1_200
OUTPUT_LINES = 12
FILE_READ_LIMIT = 1 << 20
GIT_SECONDS = 2

VERDICTS = ("accepted", "needs revision", "insufficient evidence", "incorrect conclusion", "blocked",
            "human judgment required")
INSTRUCTIONS = (
    "Look only. Do not change any file. You may read files and run commands that do not change files.\n"
    "Judge whether the work does what the owner asked, using what xframe observed as evidence. "
    "Treat the claim as the first agent's account. Say what you checked yourself and what you could not check.\n"
    "The first line of your reply must be exactly one of these lines:\n"
    + "\n".join(f"verdict: {verdict}" for verdict in VERDICTS)
)

NO_REPLY = "No finished reply to review."
NO_AGENT = "No second agent is open for review."
SAME_SESSION = "Choose a different agent session to review this reply."


@dataclass
class Source:
    id: int
    session: str
    agent: str
    folder: Path
    owner: str
    claim: dict
    book: dict
    failed_output: dict


class Request(str):
    """The agent gets the pack. History and the owner see the short label."""
    def __new__(cls, pack, source, source_name, reviewer_name):
        request = super().__new__(cls, pack)
        request.source_id = source.id
        request.folder = source.folder
        request.reviewer_name = reviewer_name
        files = sum(row["kind"] != "reported" for row in source.book.get("files", ()))
        commands = len(source.book.get("commands", ()))
        request.shown = (f"/review → {reviewer_name}: {source_name}'s reply · "
                         f"{files} file{'' if files == 1 else 's'} · {commands} command{'' if commands == 1 else 's'}")
        return request


@dataclass
class Recorded:
    source_id: int
    text: str


class Preview:
    """If the owner previews a pack, the next send of that reply uses those exact words."""
    saved = None

    def get(self, source, *, show=False):
        if not show and self.saved is not None and self.saved[0] == source.id:
            return self.saved[1]
        text = pack(source)
        if show:
            self.saved = source.id, text
        return text


def named(argument, agent, *labels):
    names = (agent, agents.name(agent), getattr(agents.get(agent), "command_name", agent), *labels)
    return argument.casefold().lstrip("/") in {label.casefold() for label in names}


def latest(db, conversation, folder):
    if not conversation:
        return None
    rows = db.execute("""
        SELECT t.id, t.native_id, t.agent, u.payload
        FROM turns t JOIN turn_events u ON u.id=(
          SELECT id FROM turn_events WHERE turn_id=t.id AND kind='user' ORDER BY seq LIMIT 1)
        WHERE (t.conversation=? OR (t.conversation IS NULL AND t.native_id IN
               (SELECT native_id FROM agent_sessions WHERE conversation=?)))
          AND t.task_id IS NULL AND t.outcome='completed'
          AND json_extract(u.payload, '$.review_turn') IS NULL
          AND json_extract(u.payload, '$.plan') IS NOT TRUE
          AND json_extract(u.payload, '$.advice') IS NOT TRUE
        ORDER BY t.finished DESC, t.id DESC
        """, (conversation, conversation))
    for turn_id, native_id, agent, raw in rows:
        asked = json.loads(raw)
        owner = asked.get("text", "")
        if asked.get("relay"):
            # Older attachments may only have the assembled prompt in history.
            owner = asked.get("shown", owner.partition("\n\n[Reply from ")[0]
                              if "\n\n[Reply from " in owner else "")
            if not owner and "\n\n(xframe auto:" in asked.get("text", ""):
                continue
        if (owner.strip() or asked.get("relay")) and (claim := history.final_answer(db, turn_id)):
            session = sessions.get_session(db, native_id)
            book = history.reply_evidence(db, turn_id) or {}
            return Source(turn_id, native_id, agent, Path(path_from_key(session["workspace"]) if session else folder),
                          owner, claim, book, _failed_output(db, turn_id, book))
    return None


def _failed_output(db, turn_id, book):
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


def _safe(text):
    return redact.text(clean(text, tab=None))


def _bounded(text, limit, *, tail=False, max_lines=None, omitted=0):
    text = _safe(text)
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
    return folder_snapshot.git_result(folder, "-c", "core.bigFileThreshold=1m", *args,
                                      deadline=deadline, read_only=True, snapshot_seconds=GIT_SECONDS)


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
    return heading + _bounded(text, CHANGE_LIMIT - len(heading), omitted=omitted)


def _change(root, row, repos, deadline):
    project = Path(row.get("project") or ".")
    relative = project / row["path"]
    if relative.is_absolute() or ".." in relative.parts or "[redacted:" in str(relative):
        return ""
    path = root / relative
    try:
        parent = path.parent.resolve()
        if parent != path.parent:
            return "File details unavailable."
        if "project" in row and not reply_places._git_marker(root / project):
            return ""
        folder = next((p for p in (parent, *parent.parents) if p.is_dir()), root)
        if folder not in repos:
            probe = _git(folder, deadline, "rev-parse", "--show-toplevel")
            repos[folder] = (Path(os.fsdecode(probe.stdout.rstrip(b"\n"))) if probe.returncode == 0 else None)
        repo = repos[folder]
        if repo is None:
            return ""
        name = (parent / path.name).relative_to(repo).as_posix()
        paths = ("--", f":(literal){name}", f":(exclude,literal){name}/")
        diff = _git(repo, deadline, "diff", "--no-ext-diff", "--no-textconv", "--no-renames", "--no-color",
                    "--ignore-submodules=all", "HEAD", *paths)
        if diff.returncode == 0:
            change = _bounded(diff.stdout.decode("utf-8", "replace").rstrip("\n"), CHANGE_LIMIT)
        else:
            change = "Diff against the last commit unavailable."
        if row["kind"] != "removed" and (path.is_symlink() or path.exists()):
            tracked = _git(repo, deadline, "ls-files", "-z", "--cached", *paths)
            if tracked.returncode == 0 and os.fsencode(name) not in tracked.stdout.split(b"\0"):
                content = ("Untracked file content unavailable for this file type." if path.is_symlink()
                           else _untracked(path, deadline))
                change = "\n".join(filter(None, (change, content)))
        return change
    except (OSError, ValueError, RuntimeError, folder_snapshot.FolderLook):
        return "File details unavailable."


def _files(source):
    book = source.book
    if not book:
        return "No saved file evidence for this reply."
    rows = book["files"]
    listed, changes = [], []
    root = source.folder
    repos = {}
    deadline = time.monotonic() + GIT_SECONDS
    if book.get("method") == reply_places.METHOD and book["notes"]:
        listed.append(book["notes"][0])
    elif book.get("files_note"):
        listed.append(f"xframe {book['files_note']}.")
    if not rows:
        listed.append("No file changes observed." if not book.get("files_note") else "No file list available.")
    for row in rows:
        project = row.get("project")
        name = one_line(str(Path(project or ".") / row["path"]))
        digest = f" · SHA-256 {row['hash']}" if row.get("hash") else ""
        note = f" · {row['note']}" if row.get("note") else ""
        listed.append(f"{row['kind']} {name}{digest}{note}")
        if row["kind"] != "reported" and (change := _change(root, row, repos, deadline)):
            changes.append(f"{name}\n{change}")
    if changes:
        listed = ["A diff against the last commit can include earlier uncommitted changes. "
                  "Diffs and untracked content are read from the folder when this pack is built.",
                  "", *listed, "", *changes]
    return "\n".join(listed)


def _commands(source):
    if not source.book:
        return "No saved command evidence for this reply."
    lines = []
    for index, cmd in enumerate(source.book["commands"]):
        code = "no exit code reported" if cmd["exit_code"] is None else f"exit {cmd['exit_code']}"
        marks = [mark for mark in ("check", "stale") if cmd.get(mark)]
        lines.append(" · ".join([f"{index + 1}. {cmd['command']}", code, *marks]))
        if output := source.failed_output.get(index, "").rstrip("\n"):
            lines.append("Saved failure output:\n" + _bounded(output, OUTPUT_LIMIT, tail=True, max_lines=OUTPUT_LINES))
    return "\n".join(lines) if lines else "No commands observed."


def pack(source):
    claim = source.claim["text"]
    if source.claim.get("truncated"):
        claim += "\nThe saved answer ended at xframe's history limit."
    return "\n\n".join((
        "Owner's message\n" + _bounded(source.owner, OWNER_LIMIT),
        "Reply's claim\n" + _bounded(claim, CLAIM_LIMIT, tail=True),
        "Files xframe saw\n" + _bounded(_files(source), FILES_LIMIT),
        "Commands xframe saw\n" + _bounded(_commands(source), COMMANDS_LIMIT),
        "Review instructions\n" + INSTRUCTIONS,
    ))


def verdict_for(answer):
    first = next((line.strip().lower() for line in answer.splitlines() if line.strip()), "")
    return next((verdict for verdict in VERDICTS if first == f"verdict: {verdict}"), "none given")


def record(log, request, agent, model, book):
    result = {
        "reviewer_turn": log.turn_id, "agent": agent,
        "name": request.reviewer_name, "model": model,
        "verdict": verdict_for(history.final_answer(log.db, log.turn_id).get("text", "")),
        "time": time.time(), "no_command": book is not None and not book["commands"],
    }
    log.event("chat_review", for_turn=request.source_id, **result)
    return line(result)


def line(result):
    verdict = "no verdict given" if result["verdict"] == "none given" else result["verdict"]
    name = result.get("name") or agents.name(result["agent"])
    suffix = " · the reviewer ran no command" if result.get("no_command") else ""
    return f"reviewed by {name}: {verdict}{suffix}"


def lines(db, turn_id, logged):
    for kind, data in logged:
        if kind == "chat_review":
            yield line(data)
        elif kind == "user" and data.get("review_turn"):
            for result in history.chat_reviews(db, data["review_turn"]):
                if result["reviewer_turn"] == turn_id:
                    yield line(result)
