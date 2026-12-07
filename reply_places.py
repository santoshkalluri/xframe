"""A bounded look at the places named by an ordinary reply's tools."""

import os
from itertools import islice
from pathlib import Path
import re
import shlex
import stat
import time

import folder_snapshot as folders

PROJECT_LIMIT = 6
PROJECT_SECONDS = .09
METHOD = "where-the-reply-worked"
TOOL_LIMIT = folders.FOLDER_FILES

# Accept a single literal shell word. No substitutions, globbing, or shell evaluation.
_CD = re.compile(r"""^[ \t]*cd[ \t]+(?:--[ \t]+)?((?:~/)?(?:'[^'\n]*'|"(?:\\.|[^"\\\n$`])*"|\\[^\n]|[^\s'"\\$`~*?\[\]{}<>|;&()#!])+|~/?)[ \t]*&&""")
_SHELL_TOKENS = re.compile(r"""#[^\n]*|(?:'[^'\n]*'|"(?:\\.|[^"\\\n])*"|`[^`\n]*`|\\[^\n]|[^\s'"`\\<>|;&()])+|>\||&?>>?|[^\s]""")
_LITERAL_PATH = re.compile(r"""(?:'[^'\n]*'|"(?:\\.|[^"\\\n$`])*"|\\[^\n]|[^\s'"\\$`*?\[\]{}<>|;&()])+""")
_OUTPUT_REDIRECTS = {">", ">>", ">|", "&>", "&>>"}


def label(project):
    return "top level" if project == "." else project + "/"


def cutoff_note(reason):
    return ("The folder is too large to compare whole." if reason == "size"
            else "The whole-folder look ran out of time.")


def _leading_cd(command):
    match = _CD.match(command[:4096])
    if match:
        path, = shlex.split(match[1])
        if path and not path.startswith("-"):
            return path, command[match.end():]
    return None, command


def _literal_paths(command, *, redirects_only=False):
    depth, expansion_at = 0, -1
    redirect = False
    for match in _SHELL_TOKENS.finditer(command):
        raw = match[0]
        if raw == "(" and (depth or match.start() == expansion_at):
            depth += 1
        elif raw == ")" and depth:
            depth -= 1
        elif not depth:
            if raw in ("'", '"', "`", "\\"):
                break
            if not raw.startswith("#") and _LITERAL_PATH.fullmatch(raw):
                # shlex only removes shell quoting. No expansion or word splitting.
                word, = shlex.split(raw)
                if word and (not redirects_only or redirect):
                    yield word
        expansion_at = match.end() if raw.endswith(("$", "@", "?", "*", "+", "!", "<", ">")) else -1
        redirect = raw in _OUTPUT_REDIRECTS and not depth


def _from_working_folder(directory, path):
    if path == "~":
        return Path.home()
    if path.startswith("~/"):
        return Path.home() / path[2:]
    if Path(path).is_absolute():
        return Path(path)
    return directory / path if directory is not None and not path.startswith("~") else None


def outside_link_output(root, tools, deadline):
    """Collect literal redirects whose parents resolve through links outside the chat."""
    paths = {}
    for _, cwd, command, state in tools:
        if time.monotonic() >= deadline:
            break
        if not command or state not in ("ok", "error"):
            continue
        directory = root / cwd if cwd else root
        leading, rest = _leading_cd(command)
        if leading:
            directory = _from_working_folder(directory, leading)
        for word in _literal_paths(rest, redirects_only=True):
            if time.monotonic() >= deadline:
                return paths.values()
            target = _from_working_folder(directory, word)
            if target is None:
                continue
            named = Path(os.path.normpath(target))
            if not named.is_relative_to(root):
                continue
            try:
                parent = target.parent.resolve()
                if not parent.is_relative_to(root):
                    paths.setdefault(parent / target.name, str(named.relative_to(root)))
            except (OSError, ValueError, RuntimeError):
                continue
    return paths.values()


def _directory(root, path):
    """Resolve within the chat folder. The last component of a file is handled by lstat."""
    path = root / path
    if not path.is_relative_to(root):
        return None
    try:
        path = path.resolve()
    except (OSError, ValueError, RuntimeError):
        return None
    return path if path.is_relative_to(root) else None


def _git_marker(folder):
    marker = folder / ".git"
    return marker.is_dir() or marker.is_file()


def _project(root, directory):
    for current in (directory, *directory.parents):
        if current == root:
            break
        if _git_marker(current):
            return current
    return directory


def _tool_places(root, tools, deadline, notes):
    projects, paths, resolved = {}, {}, {}

    def project(directory):
        if directory not in resolved:
            resolved[directory] = _project(root, directory)
        return resolved[directory]

    # A file tool is stronger evidence than a shell process's starting directory.
    for file_paths, _, _, state in tools:
        for raw, kind in file_paths:
            if len(paths) >= TOOL_LIMIT or time.monotonic() >= deadline:
                notes.append("xframe reached the limit for reading tool paths.")
                return projects, paths
            path = Path(raw)
            directory = _directory(root, path.parent)
            if directory is None or path.name in ("", "..", ".git"):
                paths[raw] = (None, "reported")
                continue
            path = directory / path.name
            place = project(directory)
            projects.setdefault(place, None)
            prior = paths.get(path, (None, "reported"))[1]
            paths[path] = (place, kind if state == "ok" else prior)
    commands = []
    for _, cwd, command, state in tools:
        if state == "denied" or not (cwd or command):
            continue
        if time.monotonic() >= deadline:
            notes.append("xframe ran out of time to read command working folders.")
            return projects, paths
        directory = _directory(root, cwd) if cwd else root
        leading, rest = _leading_cd(command or "")
        target = _from_working_folder(directory, leading) if leading else None
        entered = _directory(root, target) if target is not None else None
        for place in (directory if cwd else None, entered):
            if place is not None and place.is_dir():
                projects.setdefault(project(place), None)
        if rest:
            commands.append((entered if leading else directory, rest))
    # Keep the existing folder priorities and stop once there is a place over the limit.
    seen = set()
    for directory, command in commands:
        if time.monotonic() >= deadline:
            notes.append("xframe ran out of time to read paths named by commands.")
            break
        for word in _literal_paths(command):
            if len(projects) - (root in projects) > PROJECT_LIMIT:
                return projects, paths
            if time.monotonic() >= deadline:
                notes.append("xframe ran out of time to read paths named by commands.")
                return projects, paths
            target = _from_working_folder(directory, word)
            if target is None or target in seen:
                continue
            seen.add(target)
            place = _directory(root, target)
            if place is not None and place.exists():
                projects.setdefault(project(place if place.is_dir() else place.parent), None)
    return projects, paths


def _ctime(info, start, end):
    return start is not None and info is not None and start <= info[2] <= end


def _git_candidates(git, project, root, source, notes):
    head = git("rev-parse", "--verify", "-q", "HEAD")
    if head.returncode in (0, 1):
        source.update(commit=head.stdout.decode("ascii").strip() or None, dirty=None)
    place = label(str(project.relative_to(root)))
    listed = folders.git_paths(git, directories=project == root)
    if listed.returncode:
        notes.append(f"xframe could not list Git paths in {place}.")
        return
    entries = listed.stdout.split(b"\0", folders.FOLDER_FILES + 1)
    if "commit" in source:
        source["dirty"] = folders.git_dirty(git, source["commit"], untracked=listed.stdout.startswith(b"? "))
        if source["dirty"] is None:
            notes.append(f"xframe did not check unstaged tracked content for Git dirtiness in {place}.")
    if len(entries) > folders.FOLDER_FILES + 1:
        notes.append(f"xframe reached the {folders.FOLDER_FILES:,}-entry limit in "
                     f"{place}.")
    for row in entries[:folders.FOLDER_FILES]:
        if len(row) < 3:
            continue
        name = os.fsdecode(row[2:])
        if name.endswith("/") or project == root and "/" in name:
            continue
        yield name


def _commits(git, start, end):
    # A reflog timestamp has one-second resolution. Keep only whole seconds inside the reply.
    second = 10 ** 9
    first, last = (start + second - 1) // second, end // second - 1
    if first > last:
        return []
    try:
        recent = git("reflog", "show", "-s", "--no-notes", "--no-show-signature",
                     "-n", "32", "--date=unix", "--format=%gD%x00%gs%x00%H", "HEAD")
    except folders.FolderLook:
        return []
    commits = []
    if recent.returncode == 0:
        for row in reversed(recent.stdout.splitlines()):
            selector, action, commit = row.split(b"\0")
            seconds = selector.split(b"@{")[-1].removesuffix(b"}")
            if (seconds.isdigit() and first <= int(seconds) <= last
                    and action.startswith((b"commit:", b"commit (initial):",
                                           b"commit (amend):", b"commit (merge):"))):
                commits.append(commit.decode("ascii"))
    return list(dict.fromkeys(commits))


def _plain_candidates(project, root, deadline, notes):
    with os.scandir(project) as entries:
        listings = list(islice(entries, folders.FOLDER_FILES + 1))
        if len(listings) > folders.FOLDER_FILES:
            notes.append(f"xframe reached the {folders.FOLDER_FILES:,}-entry limit in "
                         f"{label(str(project.relative_to(root)))}.")
        for entry in listings[:folders.FOLDER_FILES]:
            if time.monotonic() >= deadline:
                raise folders.FolderLook("time")
            if not entry.is_dir(follow_symlinks=False):
                yield entry.name


def _file(project, path, kind, info, deadline, note=""):
    digest = None
    if info is not None and time.monotonic() < deadline:
        description, digest = folders.describe(path, expected=info, deadline=deadline)
        note = description if digest is None else note
    elif info is not None:
        note = "xframe ran out of time to hash it"
    return {"project": project, "path": path.name, "kind": kind, "hash": digest,
            **(folders.change_metadata(info) if kind != "reported" else {}),
            **({"note": note} if note else {})}


def _scan(project, root, ignored, start, end, deadline, source, notes, found):
    name = str(project.relative_to(root))
    hide = project == root and root == Path.home().resolve()
    checked = False

    def git(*args):
        return folders.git_result(project, *args, deadline=deadline,
                                  snapshot_seconds=PROJECT_SECONDS)

    try:
        candidates = (_git_candidates(git, project, root, source, notes) if _git_marker(project)
                      else _plain_candidates(project, root, deadline, notes))
        for relative in candidates:
            if time.monotonic() >= deadline:
                raise folders.FolderLook("time")
            path = project / relative
            if (hide and relative.startswith(".") or folders.python_cache(relative) or path in ignored
                    or path in found or path.parent != project and _directory(project, path.parent) != path.parent):
                continue
            info = folders._stat(path, strict=True)
            checked = True
            if _ctime(info, start, end) and not stat.S_ISDIR(info[4]):
                found[path] = _file(name, path, "written", info, deadline)
        if source.get("commit") and (commits := _commits(git, start, end)):
            source["commits"] = commits
    except folders.FolderLook as exc:
        if "split Git index" in str(exc):
            notes.append(f"{exc} in {label(name)}.")
        else:
            notes.append(f"xframe ran out of time to look in {label(name)}." if "time" in str(exc)
                         else f"xframe could not look in {label(name)}.")
    except (OSError, ValueError, RuntimeError):
        notes.append(f"xframe could not look in {label(name)}.")
    return checked


def look(root, ignored, tools, start, end, deadline, reason, tool_limit=False):
    book = {"method": METHOD, "files": [], "files_checked": False, "projects": [], "source": {}, "notes": [],
            "cutoff": reason}
    notes = book["notes"]
    projects, paths = _tool_places(root, tools, deadline, notes)
    projects.pop(root, None)
    selected = list(projects)[:PROJECT_LIMIT]
    if len(projects) > len(selected):
        notes.append(f"xframe reached the {PROJECT_LIMIT}-project folder limit.")
    if tool_limit:
        notes.append("xframe reached the limit for reading places from the tool stream.")
    found = {}
    for path, (project, kind) in paths.items():
        if project is None:
            found[path] = {"project": None, "path": str(path), "kind": "reported",
                           "hash": None, "note": "outside the folder xframe could look in"}
            continue
        if path in ignored:
            continue
        if time.monotonic() >= deadline:
            notes.append("xframe ran out of time to read files reported by tools.")
            break
        info = folders._stat(path, strict=True)
        if not (kind == "removed" and info is None) and not _ctime(info, start, end):
            kind = "reported"
        else:
            kind = "removed" if info is None else "written"
        note = "file unavailable while xframe was reading it" if info is None and kind != "removed" else ""
        found[path] = _file(str(project.relative_to(root)), path, kind, info, deadline, note)
    for project in (*selected, root):
        if start is None:
            break
        if time.monotonic() >= deadline:
            notes.append("xframe ran out of time to look in all the named folders.")
            break
        name = str(project.relative_to(root))
        source = {}
        book["projects"].append({"path": name, "source": source})
        if _scan(project, root, ignored, start, end, min(deadline, time.monotonic() + PROJECT_SECONDS),
                 source, notes, found):
            book["files_checked"] = True
    for path, row in sorted(found.items(), key=lambda item: str(item[0])):
        if row["project"] is not None:
            row["path"] = str(path.relative_to(root / row["project"]))
        book["files"].append(row)
    if root == Path.home().resolve():
        notes.append("Hidden home entries are left out of the top-level listing.")
    return book
