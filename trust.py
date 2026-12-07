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
import stat
import threading
import time

RUNS = "runs"        # can run commands or change permissions: bound by a yes
TEXT = "text"        # instruction text: listed, not bound
MAX_FILES = 20000                  # past these, the config cannot be bound: it asks every time
MAX_BYTES = 256 * 1024 * 1024
MAX_SECONDS = 5.0
CONTAINERS = (".claude", ".codex", ".agents")
MAX_FILE_LINES = 100               # file names listed per item; the rest is counted (all are bound)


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


def _gitdir(root):
    """The git directory of a working tree root: its .git folder, or where a .git file points."""
    dot = Path(root) / ".git"
    if dot.is_dir():
        return dot
    try:
        line = read_text(dot, 4096).strip()
    except OSError:
        return None
    if not line.startswith("gitdir:"):
        return None
    target = Path(line[len("gitdir:"):].strip())
    return Path(real(target if target.is_absolute() else Path(root) / target))


def linked_trees(folder):
    """Other working trees whose config an agent started in `folder` can reach through git:
    for a linked worktree its main checkout (.git file -> gitdir -> commondir); for a
    submodule its superproject (gitdir inside <super>/.git/modules/). Measured with Claude
    2.1.331 (tools/reality_check.py --levels): started in a worktree it loads the main
    checkout's .claude/commands, agents and skills."""
    out, todo, seen = [], [git_root(folder)], set()
    while todo:
        root = todo.pop()
        if not root or root in seen:
            continue
        seen.add(root)
        gitdir = _gitdir(root)
        if gitdir is None or (Path(root) / ".git").is_dir():
            continue
        common = gitdir
        try:
            pointer = read_text(gitdir / "commondir", 4096).strip()
            common = Path(real(Path(pointer) if Path(pointer).is_absolute() else gitdir / pointer))
        except OSError:
            pass
        tree = None
        if common.name == ".git" and common != gitdir:
            tree = str(common.parent)                       # a worktree's main checkout
        else:
            parts = gitdir.parts
            if "modules" in parts:                          # <super>/.git/modules/<name>
                index = len(parts) - 1 - parts[::-1].index("modules")
                if index > 0 and parts[index - 1] == ".git":
                    tree = str(Path(*parts[:index - 1]))
        if tree and tree not in out and real(tree) != real(root):
            out.append(tree)
            todo.append(git_root(tree))
    return out


def levels(folder):
    """Every folder whose agent config can reach a turn started in `folder`: the folder and
    EVERY parent up to / (not only up to a git root: Claude loads .claude/commands, agents
    and skills from parents of a folder that is in no repository), plus the main checkout
    of a worktree or the superproject of a submodule and their parents. Over-listing is
    harmless (a question too many); under-listing is a hole. The user's own level is not
    included."""
    out = []
    for start in (folder, *linked_trees(folder)):
        for level in chain(start):
            if level not in out:
                out.append(level)
    return out


def agent_home(agent):
    variable, default = ("CLAUDE_CONFIG_DIR", ".claude") if agent == "claude" else ("CODEX_HOME", ".codex")
    return Path(os.environ.get(variable) or Path.home() / default).expanduser()


def config_boxes(level, agent):
    names = CONTAINERS[:1] if agent == "claude" else CONTAINERS[1:]
    return tuple(level / name for name in names)


def project_instructions(level, agent, *, in_config=True):
    if agent == "claude":
        root = (level / "CLAUDE.md", level / "CLAUDE.local.md")
        return (*root, config_boxes(level, agent)[0] / "CLAUDE.md") if in_config else root
    return (level / "AGENTS.override.md", level / "AGENTS.md")


def guidance_levels(folder, agent):
    return levels(folder) if agent == "claude" else project_chain(folder)


def global_instructions(agent):
    home = agent_home(agent)
    if agent == "codex":
        return project_instructions(home, agent)
    return (home / "CLAUDE.md",)


def codex_trust_key(folder):
    """The folder Codex writes as trusted when a conversation starts in `folder`. Measured with
    codex 0.167.0 (tools/reality_check.py --codex-trust): the checkout root holding the
    repository's .git folder, from any subfolder; for a linked worktree the MAIN checkout;
    inside a submodule the start folder itself; nothing outside a repository. That is,
    the parent of git's common directory when it is a .git folder, else the start folder."""
    root = git_root(folder)
    if root is None:
        return None
    gitdir = _gitdir(root)
    if gitdir is None:
        return real(folder)
    common = gitdir
    try:
        pointer = read_text(gitdir / "commondir", 4096).strip()
        common = Path(real(Path(pointer) if Path(pointer).is_absolute() else gitdir / pointer))
    except OSError:
        pass
    return str(common.parent) if common.name == ".git" else real(folder)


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


# -- reading a folder an attacker may have shaped ---------------------------
# A carried folder can hold a symlink loop, a huge tree, a FIFO or a device named like
# config. Nothing here may hang: folders are walked with each real folder visited once (a
# loop ends), only regular files are ever opened (O_NONBLOCK, checked again after the
# open), and the walk stops at the limits above.

class NotRegular(OSError):
    """A FIFO, socket or device where a file was expected: never opened for reading."""


def special_kind(mode):
    return ("FIFO" if stat.S_ISFIFO(mode) else "socket" if stat.S_ISSOCK(mode) else
            "device" if stat.S_ISCHR(mode) or stat.S_ISBLK(mode) else "special file")


def _open_regular(path):
    """A file descriptor for a regular file, never blocking: a FIFO or device raises NotRegular
    without being opened for reading (and if one is swapped in after the check, the open does
    not wait for a writer and the second check refuses it)."""
    info = os.stat(path)
    if not stat.S_ISREG(info.st_mode):
        raise NotRegular(f"{special_kind(info.st_mode)}, not a file")
    fd = os.open(path, os.O_RDONLY | os.O_NONBLOCK | getattr(os, "O_CLOEXEC", 0) | getattr(os, "O_NOCTTY", 0))
    try:
        opened = os.fstat(fd)
        if not stat.S_ISREG(opened.st_mode):
            raise NotRegular(f"{special_kind(opened.st_mode)}, not a file")
        return fd, opened
    except BaseException:
        os.close(fd)
        raise


def read_bytes(path, limit=None):
    """The bytes of a regular file (at most `limit`). Raises OSError (NotRegular for a FIFO or
    device). Never blocks on a special file."""
    fd, _ = _open_regular(path)
    try:
        chunks, total = [], 0
        while limit is None or total < limit:
            chunk = os.read(fd, 1 << 20 if limit is None else min(1 << 20, limit - total))
            if not chunk:
                break
            chunks.append(chunk)
            total += len(chunk)
        return b"".join(chunks)
    finally:
        os.close(fd)


def why_unreadable(path, agent):
    """The plain reason a config file could not be read, for the /trust screen."""
    try:
        info = os.stat(path)
        if not stat.S_ISREG(info.st_mode):
            return f"(a {special_kind(info.st_mode)}, never opened by XFRAME: {agent} may still try to load it)"
        read_bytes(path, 1)
    except OSError as exc:
        return f"(cannot be read: {exc.strerror or exc}; {agent} may still try to load it)"
    return f"(not valid: {agent} will still try to load it)"


def read_text(path, limit=None):
    return read_bytes(path, limit).decode(errors="replace")


def line_count(path):
    """"N lines", or why it cannot be counted."""
    try:
        fd, _ = _open_regular(path)
    except NotRegular as exc:
        return f"({exc.strerror or exc})"
    except OSError:
        return "(unreadable)"
    try:
        count = 0
        while chunk := os.read(fd, 1 << 20):
            count += chunk.count(b"\n")
    except OSError:
        return "(unreadable)"
    finally:
        os.close(fd)
    return f"{count} line{'s' if count != 1 else ''}"


def walk(top, limit=None):
    """[(path, kind)] for everything under the folder `top`, in a fixed order: kind is "file"
    (a regular file), "special" (FIFO, socket, device), "missing" (a broken link),
    "unreadable" (a folder that cannot be listed) or "seen" (a folder already walked through
    another link: a symlink loop ends here). Symlinked folders are followed once each.
    Returns None past `limit` entries (default MAX_FILES)."""
    limit = MAX_FILES if limit is None else limit
    out, visited, stack = [], set(), [str(top)]
    while stack:
        base = stack.pop()
        try:
            info = os.stat(base)
            key = (info.st_dev, info.st_ino)
            if key in visited:
                out.append((base, "seen"))
                continue
            visited.add(key)
            if len(out) + len(visited) > limit:       # folders count too: a million empty ones
                return None
            with os.scandir(base) as entries:
                listed = sorted(entries, key=lambda e: e.name)
        except OSError:
            out.append((base, "unreadable"))
            continue
        folders = []
        for entry in listed:
            path = os.path.join(base, entry.name)
            try:
                if entry.is_dir():                    # follows a link to a folder
                    folders.append(path)
                    continue
                mode = os.stat(path).st_mode          # follows a link to a file
                out.append((path, "file" if stat.S_ISREG(mode) else "special"))
            except OSError:
                out.append((path, "missing"))
            if len(out) > limit:
                return None
        stack.extend(reversed(folders))
    return out


def list_container(path):
    """The entries of a config folder (sorted Paths), None when there is nothing by that name,
    or a sentence when the name is taken by something else (a file, a FIFO, a broken link)
    or the folder cannot be listed. Never blocks."""
    try:
        info = os.stat(path)
    except FileNotFoundError:
        return None if not os.path.islink(path) else "a broken link (Claude or Codex may still look there)"
    except OSError as exc:
        return f"cannot be checked ({exc.strerror or exc})"
    if not stat.S_ISDIR(info.st_mode):
        kind = "file" if stat.S_ISREG(info.st_mode) else special_kind(info.st_mode)
        return f"a {kind} where a config folder is expected (never opened by XFRAME)"
    try:
        return sorted(Path(path).iterdir())
    except OSError as exc:
        return f"a folder that cannot be listed ({exc.strerror or exc}): its content is unknown"


# Content hashes of files already read, reused only while a file's stat is unchanged and
# the read happened well after its last change (a write in the same clock tick as the read
# would leave the stat equal: such a file is read again next time).
_hashes = {}
_hashes_lock = threading.Lock()
SETTLED = 2.0


def _content_hash(path, info):
    """sha256 of a regular file's content (from the cache while the file is unchanged)."""
    signature = (info.st_dev, info.st_ino, info.st_mode, info.st_size, info.st_mtime_ns, info.st_ctime_ns)
    with _hashes_lock:
        cached = _hashes.get(path)
    if cached and cached[0] == signature and cached[2] - max(info.st_mtime_ns, info.st_ctime_ns) / 1e9 > SETTLED:
        return cached[1]
    read_at = time.time()
    fd, opened = _open_regular(path)
    try:
        if (opened.st_dev, opened.st_ino) != (info.st_dev, info.st_ino):
            read_at = 0                               # swapped between stat and open: never reuse
        digest = hashlib.sha256()
        while chunk := os.read(fd, 1 << 20):
            digest.update(chunk)
    finally:
        os.close(fd)
    value = digest.hexdigest()
    with _hashes_lock:
        if len(_hashes) > 4 * MAX_FILES:
            _hashes.clear()
        _hashes[path] = (signature, value, read_at)
    return value


def fingerprint(items, why=None):
    """A hash of everything in group "runs" (folders: every file inside, through symlinks),
    complete. None when it is too large to hash in reasonable time: such config cannot
    be bound, so it asks every time. Blocking (stat of every file, reads of changed ones):
    run it in a thread, never on the screen's loop. Unchanged files are not read again.
    `why`, a list, gets the plain reason when it gives up."""
    def give_up(reason):
        if why is not None:
            why.append(reason)
        return None

    digest = hashlib.sha256()
    started = time.monotonic()
    files = total = 0
    for item in sorted((i for i in items if i.group == RUNS), key=lambda i: i.path):
        digest.update(b"item\0" + item.path.encode(errors="surrogateescape") + b"\0")
        target = real(item.path)
        if os.path.isdir(target):
            entries = walk(target, MAX_FILES - files)
            if entries is None:
                return give_up(f"more than {MAX_FILES:,} files and folders (in {item.path} and the items "
                               f"before it)")
        else:
            try:
                mode = os.stat(target).st_mode
                entries = [(target, "file" if stat.S_ISREG(mode) else "special")]
            except OSError:
                entries = [(target, "missing")]
        for path, kind in entries:
            files += 1
            if files > MAX_FILES:
                return give_up(f"more than {MAX_FILES:,} files and folders (in {item.path} and the items "
                               f"before it)")
            if time.monotonic() - started > MAX_SECONDS:
                return give_up(f"more than {MAX_SECONDS:.0f} s to read")
            digest.update(path.encode(errors="surrogateescape") + b"\0" + kind.encode() + b"\0")
            if kind != "file":
                continue
            try:
                info = os.stat(path)
                total += info.st_size
                if total > MAX_BYTES:
                    return give_up(f"more than {MAX_BYTES // (1 << 20)} MB")
                digest.update(_content_hash(path, info).encode())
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
        text = read_text(path, 1 << 20)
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


def value_text(value):
    """A setting's value as shown on the trust screen: JSON, secrets redacted, never cut."""
    import json
    import redact
    text = value if isinstance(value, str) else json.dumps(value, ensure_ascii=False, sort_keys=True)
    return redact.text(text)


def flat(value, prefix=""):
    """[(dotted key, value)] for a nested table: every leaf a file sets (lists stay whole)."""
    if isinstance(value, dict) and value:
        out = []
        for key in sorted(value, key=str):
            out.extend(flat(value[key], f"{prefix}.{key}" if prefix else str(key)))
        return out
    return [(prefix, value)]


def unknown_lines(data, known, safe, agent):
    """Every key of a settings file that the caller did not handle itself, with its value:
    `safe` ones as plain information, anything else as able to run commands (XFRAME does
    not know what it does, so it is never counted as harmless)."""
    lines = []
    for key in sorted(set(data) - set(known), key=str):
        for name, value in flat(data[key], str(key)):
            if key in safe:
                lines.append(("info", f"sets {name} = {value_text(value)}"))
            else:
                lines.append(("runs", f"sets {name} = {value_text(value)} (not known to XFRAME: treated as "
                                      f"able to run commands or change what {agent} may do)"))
    return lines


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
        reason = f" ({unbindable})" if isinstance(unbindable, str) else ""
        lines.append(("effect", f"The config here is too large for XFRAME to check for changes{reason}, so a yes "
                                "counts for one turn and the question comes back before every message (short, "
                                "after this once). To stop it: move what is not agent config out of the "
                                "folders listed below, or accept it in the agent's own terminal (ctrl+t) if "
                                "that records every folder listed below."))
    if root and root != folder:
        lines.append(("note", one_line(f"inside the git repository {shown(root)}")))
    carried = any(items for _, items, _ in report)
    if not carried and any(effect for _, _, effect in report):
        lines.append(("effect", "Nothing here carries agent config: no agent loads anything from this folder. "
                                "The only reason to ask is the agent's own trust record, below."))
    order = {"runs": 0, "perm": 1, "file": 2, "info": 3, "name": 4}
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
            names = [d for d in details if d[0] == "name"]
            files = [d for d in details if d[0] == "file"]
            shown_names = shown_files = 0
            for kind, text in details:
                if kind == "name":                # only file names in a folder are ever counted
                    shown_names += 1
                    if shown_names > 6:
                        continue
                if kind == "file":
                    shown_files += 1
                    if shown_files > MAX_FILE_LINES:
                        continue
                lines.append(("danger" if kind in ("runs", "perm", "file") else "detail", full(text)))
            if len(files) > MAX_FILE_LINES:
                lines.append(("danger", f"+{len(files) - MAX_FILE_LINES} more files that may be run (names only: "
                                        f"the yes covers the content of every one)"))
            if len(names) > 6:
                lines.append(("more", f"+{len(names) - 6} more file names (Markdown text; every setting and "
                                      f"every command is listed above)"))
        if effect:
            lines.append(("effect", one_line(effect)))
    if carried:
        lines.append(("note", "A turn loads all of this without asking. Trust only folders whose contents you "
                              "know. A change to anything that can run commands asks again; instruction text "
                              "does not."))
    else:
        lines.append(("note", "A yes lets the first conversation start here, and the agent then writes the "
                              "trust record described above into your own config."))
    return lines


def config_snapshot(adapter, folder):
    """The files listed by /trust, including the content behind a symbolic link."""
    from redact import terminal
    from textsafe import one_line

    root = real(folder)
    snapshot = {}
    bytes_read = 0
    deadline = time.monotonic() + MAX_SECONDS
    for item in adapter.project_files(root):
        target = real(item.path)
        entries = walk(target, MAX_FILES - len(snapshot)) if os.path.isdir(target) else [(target, "file")]
        if entries is None:
            return None
        for path, kind in entries:
            if kind != "file":
                continue
            if len(snapshot) >= MAX_FILES or time.monotonic() >= deadline:
                return None
            logical = os.path.join(item.path, os.path.relpath(path, target)) if path != target else item.path
            logical = os.path.normpath(logical)
            name = os.path.relpath(logical, root) if logical.startswith(root + os.sep) else logical
            name = one_line(terminal(name))
            try:
                info = os.stat(path)
                if not stat.S_ISREG(info.st_mode):
                    continue
                bytes_read += info.st_size
                if bytes_read > MAX_BYTES:
                    return None
                digest = _content_hash(path, info)
            except OSError:
                digest = ""
            identity = hashlib.sha256(os.fsencode(logical)).hexdigest()
            target_id = hashlib.sha256(os.fsencode(real(path))).hexdigest()
            snapshot[identity] = [name, target_id, digest]
    return snapshot


CONFIG_CHANGE_PREFIX = "changed since "


def config_notice(name, previous, current):
    if previous is None or current is None:
        return ""
    changed = {
        (current.get(key) or previous[key])[0]
        for key in current.keys() | previous.keys() if current.get(key) != previous.get(key)
    }
    if not changed:
        return ""
    prefix = f"{CONFIG_CHANGE_PREFIX}{name}'s last turn here: "
    names = sorted(changed, key=lambda path: (path.startswith("."), path.casefold()))
    return short(prefix + ", ".join(names), 130)
