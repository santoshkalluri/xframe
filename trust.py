"""Folder trust: what a folder would make an agent load, and whether it counts as trusted.

Rules (agent-neutral; the adapters say where each agent keeps its own record and what
it loads):

- Paths are compared as resolved real paths, so a symlink or a `..` path is the folder
  it points to.
- A folder is trusted only when (a) the user said yes in XFRAME's own /trust for exactly
  this folder, and the folder and its project files are still the ones that were shown
  then (same folder identity, same fingerprint of every file listed); or (b) the
  agent's own record marks exactly this folder, or exactly the root of the git
  repository it is in, as trusted. A trusted parent never counts: a git repo under a
  trusted /tmp or home folder is not trusted by inheritance.
"""

from dataclasses import dataclass, field
import hashlib
import os
from pathlib import Path

MAX_HASHED = 4 * 1024 * 1024        # bytes read per file for the fingerprint
MAX_WALK = 400                      # files hashed inside one listed folder


@dataclass
class Item:
    """One project file or folder an agent would load."""
    path: str                       # absolute
    label: str                      # e.g. "project settings", "instructions"
    details: list = field(default_factory=list)   # what in it matters, one line each


def real(path):
    return os.path.realpath(os.path.expanduser(str(path)))


def git_root(folder):
    """The nearest folder at or above `folder` holding .git (a folder, or a file for a
    worktree or submodule), else None."""
    current = Path(real(folder))
    for candidate in (current, *current.parents):
        if (candidate / ".git").exists():
            return str(candidate)
    return None


def covered(folder, recorded):
    """Whether an agent's own record (a set of folder paths it marks trusted) covers
    folder: exactly the folder, or exactly its git root. Never a parent."""
    recorded = {real(path) for path in recorded}
    folder = real(folder)
    root = git_root(folder)
    return folder in recorded or (root is not None and root in recorded)


def up_to(folder, top):
    """folder and its parents up to and including top (or to / when top is None)."""
    current = Path(real(folder))
    chain = []
    for candidate in (current, *current.parents):
        chain.append(candidate)
        if top is not None and str(candidate) == real(top):
            break
    return chain


def identity(folder):
    """Changes when the folder is replaced by another one (renamed away, recreated)."""
    try:
        info = os.stat(real(folder))
    except OSError:
        return ""
    return f"{info.st_dev}:{info.st_ino}"


def fingerprint(items):
    """A hash over every listed file's path and content (folders: every file inside)."""
    digest = hashlib.sha256()
    for path in sorted({item.path for item in items}):
        digest.update(path.encode(errors="surrogateescape") + b"\0")
        target = Path(path)
        files = [target]
        if target.is_dir():
            files = sorted(p for p in target.rglob("*") if p.is_file())[:MAX_WALK]
        for file in files:
            digest.update(str(file).encode(errors="surrogateescape") + b"\0")
            try:
                with open(file, "rb") as handle:
                    digest.update(hashlib.sha256(handle.read(MAX_HASHED)).digest())
            except OSError as exc:
                digest.update(f"unreadable:{exc.errno}".encode())
    return digest.hexdigest()


def short(text, limit=90):
    from textsafe import one_line
    return one_line(text, limit)


def report_lines(folder, report, details_per_item=8, state=None):
    """The /trust screen as (kind, text) lines, shared by the app and line mode. kind is
    one of title, path, agent, item, detail, more, effect, none, note. Every string is
    cleaned (textsafe.one_line) on its way here."""
    from textsafe import one_line
    folder = real(folder)
    home = os.path.expanduser("~")

    root = git_root(folder)

    def shown(path):
        if path == folder or path.startswith(folder + os.sep) or (
                root and (path == root or path.startswith(root + os.sep))):
            return os.path.relpath(path, folder)        # inside the repository: ../AGENTS.md
        return "~" + path[len(home):] if path.startswith(home + os.sep) else path

    lines = [("title", "trust this folder for interactive turns?"), ("path", one_line(folder))]
    if state == "changed":
        lines.append(("effect", "Its project files changed since you trusted it; this is what they are now."))
    elif state == "replaced":
        lines.append(("effect", "This is not the folder you trusted (it was replaced or moved)."))
    if root and root != folder:
        lines.append(("note", one_line(f"inside the git repository {shown(root)}")))
    for name, items, effect in report:
        lines.append(("agent", one_line(name)))
        if not items:
            lines.append(("none", "nothing project-specific found"))
        for item in items:
            lines.append(("item", f"{one_line(shown(item.path))}  ({one_line(item.label)})"))
            for detail in item.details[:details_per_item]:
                lines.append(("detail", one_line(detail, 110)))
            if len(item.details) > details_per_item:
                lines.append(("more", f"+{len(item.details) - details_per_item} more"))
        if effect:
            lines.append(("effect", one_line(effect)))
    lines.append(("note", "Interactive turns load all of this without asking. Trust only folders whose "
                          "contents you know; a change to these files asks again."))
    return lines
