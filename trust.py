"""Folder trust: what agent config a folder carries, and whether the user approved it.

The question is "does the folder the agent will run in carry agent config the user has
not approved?", not "is a folder recorded as trusted". The adapters say what their agent
really loads because of where it runs (measured with tools/reality_check.py); this
module holds the agent-neutral rules:

- Carried config is found by the NAME of its container (any `.claude/`, `.codex/`,
  `.agents/` folder, `.mcp.json`, instruction files and the files they import), never by
  a list of known files: unknown files inside those folders count. The user's own
  top level (the home folder itself) and the agents' own config homes are not carried by
  any project.
- No carried config: no question (except an agent side effect that changes the user's
  own agent config, which still asks).
- Carried config: a turn needs approval, either XFRAME's own /trust yes bound to that
  config, or the agent's own record for exactly every folder that carries it (where its
  own dialog was accepted). A record for a parent or a git root never approves config
  that sits in a different folder below it.
- What a yes is bound to: the content of everything that can run commands or change
  permissions (group "runs": settings, hooks, MCP config, skills, commands, agents,
  plugins, anything unknown in a container), complete. Plain instruction text (group
  "text") is listed but not bound: once a project is trusted any file in it can carry
  text to the agent, so asking again on a text edit protects nothing.
- Paths are compared as resolved real paths. A symlinked config folder or file is
  config: the screen says where it points and the hash covers the target's content.
"""

from dataclasses import dataclass, field
import hashlib
import os
from pathlib import Path
import time

RUNS = "runs"        # can run commands or change permissions: bound by a yes
TEXT = "text"        # instruction text: listed, not bound
MAX_FILES = 20000                  # past these, the config cannot be bound: it asks every time
MAX_BYTES = 256 * 1024 * 1024
MAX_SECONDS = 5.0
CONTAINERS = (".claude", ".codex", ".agents")


@dataclass
class Item:
    """One carried config file or folder."""
    path: str                       # where it is (may be a symlink)
    label: str                      # e.g. "project settings", "instructions"
    details: list = field(default_factory=list)   # [(kind, text)]: kind "runs", "perm", "info"
    group: str = RUNS
    carrier: str = ""               # the folder that carries it
    target: str = ""                # where a symlink points, when it is one

    def __post_init__(self):
        if not self.carrier:
            self.carrier = os.path.dirname(self.path)
        if not self.target and real(self.path) != os.path.abspath(self.path):
            self.target = real(self.path)         # a symlink on the way: say where it really is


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


def users_own_levels():
    """Folders whose config is the user's own setup, never carried by a project below them:
    the home folder itself (its ~/.claude, ~/.codex, ~/CLAUDE.md are the agents' user-level
    config, loaded everywhere by design)."""
    return {real(Path.home())}


def chain(folder, top=None):
    """folder and its parents up to and including top (to / when top is None), real paths,
    without the user's own levels."""
    skip = users_own_levels()
    current = Path(real(folder))
    out = []
    for candidate in (current, *current.parents):
        if str(candidate) not in skip:
            out.append(candidate)
        if top is not None and str(candidate) == real(top):
            break
    return out


def project_chain(folder):
    """The folder up to its git root (only the folder when it is not in a repository)."""
    return chain(folder, git_root(folder) or folder)


def covered_exactly(carriers, recorded):
    """An agent's own record approves carried config only when it names exactly every
    folder that carries it. Never a parent, never a git root standing in for a subfolder."""
    recorded = {real(path) for path in recorded}
    return bool(carriers) and all(real(c) in recorded for c in carriers)


def identity(folder):
    """Changes when the folder is replaced by another one (renamed away, recreated)."""
    try:
        info = os.stat(real(folder))
    except OSError:
        return ""
    return f"{info.st_dev}:{info.st_ino}"


def fingerprint(items):
    """A hash of everything in group "runs" (folders: every file inside, through symlinks),
    complete. None when it is too large to hash in reasonable time: such config cannot
    be bound, so it asks every time."""
    digest = hashlib.sha256()
    started = time.monotonic()
    files = total = 0
    for item in sorted((i for i in items if i.group == RUNS), key=lambda i: i.path):
        digest.update(b"item\0" + item.path.encode(errors="surrogateescape") + b"\0")
        target = Path(real(item.path))
        if target.is_dir():
            paths = []
            for base, dirs, names in os.walk(target, followlinks=True):
                dirs.sort()
                paths.extend(Path(base) / name for name in sorted(names))
                if len(paths) > MAX_FILES:
                    return None
        else:
            paths = [target]
        for path in paths:
            files += 1
            if files > MAX_FILES or time.monotonic() - started > MAX_SECONDS:
                return None
            digest.update(str(path).encode(errors="surrogateescape") + b"\0")
            try:
                with open(path, "rb") as handle:
                    while chunk := handle.read(1 << 20):
                        total += len(chunk)
                        if total > MAX_BYTES:
                            return None
                        digest.update(chunk)
            except OSError as exc:
                digest.update(f"unreadable:{exc.errno}".encode())
    return digest.hexdigest()


def imports(path, depth=0, seen=None):
    """Files an instruction file pulls in with @path (as Claude does), recursively."""
    import re
    seen = seen if seen is not None else set()
    out = []
    if depth > 4:
        return out
    try:
        text = Path(path).read_text(errors="replace")
    except OSError:
        return out
    for match in re.finditer(r"(?:^|\s)@((?:~|\.{1,2})?/?[^\s`'\"]+)", text):
        name = match.group(1)
        candidate = Path(os.path.expanduser(name)) if name.startswith("~") else Path(path).parent / name
        resolved = real(candidate)
        if resolved in seen or not os.path.isfile(resolved):
            continue
        seen.add(resolved)
        out.append(str(candidate))
        out.extend(imports(resolved, depth + 1, seen))
    return out


def short(text, limit=90):
    from textsafe import one_line
    return one_line(text, limit)


def full(text):
    """A command shown in full: cleaned, on one logical line, never cut (the screen wraps)."""
    from textsafe import one_line
    return one_line(text)


def report_lines(folder, report, state=None, unbindable=False):
    """The /trust screen as (kind, text) lines, shared by the app and line mode. Things that
    run commands come first, then permissions, then the rest; commands are never cut and
    nothing that runs or changes permissions is ever folded into "+N more"."""
    from textsafe import one_line
    folder = real(folder)
    home = os.path.expanduser("~")
    root = git_root(folder)

    def shown(path):
        if path == folder or path.startswith(folder + os.sep) or (
                root and (path == root or path.startswith(root + os.sep))):
            return os.path.relpath(path, folder)
        return "~" + path[len(home):] if path.startswith(home + os.sep) else path

    lines = [("title", "trust this folder for interactive turns?"), ("path", one_line(folder))]
    if state == "changed":
        lines.append(("effect", "What can run commands here changed since you said yes; this is what it is now."))
    elif state == "replaced":
        lines.append(("effect", "This is not the folder you trusted (it was replaced or moved)."))
    if unbindable:
        lines.append(("effect", "The config here is too large to check for changes, so a yes counts for one "
                                "turn and it asks again every time."))
    if root and root != folder:
        lines.append(("note", one_line(f"inside the git repository {shown(root)}")))
    order = {"runs": 0, "perm": 1, "info": 2}
    for name, items, effect in report:
        lines.append(("agent", one_line(name)))
        if not items:
            lines.append(("none", "carries no config for it"))
        for item in sorted(items, key=lambda i: (i.group != RUNS, i.path)):
            where = one_line(shown(item.path))
            if item.target:
                where += f" -> {one_line(item.target)}"
            tag = "" if item.group == RUNS else ", text only: listed, not bound"
            lines.append(("item", f"{where}  ({one_line(item.label)}{tag})"))
            details = sorted(item.details, key=lambda d: order.get(d[0], 3))
            info = [d for d in details if d[0] == "info"]
            for kind, text in details:
                if kind == "info" and info.index((kind, text)) >= 6:
                    continue
                lines.append(("danger" if kind in ("runs", "perm") else "detail", full(text)))
            if len(info) > 6:
                lines.append(("more", f"+{len(info) - 6} more names (nothing that runs commands is hidden)"))
        if effect:
            lines.append(("effect", one_line(effect)))
    lines.append(("note", "A turn loads all of this without asking. Trust only folders whose contents you know. "
                          "A change to anything that can run commands asks again; instruction text does not."))
    return lines
