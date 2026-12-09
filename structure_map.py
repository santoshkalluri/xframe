"""Project map discovery and timestamp checks for the structure view and agent cues."""

from collections import OrderedDict
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
import os
from pathlib import Path
import shutil
import stat
import time

import folder_snapshot
import trust


def database(folder):
    return folder / ".engram" / "engram.db"


def map_file(folder):
    path = database(folder)
    if path.parent.is_symlink():
        raise ValueError("map directory unavailable")
    info = folder_snapshot._stat(path, strict=True)
    if info is not None and not stat.S_ISREG(info[4]):
        raise ValueError("map file unavailable")
    return path, info


def executable(path=None):
    return shutil.which("engram", path=path)


def lookup_command(program, db, operation, subject):
    depth = ["--depth", "3"] if operation == "impact" else []
    return [program, "--db", os.fspath(db), operation, *depth, "--", subject]


_git_reader = ThreadPoolExecutor(max_workers=1, thread_name_prefix="xframe-map-age")


def _tracked_paths(root):
    try:
        result = folder_snapshot.git_result(root, "ls-files", "--cached", "-z", "--", ".",
                                            deadline=time.monotonic() + 0.5)
    except folder_snapshot.FolderLook:
        return None
    if result.returncode == 0:
        return tuple(os.path.join(root, os.fsdecode(name)) for name in result.stdout.split(b"\0") if name)
    return None


@dataclass
class ProjectMap:
    root: Path
    index: Path | None
    listing: tuple = (None, None)  # Index stamp and its pending or completed list of tracked names.

    def prepare(self):
        """Prime Git's tracked names off the UI thread, outside turn guidance."""
        if self.index is not None:
            stamp = folder_snapshot._stat(self.index, strict=True)
            if stamp != self.listing[0]:
                self.listing = stamp, _git_reader.submit(_tracked_paths, self.root) if stamp else None

    def age_note(self, refresh):
        if self.index is None:
            return ""
        # On the send path only inspect timestamps. If the budget expires, say so.
        deadline = time.monotonic() + .002
        unknown = f" Map age unchecked. The map may be behind. Refresh with “{refresh}”."
        stamp, pending = self.listing
        if stamp != folder_snapshot._stat(self.index, strict=True) or pending and not pending.done():
            return unknown
        tracked = pending.result() if pending else ()
        if tracked is None:
            return unknown
        newest = 0
        try:
            with os.scandir(database(self.root).parent) as files:
                for file in files:
                    if time.monotonic() >= deadline:
                        return unknown
                    if file.is_file(follow_symlinks=False):
                        newest = max(newest, file.stat(follow_symlinks=False).st_mtime_ns)
            for path in tracked:
                if time.monotonic() >= deadline:
                    return unknown
                try:
                    stamp = os.lstat(path)
                except FileNotFoundError:
                    continue
                if not stat.S_ISDIR(stamp.st_mode) and stamp.st_mtime_ns > newest:
                    return f" The map may be behind. Refresh with “{refresh}”."
        except OSError:
            return unknown
        return ""


def _find(folder, path):
    folder = Path(folder)
    repo = trust.git_root(folder)
    for root in dict.fromkeys((folder, Path(repo) if repo else folder)):
        if root == Path.home():  # The home-level database is Engram's private catalog.
            continue
        try:
            if map_file(root)[1] is None:
                continue
        except ValueError:
            continue
        search = os.pathsep.join(os.path.join(folder, part) for part in path)
        if executable(search):
            gitdir = trust._gitdir(repo) if repo else None
            return ProjectMap(root, gitdir / "index" if gitdir else None)
        break


_folders = OrderedDict()


def discover(folder, path, *, refresh=False):
    """Turns use the session cache. An explicit listing checks this folder again."""
    key = (os.fspath(folder), path)
    if not refresh and key in _folders:
        _folders.move_to_end(key)
        return _folders[key]
    project = _find(*key)
    previous = _folders.get(key)
    if project and previous and (project.root, project.index) == (previous.root, previous.index):
        project = previous
    _folders[key] = project
    if len(_folders) > 128:
        _folders.popitem(last=False)
    return project


def prepare(folder, path):
    if project := discover(folder, tuple(path())):
        project.prepare()
