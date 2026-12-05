"""Folder observations shared by chat replies and team attempts."""

import hashlib
import json
import os
from pathlib import Path
import stat
import subprocess
import time

FOLDER_FILES = 5000
LISTED_FILES = 200
HASH_BYTES = 50 << 20
HOME_HIDDEN = "Hidden folders at the top of your home folder are left out: they are other programs' own (.codex, ...)."


def python_cache(path):
    """__pycache__/ and *.pyc / *.pyo: left out of the "changed" list."""
    parts = Path(path.rstrip("/")).parts
    return "__pycache__" in parts or path.endswith((".pyc", ".pyo"))


# -- what changed in the folder ------------------------------------------------------------
SNAPSHOT_SECONDS = 10          # one look at the folder may take this long; then it is given up
WALK_SECONDS = 5               # of which the walk through the folder's files may take this long


class FolderLook(Exception):
    """The folder could not be looked at in time (or git failed): said in a note, never fatal."""


def git_result(folder, *args, deadline=None, snapshot_seconds=SNAPSHOT_SECONDS, read_only=False):
    left = None if deadline is None else deadline - time.monotonic()
    if left is not None and left <= 0:
        raise FolderLook("xframe could not compare the folder's files in time")
    try:
        command = ["git", "--no-optional-locks", "-c", "core.fsmonitor=false"] if read_only else ["git"]
        return subprocess.run([*command, "-C", str(folder), *args], capture_output=True,
                              text=False, env={**os.environ, "LC_ALL": "C"} if read_only else None,
                              timeout=left if left is not None else 30, stdin=subprocess.DEVNULL)
    except subprocess.TimeoutExpired:
        raise FolderLook(f"xframe could not compare the folder's files in time (git took over "
                         f"{snapshot_seconds:g} s)") from None
    except OSError as exc:
        raise FolderLook(f"xframe could not run git to compare the folder's files: {exc.strerror or exc}") from None


def _git(folder, *args, deadline=None, snapshot_seconds=SNAPSHOT_SECONDS):
    result = git_result(folder, *args, deadline=deadline, snapshot_seconds=snapshot_seconds)
    return result.stdout if result.returncode == 0 else None


def _stat_values(info):
    return (info.st_size, info.st_mtime_ns, info.st_ctime_ns, info.st_ino, info.st_mode)


def change_times(info):
    return {"mtime_ns": info[1], "ctime_ns": info[2]} if info is not None else {}


def _stat(path, strict=False):
    try:
        info = os.lstat(path)
        if strict:
            values = _stat_values(info)
            if stat.S_ISLNK(info.st_mode):
                values += (os.readlink(path),)
            return values
        return (info.st_size, info.st_mtime_ns)
    except OSError:
        return None


def snapshot(folder, ignored=None, *, file_limit=FOLDER_FILES, walk_seconds=WALK_SECONDS,
             snapshot_seconds=SNAPSHOT_SECONDS, chat=False):
    """The job folder's files now; only that folder counts, paths relative to it. First every
    file's size and time (exact; files git ignores too), up to FOLDER_FILES files and WALK_SECONDS.
    For the check's look (ignored paths supplied), stop at the walk's limit.
    Otherwise, over the limit inside a git repository: what `git status -- .` lists for the folder (coarse:
    untracked folders as the folder only, "name/"), {"coarse": True}. Over and no repository:
    {"over": True}. Too slow or a git error: {"error": why}. Never raises."""
    started = time.monotonic()
    try:
        walked = _walk(folder, started + walk_seconds, ignored, file_limit, chat)
        if walked is None and chat:
            deadline = started + walk_seconds
            if pruned := _ignored_chat_dirs(folder, deadline):
                walked = _walk(folder, deadline, ignored, file_limit, chat, pruned)
        if walked is not None:
            return walked
        if ignored is not None:  # the coarse git look cannot establish that files stayed the same
            return {"kind": "none", "root": str(folder), "files": {}, "over": True}
        return _git_look(folder, started + snapshot_seconds, file_limit, snapshot_seconds)
    except FolderLook as exc:
        return {"kind": "none", "root": str(folder), "files": {}, "error": str(exc)}


def _ignored_chat_dirs(folder, deadline):
    """Prune common dependency folders only when Git ignores the entire directory."""
    candidates = [name for name in (".venv", "node_modules")
                  if (folder / name).is_dir() and not (folder / name).is_symlink()]
    if not candidates or not (folder / ".git").exists():
        return []
    try:
        ignored = git_result(folder, "check-ignore", "--", *(name + "/" for name in candidates),
                             deadline=deadline, read_only=True)
        if ignored.returncode:
            return []
        tracked = git_result(folder, "ls-files", "-z", "--", *candidates,
                             deadline=deadline, read_only=True)
    except FolderLook:
        return []
    if tracked.returncode:
        return []
    names = tracked.stdout.split(b"\0")
    return [name for name in candidates if os.fsencode(name + "/") in ignored.stdout.splitlines()
            and not any(path == os.fsencode(name) or path.startswith(os.fsencode(name + "/")) for path in names)]


def _walk(folder, deadline, ignored, file_limit, chat, pruned=()):
    """Every file under the folder, or None when there are too many or it takes too long."""
    def unreadable(error):
        raise FolderLook(f"xframe could not look at the folder: {error.strerror or error}")

    strict = ignored is not None
    files = {}
    root = os.fspath(folder)
    if chat:
        ignored = {os.fspath(path) for path in ignored}
    home = chat and folder == Path.home().resolve()

    def check_time():
        if time.monotonic() > deadline:
            raise FolderLook("xframe could not look at the folder in time")

    for base, dirs, names in os.walk(folder, onerror=unreadable if strict else None):
        if time.monotonic() > deadline:
            if chat:
                check_time()
            return None
        if chat:
            # The fast path also filters caches and xframe's own files before counting.
            hidden = base == root and home
            dirs[:] = [name for name in dirs if name not in (".git", "__pycache__")
                       and not (hidden and name.startswith(".")) and os.path.join(base, name) not in ignored]
            links = {name for name in dirs if os.path.islink(os.path.join(base, name))}
            dirs[:] = [name for name in dirs if name not in links]
            if base == root and pruned:
                dirs[:] = [name for name in dirs if name not in pruned]
            names.extend(links)
            visible = []
            for name in names:
                if (name == ".git" or name.endswith((".pyc", ".pyo")) or
                        hidden and name.startswith(".") or os.path.join(base, name) in ignored):
                    continue
                if len(files) + len(visible) >= file_limit:
                    return None
                visible.append(name)
            prefix = "" if base == root else base[len(root.rstrip(os.sep)) + 1:] + os.sep
            for name in visible:
                check_time()
                value = _stat(os.path.join(base, name), strict=True)
                if value is None:
                    raise FolderLook("xframe could not read a file's details while looking at the folder")
                files[prefix + name] = value
            continue
        base = Path(base)
        dirs[:] = [d for d in dirs if d != ".git"]
        if strict:
            dirs[:] = [d for d in dirs if base / d not in ignored and not python_cache(d)]
            # Record links as entries. Real files in the workspace are visited at their own paths.
            links = {d for d in dirs if (base / d).is_symlink()}
            dirs[:] = [d for d in dirs if d not in links]
            names.extend(links)
        for name in names:
            full = base / name
            if strict and (full in ignored or python_cache(name) or name == ".git"):
                continue
            value = _stat(full, strict)
            if strict and value is None:
                return None
            files[str(full.relative_to(folder))] = value
            if len(files) > file_limit or time.monotonic() > deadline:
                return None
    return {"kind": "walk", "root": str(folder), "files": files, **({"pruned": pruned} if pruned else {})}


def _git_look(folder, deadline, file_limit, snapshot_seconds):
    def git(*args):
        return _git(folder, *args, deadline=deadline, snapshot_seconds=snapshot_seconds)

    top = git("rev-parse", "--show-toplevel")
    if not top:
        return {"kind": "none", "root": str(folder), "files": {}, "over": True}
    top = Path(top.decode().strip())
    inside = os.path.relpath(Path(folder).resolve(), top.resolve())        # the folder, from the repo's top
    prefix = "" if inside == "." else inside.rstrip("/") + "/"
    head = (git("rev-parse", "HEAD") or b"").decode().strip() or None
    listed = (git("status", "--porcelain=v1", "-z", "--untracked-files=normal", "--", ".") or b"").split(b"\0")
    if len(listed) > file_limit:
        return {"kind": "none", "root": str(folder), "files": {}, "over": True}
    files, skip = {}, False
    for entry in listed:
        if skip:                              # the old name of a rename
            names, skip = [entry.decode("utf-8", "replace")], False
        elif len(entry) < 4:
            continue
        else:
            names, skip = [entry[3:].decode("utf-8", "replace")], entry[:1] in (b"R", b"C")
        for name in names:
            if prefix and name.rstrip("/") + "/" == prefix:   # the whole job folder is untracked: git cannot tell
                return {"kind": "none", "root": str(folder), "files": {}, "over": True}
            if prefix and not name.startswith(prefix):
                continue                                  # outside the job folder: never counted
            files[name[len(prefix):]] = _stat(top / name)
    home = Path(folder).resolve() == Path.home().resolve()
    if home:      # the home folder: its hidden top-level folders are other programs' own (.codex, .semgrep)
        files = {name: value for name, value in files.items() if not name.startswith(".")}
    return {"kind": "git", "root": str(folder), "head": head, "prefix": prefix, "top": str(top), "files": files,
            "coarse": True, "home": home}


def changes(before, after, *, snapshot_seconds=SNAPSHOT_SECONDS):
    """Paths (relative to the job folder) that are new, gone or different. Two looks of a
    different kind cannot be compared: None."""
    if before["kind"] != after["kind"]:
        return None
    names = set(before["files"]) | set(after["files"])
    changed = {n for n in names if before["files"].get(n) != after["files"].get(n)}
    if after["kind"] == "git" and before["head"] and after["head"] and before["head"] != after["head"]:
        try:
            committed = _git(after["root"], "diff", "--name-only", "-z", before["head"], after["head"], "--", ".",
                             deadline=time.monotonic() + snapshot_seconds, snapshot_seconds=snapshot_seconds) or b""
        except FolderLook:
            committed = b""                    # the commits' files are not listed; the rest is
        prefix = after["prefix"]
        changed |= {n.decode("utf-8", "replace")[len(prefix):] for n in committed.split(b"\0")
                    if n and n.decode("utf-8", "replace").startswith(prefix)}
        if after.get("home"):
            changed = {n for n in changed if not n.startswith(".")}
    return sorted(changed)


FOLDER_MARK = "folder:"   # how a changed folder's evidence summary starts (describe)


def describe(path, *, hash_bytes=HASH_BYTES, expected=None, deadline=None):
    """(summary, sha256 or None) for one changed file (or a folder git does not track)."""
    try:
        info = os.lstat(path)
    except OSError:
        return ("file unavailable while xframe was reading it" if expected is not None else "deleted"), None
    if expected is not None:
        if _stat(path, strict=True) != expected:
            return "file changed while xframe was reading it", None
        if stat.S_ISLNK(info.st_mode):
            return "symbolic link", hashlib.sha256(os.fsencode(expected[-1])).hexdigest()
        if not stat.S_ISREG(info.st_mode):
            return "not a regular file", None
    if os.path.isdir(path):
        return f"{FOLDER_MARK} new or changed (git does not track it; its files are not listed)", None
    size = info.st_size
    if size > hash_bytes:
        return f"changed, {size} bytes: too large to hash (over {hash_bytes >> 20} MB)", None
    digest = hashlib.sha256()
    try:
        def safe_open(name, flags):
            return os.open(name, flags | os.O_NOFOLLOW | os.O_NONBLOCK)

        with open(path, "rb", opener=safe_open if expected is not None else None) as handle:
            if expected is not None and _stat_values(os.fstat(handle.fileno())) != expected:
                return "file changed while xframe was reading it", None
            for chunk in iter(lambda: handle.read(1 << 20), b""):
                if deadline is not None and time.monotonic() >= deadline:
                    return "xframe ran out of time to hash it", None
                digest.update(chunk)
            if expected is not None and _stat_values(os.fstat(handle.fileno())) != expected:
                return "file changed while xframe was reading it", None
    except OSError as exc:
        return f"changed, could not be read: {exc.strerror or exc}", None
    return f"changed, {size} bytes", digest.hexdigest()


def fingerprint(look):
    """Hash the snapshot metadata, as used by the team check."""
    data = json.dumps([look["root"], look["files"]], ensure_ascii=True, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(data.encode("ascii")).hexdigest()


def ignored_paths(db, state):
    paths = {state.resolve()}
    database = db.execute("PRAGMA database_list").fetchone()[2]
    if database:
        path = Path(database).resolve()
        paths.update(path.with_name(path.name + suffix) for suffix in ("", "-shm", "-wal", "-journal", ".locks"))
    return paths
