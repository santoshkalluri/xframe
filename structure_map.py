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


def _readable(path):
    """A map is a readable regular file. A folder of that name is not one."""
    return os.path.isfile(path) and os.access(path, os.R_OK)


def _gave_nothing(pending):
    if pending is None or not pending.done():
        return False
    try:
        return pending.result() is None
    except Exception:  # noqa: BLE001 - a failed listing is a listing that gave nothing
        return True


@dataclass
class ProjectMap:
    root: Path
    index: Path | None
    listing: tuple = (None, None)  # Index stamp and its pending or completed list of tracked names.
    program: str | None = None     # The executable found when the map was discovered.
    scan: object = None            # Pending or completed newest change time of the tracked files.

    def present(self):
        """Both parts are still there: one look at each, cheap enough for every message."""
        return _readable(database(self.root)) and (
            self.program is None or os.access(self.program, os.X_OK))

    def prepare(self):
        """Prime Git's tracked names off the UI thread, outside turn guidance."""
        if self.index is not None:
            stamp = folder_snapshot._stat(self.index, strict=True)
            if stamp != self.listing[0] or _gave_nothing(self.listing[1]):      # a listing that timed out is tried again
                self.listing = stamp, _git_reader.submit(_tracked_paths, self.root) if stamp else None
            if self.listing[1] is not None:
                # A large folder cannot be dated inside a send. Date it here, for the next sends.
                self.scan = _git_reader.submit(_newest_change, self.listing[1])

    def _dated_earlier(self, newest, behind):
        scan = self.scan
        if newest and scan is not None and scan.done() and (changed := scan.result()) is not None:
            return behind if changed > newest else ""
        return " Map age not checked."

    def age_note(self, refresh):
        if self.index is None:
            return ""
        # On the send path only inspect timestamps. If the budget expires, say so.
        deadline = time.monotonic() + .002
        behind = f" The map may be behind. Refresh with “{refresh}”."
        unknown = " Map age not checked."      # no claim either way, and no push to rebuild
        stamp, pending = self.listing
        if stamp != folder_snapshot._stat(self.index, strict=True) or pending and not pending.done():
            return unknown
        tracked = pending.result() if pending else ()
        if tracked is None:
            return unknown
        newest = 0
        try:
            with os.scandir(database(self.root).parent) as files:
                for seen, file in enumerate(files):
                    if seen >= 64:      # the map folder holds a few files; anything else is not dated here
                        return unknown
                    if file.is_file(follow_symlinks=False):
                        newest = max(newest, file.stat(follow_symlinks=False).st_mtime_ns)
            for path in tracked:
                if time.monotonic() >= deadline:
                    return self._dated_earlier(newest, behind)
                try:
                    stamp = os.lstat(path)
                except FileNotFoundError:
                    continue
                if not stat.S_ISDIR(stamp.st_mode) and stamp.st_mtime_ns > newest:
                    return behind
        except OSError:
            return unknown
        return ""


def _newest_change(pending):
    tracked = pending.result()
    if tracked is None:
        return None
    newest = 0
    for path in tracked:
        try:
            stamp = os.lstat(path)
        except OSError:
            continue
        if not stat.S_ISDIR(stamp.st_mode):
            newest = max(newest, stamp.st_mtime_ns)
    return newest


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
        if (program := executable(search)) and _readable(database(root)):
            gitdir = trust._gitdir(repo) if repo else None
            return ProjectMap(root, gitdir / "index" if gitdir else None, program=program)
        break


_folders = OrderedDict()
_missing = {}      # folder key -> when a look last found no map
RECHECK = 3.0      # seconds: a map built while xframe is open is noticed on a later message, not after a restart


def discover(folder, path, *, refresh=False):
    """Turns use the session cache. An explicit listing checks this folder again."""
    key = (os.fspath(folder), path)
    if not refresh and key in _folders:
        known = _folders[key]
        if known.present() if known is not None else time.monotonic() - _missing.get(key, -RECHECK) < RECHECK:
            _folders.move_to_end(key)
            return known
    project = _find(*key)
    previous = _folders.get(key)
    if project and previous and (project.root, project.index) == (previous.root, previous.index):
        project = previous
    _folders[key] = project
    if project is None:
        _missing[key] = time.monotonic()
    else:
        _missing.pop(key, None)
    if len(_folders) > 128:
        _missing.pop(_folders.popitem(last=False)[0], None)
    return project


def prepare(folder, path):
    if project := discover(folder, tuple(path())):
        project.prepare()
