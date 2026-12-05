"""What xframe observed during an ordinary reply."""

import asyncio
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
import os
import time
from pathlib import Path

import folder_snapshot as folders
import history
import reply_places
from textsafe import one_line

LOOK_SECONDS = .12
END_SECONDS = .285
HOME_NOTE = "Hidden files and folders at the top of your home folder are left out."
# Plain mode runs each reply in its own event loop. Its loop shutdown must not
# wait for a folder read that already exceeded the evidence deadline.
_LOOK_WORKERS = ThreadPoolExecutor(max_workers=4, thread_name_prefix="chat-evidence")


@dataclass
class Recorded:
    text: str


def _look(folder, ignored, deadline):
    try:
        return folders.snapshot(folder, ignored, chat=True, walk_seconds=max(0, deadline - time.monotonic()))
    except (OSError, ValueError, RecursionError):
        return {"error": "xframe could not look at the folder"}


def _source(folder, look, deadline):
    def git(*args):
        return folders.git_result(folder, *args, deadline=deadline, read_only=True,
                                  snapshot_seconds=LOOK_SECONDS)

    # With no worktree or bare-repository marker, Git would only report no repository.
    if (look.get("kind") == "walk"
            and not any(os.getenv(key) for key in ("GIT_DIR", "GIT_COMMON_DIR", "GIT_WORK_TREE"))
            and not any((path / ".git").exists() or (path / "HEAD").exists()
                        for path in (folder, *folder.parents))):
        return {"snapshot": folders.fingerprint(look)}
    head = git("rev-parse", "--show-toplevel", "--verify", "-q", "HEAD")
    if head.returncode not in (0, 1):
        if b"not a git repository" in head.stderr and look.get("kind") == "walk":
            return {"snapshot": folders.fingerprint(look)}
        return {}
    commit = head.stdout.rstrip(b"\n").rsplit(b"\n", 1)[-1].decode("ascii") if head.returncode == 0 else None
    source = {"commit": commit, "dirty": None}
    try:
        status = git("status", "--porcelain=v1", "-z", "--untracked-files=normal")
        if status.returncode == 0:
            source["dirty"] = bool(status.stdout)
    except folders.FolderLook:
        pass
    return source


def _cutoff(look):
    if look and look.get("over"):
        return "size"
    if look and "in time" in look.get("error", ""):
        return "time"


def _finish(folder, ignored, before, tools, sent_at_ns, end, deadline, tool_limit):
    if reason := _cutoff(before):
        return reply_places.look(folder, ignored, tools, sent_at_ns, end, deadline, reason, tool_limit)
    deadline_exact = min(deadline, time.monotonic() + LOOK_SECONDS)
    after = _look(folder, ignored, deadline_exact)
    if reason := _cutoff(after):
        return reply_places.look(folder, ignored, tools, sent_at_ns, end, deadline, reason, tool_limit)
    book = {"method": "exact", "files": [], "notes": [], "source": {}}
    try:
        book["source"] = _source(folder, after, deadline_exact)
    except folders.FolderLook:
        pass
    if folder == Path.home().resolve():
        book["notes"].append(HOME_NOTE)
    looks = (before or {}, after)
    if error := next((look["error"] for look in looks if look.get("error")), None):
        book["files_note"] = "could not look at the folder"
        book["notes"].append(error + ". Changed files were not compared.")
    elif before is None:
        book["files_note"] = "first folder look was still running"
        book["notes"].append("The first folder look was still running when xframe saw a tool call or the reply end. "
                             "Changed files were not compared.")
    else:
        book["files"] = _files(folder, before, after, deadline_exact)
    pruned = sorted(set((before or {}).get("pruned", ())) | set(after.get("pruned", ())))
    if pruned:
        book["notes"].append("Git-ignored dependency folders left out: " + ", ".join(p + "/" for p in pruned) + ".")
    source = book["source"]
    if not source or "dirty" in source and source["dirty"] is None:
        book["notes"].append("xframe could not read the source version." if not source else
                             "xframe could not tell whether the git tree was dirty.")
    return book


def _files(folder, before, after, deadline):
    paths = folders.changes(before, after)
    pruned = set(before.get("pruned", ())) | set(after.get("pruned", ()))
    result = []
    for path in paths:
        if pruned and path.split("/", 1)[0] in pruned:
            continue
        info = after["files"].get(path)
        kind = "removed" if info is None else "changed" if path in before["files"] else "new"
        note, digest = "", None
        if info is not None:
            if time.monotonic() < deadline:
                note, digest = folders.describe(folder / path, expected=info, deadline=deadline)
            else:
                note = "xframe ran out of time to hash it"
        result.append({"path": path, "kind": kind, "hash": digest,
                       **({"note": note} if note and digest is None else {})})
    return result


def _failed_book(reason="could not look at the folder"):
    return {"method": "exact", "files": [], "notes": [f"xframe {reason}. Changed files were not compared.",
                                    "xframe could not read the source version."],
            "source": {}, "files_note": reason}


def _finish_safely(*args):
    try:
        return _finish(*args)
    except (OSError, ValueError, RecursionError):
        return _failed_book()


class FolderObservation:
    """Start both looks off the event loop. Never await the first before sending."""

    def __init__(self, folder, ignored):
        self.folder, self.ignored = folder, ignored
        self.loop = asyncio.get_running_loop()
        self.before = self.loop.run_in_executor(
            _LOOK_WORKERS, _look, folder, ignored, time.monotonic() + LOOK_SECONDS)
        self.before_look = None
        self.started = False
        self.after = None
        self.sent_at_ns = None
        self.tools = {}
        self.tool_limit = False

    def saw_reply(self):
        if not self.started:
            self.started = True
            self.before_look = self.before.result() if self.before.done() else None

    def saw_tool(self, event):
        self.saw_reply()
        if event.id in self.tools or event.file_paths or event.cwd or event.command:
            if event.id not in self.tools and len(self.tools) >= reply_places.TOOL_LIMIT:
                self.tool_limit = True
                return
            paths, cwd, command, _ = self.tools.get(event.id, ((), None, None, "running"))
            if event.file_paths and event.file_paths != paths:
                prior = {path: "reported" if event.state == "ok" else kind for path, kind in paths}
                paths = tuple((prior | dict(event.file_paths)).items())
            self.tools[event.id] = (paths, event.cwd or cwd,
                                    event.command[:4096] if event.command else command, event.state)

    def end(self):
        if self.after is None:
            self.saw_reply()
            if self.before_look is None and self.before.done() and _cutoff(self.before.result()):
                self.before_look = self.before.result()
            self.deadline = self.loop.time() + END_SECONDS
            self.after = self.loop.run_in_executor(
                _LOOK_WORKERS, _finish_safely, self.folder, self.ignored, self.before_look, tuple(self.tools.values()),
                self.sent_at_ns, time.time_ns(), time.monotonic() + END_SECONDS - .015, self.tool_limit)

    async def save(self, log):
        self.end()
        await asyncio.wait({self.after}, timeout=max(0, self.deadline - self.loop.time()))
        if self.after.done():
            book = self.after.result()
        else:
            self.after.cancel()
            book = {"method": reply_places.METHOD, "files": [], "source": {}, "projects": [],
                    "cutoff": _cutoff(self.before_look) or "time",
                    "notes": ["xframe ran out of time to look in the named folders."]}
        book["commands"] = commands(log.db, log.turn_id)
        if book["method"] == reply_places.METHOD:
            _scope_note(book)
        book["text"] = summary(book)
        log.event("chat_evidence", **book)
        return book["text"]


def commands(db, turn_id):
    by_id = {}
    for kind, stamp, data in history.command_events(db, turn_id):
        row = by_id.setdefault(data["id"], {"command": "", "start": None, "end": None,
                                            "exit_code": None, "state": "running"})
        if text := data.get("summary"):
            row["command"] = text
        if data.get("cwd"):
            row["cwd"] = data["cwd"]
        if kind == "tool_start":
            if data.get("started") is not None:
                row["start"] = data["started"]
            elif row["start"] is None:
                row["start"] = stamp
        else:
            if data.get("started") is not None:
                row["start"] = data["started"]
            row.update(end=data.get("ended", stamp), exit_code=data.get("exit_code"),
                       state=data.get("state"), duration=data.get("duration"))
    return [row for row in by_id.values()
            if row["command"] and (row["state"] != "denied" or row["exit_code"] is not None)]


def _count(number, noun):
    return f"{number:,} {noun}{'' if number == 1 else 's'}"


def _project_names(book, rows):
    return dict.fromkeys([p["path"] for p in book.get("projects", ())]
                         + [row["project"] for row in rows if row.get("project") is not None])


def _scope_note(book):
    cutoff = reply_places.cutoff_note(book["cutoff"])
    named = [reply_places.label(p["path"]) for p in book["projects"]]
    if not book["files"] and book["commands"] and not any(p != "top level" for p in named):
        cutoff = ("The folder was too large to see what the commands changed." if book["cutoff"] == "size"
                  else "The whole-folder look ran out of time before xframe saw what the commands changed.")
    scope = (" xframe looked only where this reply's tools and commands worked and at the chat folder's "
             "top level when time allowed (" + ", ".join(named) + ")." if named else "")
    book["notes"].insert(0, cutoff + scope + " A change elsewhere, and most removed files, are not seen.")


def summary(book):
    parts = []
    if book.get("files_note"):
        parts.append(book["files_note"])
    elif book["files"]:
        changed = [row for row in book["files"] if row["kind"] != "reported"]
        if changed:
            text = _count(len(changed), "file") + " changed"
            if book.get("method") == reply_places.METHOD:
                places = {row["project"] for row in changed}
                text += " in " + ", ".join("here" if p == "." else one_line(reply_places.label(p))
                                           for p in _project_names(book, changed) if p in places)
            parts.append(text)
        else:
            parts.append(_count(len(book["files"]), "file tool path") + " reported")
    if book["commands"]:
        failed = sum(cmd["state"] == "error" or cmd["exit_code"] not in (0, None) for cmd in book["commands"])
        parts.append(_count(len(book["commands"]), "command") + (f", {failed:,} failed" if failed else ""))
    if not parts and book.get("method") != reply_places.METHOD and any(
            note.startswith("xframe could not") for note in book["notes"]):
        parts.append("see /evidence for what could not be read")
    return "xframe saw: " + " · ".join(parts) if parts else ""


def details(book):
    """Headings and rows shared by the transcript list and plain view."""
    sections = []
    def file_rows(files):
        rows = []
        for file in files:
            path = one_line(file["path"])
            note = f" · {file['note']}" if file.get("note") else ""
            rows.append((file["kind"], path + note))
        return rows

    scoped = book.get("method") == reply_places.METHOD
    if scoped:
        for project in _project_names(book, book["files"]):
            rows = file_rows(f for f in book["files"] if f["project"] == project)
            source = next((p["source"] for p in book["projects"] if p["path"] == project), {})
            rows.extend(("commit", commit) for commit in source.get("commits", ()))
            sections.append((f"{reply_places.label(project)} · Source version · {_version(source)}", rows))
        if rows := file_rows(f for f in book["files"] if f["project"] is None):
            sections.append(("Tool paths outside the chat folder", rows))
    elif book["files"]:
        sections.append(("Files changed during this reply", file_rows(book["files"])))
    if book["commands"]:
        rows = []
        for cmd in book["commands"]:
            code = "no exit code reported" if cmd["exit_code"] is None else f"exit {cmd['exit_code']}"
            seconds = cmd.get("duration")
            if seconds is None and cmd["start"] is not None and cmd["end"] is not None:
                seconds = cmd["end"] - cmd["start"]
            took = f"{seconds:.3f} s" if seconds is not None and seconds >= 0 else "time unknown"
            rows.append((code, f"{took} · {cmd['command']}"))
        sections.append(("Commands in this reply", rows))
    if not book["files"] and not book["commands"] and not book.get("files_note"):
        sections.append(("No file changes or commands observed.", []))
    if not scoped:
        sections.append((f"Source version · {_version(book['source'])}", []))
    return sections + [(note, []) for note in book["notes"]]


def _version(source):
    if "commit" in source:
        dirty = {True: "dirty", False: "clean", None: "dirty state unknown"}[source["dirty"]]
        commit = source["commit"] or "no commits yet"
        return f"git {commit} · {dirty}"
    elif "snapshot" in source:
        return f"folder snapshot {source['snapshot']}"
    return "unavailable"
