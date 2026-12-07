"""Folder observations shared by chat replies and team attempts."""

import private_files
import hashlib
import json
import os
from pathlib import Path
import stat
import subprocess
import tempfile
import time

FOLDER_FILES = 5000
GIT_FILES = 50_000             # paths Git may list for a folder too large to walk (each is one stat, no content read)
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


def scratch_parent(*folders):
    # tempfile.gettempdir() may create a probe file before returning the directory.
    parent = Path(os.environ.get("TMPDIR") or "/tmp").resolve()
    if any(parent.is_relative_to(folder) for folder in folders):
        parent = Path("/tmp").resolve()
        if any(parent.is_relative_to(folder) for folder in folders):
            raise FolderLook("xframe could not create scratch space outside the folder")
    return parent


def _index_extensions(data, hash_size):
    """Locate the extension headers after the entries in a Git index."""
    version = int.from_bytes(data[4:8], "big")
    if data[:4] != b"DIRC" or version not in (2, 3, 4) or not hash_size:
        return None
    end = len(data) - hash_size
    offset = 12
    for _ in range(int.from_bytes(data[8:12], "big")):
        flags = offset + 40 + hash_size
        if flags + 2 >= end:
            return None
        name = flags + (4 if data[flags] & 0x40 else 2)
        if version == 4:
            # The compressed filename starts with a variable-length prefix count.
            while name < end and data[name] & 0x80:
                name += 1
            name += 1
        stop = data.find(b"\0", name, end)
        if stop < 0:
            return None
        offset = stop + 1 if version == 4 else offset + ((stop - offset + 8) & ~7)
    return offset, end


def _possible_split_index(data, hash_size):
    if b"link" not in data:
        return False
    bounds = _index_extensions(data, hash_size)
    if bounds is None:
        return True
    offset, end = bounds
    while offset + 8 <= end:
        if data[offset:offset + 4] == b"link":
            return True
        offset += 8 + int.from_bytes(data[offset + 4:offset + 8], "big")
    return offset != end


def _index_copy(path, hash_size):
    if not path.is_absolute():
        raise FolderLook("xframe could not locate the Git index")
    try:
        with open(path, "rb", opener=lambda name, flags: os.open(name, flags | os.O_NONBLOCK)) as handle:
            if not stat.S_ISREG(os.fstat(handle.fileno()).st_mode):
                raise FolderLook("xframe could not read the Git index")
            data = handle.read(HASH_BYTES + 1)
    except FileNotFoundError:
        return None
    if len(data) > HASH_BYTES:
        raise FolderLook("xframe did not look at the Git index because it was too large")
    # Reading a split index touches the shared index. Only inspect extension headers:
    # the same four letters can appear in a regular entry's filename or object ID.
    if _possible_split_index(data, hash_size):
        raise FolderLook("xframe did not read a possible split Git index")
    return data


def git_result(folder, *args, deadline=None, snapshot_seconds=SNAPSHOT_SECONDS, isolated=False):
    folder = Path(folder)
    command = ["git", "--no-pager", "--no-optional-locks",
               "-c", "core.fsmonitor=false", "-c", "core.hooksPath=/dev/null", "-C", str(folder)]
    env = {key: value for key, value in os.environ.items() if not key.startswith("GIT_TRACE")}
    if isolated:
        env = {key: value for key, value in env.items() if not key.startswith("GIT_")}
        env.update(GIT_CEILING_DIRECTORIES=str(folder.parent),
                   GIT_CONFIG_NOSYSTEM="1", GIT_CONFIG_GLOBAL=os.devnull, GIT_ATTR_NOSYSTEM="1")
        command[1:1] = ["-c", "core.attributesFile=/dev/null"]
    env.update(LC_ALL="C", GIT_TRACE2="0", GIT_TRACE2_EVENT="0", GIT_TRACE2_PERF="0",
               GIT_NO_LAZY_FETCH="1", GIT_ALLOW_PROTOCOL="")

    def run(*arguments):
        left = None if deadline is None else deadline - time.monotonic()
        if left is not None and left <= 0:
            raise FolderLook("xframe could not compare the folder's files in time")
        return subprocess.run([*command, *arguments], capture_output=True, env=env,
                              timeout=left if left is not None else 30, stdin=subprocess.DEVNULL)

    try:
        if not isolated and args[0] in ("ls-files", "check-ignore", "diff"):
            index = run("rev-parse", "--path-format=absolute", "--git-path", "index", "--show-object-format")
            if index.returncode:
                raise FolderLook("xframe could not locate the Git index")
            name, _, object_format = index.stdout.removesuffix(b"\n").rpartition(b"\n")
            original = Path(os.fsdecode(name))
            data = _index_copy(original, {b"sha1": 20, b"sha256": 32}.get(object_format))
            top = run("rev-parse", "--show-toplevel")
            if top.returncode:
                raise FolderLook("xframe could not locate the Git worktree")
            worktree = Path(os.fsdecode(top.stdout.removesuffix(b"\n"))).resolve()
            # Freeze the checked bytes so a concurrent index replacement cannot slip a split index in.
            parent = scratch_parent(worktree, original.resolve().parent)
            with private_files.temporary_directory(prefix="xframe-index-", dir=parent) as tmp:
                copy = Path(tmp) / "index"
                if data is not None:
                    private_files.write_bytes(copy, data)
                env["GIT_INDEX_FILE"] = str(copy)
                return run(*args)
        return run(*args)
    except subprocess.TimeoutExpired:
        raise FolderLook(f"xframe could not compare the folder's files in time (git took over "
                         f"{snapshot_seconds:g} s)") from None
    except OSError as exc:
        raise FolderLook(f"xframe could not run git to compare the folder's files: {exc.strerror or exc}") from None


def _git(folder, *args, deadline=None, snapshot_seconds=SNAPSHOT_SECONDS):
    result = git_result(folder, *args, deadline=deadline, snapshot_seconds=snapshot_seconds)
    return result.stdout if result.returncode == 0 else None


def git_paths(git, *, directories=False):
    flags = ("--directory", "--no-empty-directory") if directories else ()
    # Git's --modified and status can read content through the repository's filters.
    return git("ls-files", "-t", "-z", "--full-name", "--cached", "--others",
               "--exclude-standard", *flags, "--", ".")


def git_dirty(git, head, *, untracked=None):
    # An untracked entry or a staged delta proves dirtiness. Unstaged tracked content is
    # intentionally unchecked because Git can invoke clean filters to compare it.
    if untracked is None:
        found = git("ls-files", "-z", "--others", "--exclude-standard", "--directory",
                    "--no-empty-directory", "--", ":/")
        untracked = found.returncode == 0 and bool(found.stdout)
    if untracked:
        return True
    if head:
        staged = git("diff", "--cached", "--name-only", "-z", "--no-ext-diff", "--no-textconv",
                     "--no-renames", "--ignore-submodules=all", head, "--")
        if staged.returncode == 0 and staged.stdout:
            return True


def _stat_values(info):
    return (info.st_size, info.st_mtime_ns, info.st_ctime_ns, info.st_ino, info.st_mode)


def change_metadata(info):
    return {"mtime_ns": info[1], "ctime_ns": info[2], "mode": info[4]} if info is not None else {}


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
    Otherwise, over the limit inside a git repository: tracked and unignored paths (coarse:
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
        return _git_look(folder, started + snapshot_seconds, snapshot_seconds)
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
                             deadline=deadline)
        if ignored.returncode:
            return []
        tracked = git_result(folder, "ls-files", "-z", "--", *candidates,
                             deadline=deadline)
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
    repositories = []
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
            if base != root and (".git" in dirs or ".git" in names):
                repositories.append(Path(base))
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
    return {"kind": "walk", "root": str(folder), "files": files, **({"pruned": pruned} if pruned else {}),
            **({"repositories": repositories} if repositories else {})}


def _git_look(folder, deadline, snapshot_seconds):
    # The walk's limit counts ignored files too (a .venv); Git's list does not, and has its own, larger limit:
    # a repository with more tracked files than the walk allows is exactly the folder this look is for.
    def git(*args):
        return git_result(folder, *args, deadline=deadline, snapshot_seconds=snapshot_seconds)

    top = git("rev-parse", "--show-toplevel")
    if top.returncode:
        return {"kind": "none", "root": str(folder), "files": {}, "over": True}
    top = Path(os.fsdecode(top.stdout.removesuffix(b"\n")))
    inside = os.path.relpath(Path(folder).resolve(), top.resolve())        # the folder, from the repo's top
    prefix = "" if inside == "." else inside.rstrip("/") + "/"
    head = git("rev-parse", "--verify", "-q", "HEAD")
    listed = git_paths(git, directories=True)
    if listed.returncode:
        raise FolderLook("xframe could not list the folder's Git paths")
    entries = listed.stdout.split(b"\0", GIT_FILES + 1)
    if len(entries) > GIT_FILES + 1:
        return {"kind": "none", "root": str(folder), "files": {}, "over": True}
    files = {}
    for entry in entries:
        if not entry:
            continue
        name = os.fsdecode(entry[2:])
        if prefix and name.rstrip("/") + "/" == prefix:   # the whole job folder is untracked
            return {"kind": "none", "root": str(folder), "files": {}, "over": True}
        if name.startswith(prefix):
            if time.monotonic() >= deadline:
                raise FolderLook("xframe could not compare the folder's files in time")
            files[name[len(prefix):]] = _stat(top / name)
    home = Path(folder).resolve() == Path.home().resolve()
    if home:      # the home folder: its hidden top-level folders are other programs' own (.codex, .semgrep)
        files = {name: value for name, value in files.items() if not name.startswith(".")}
    return {"kind": "git", "root": str(folder), "head": head.stdout.decode("ascii").strip() if not head.returncode else None,
            "prefix": prefix, "top": str(top), "files": files,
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
            committed = _git(after["root"], "diff", "--name-only", "-z", "--no-ext-diff", "--no-textconv",
                             "--no-renames", "--ignore-submodules=all", before["head"], after["head"], "--", ".",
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
