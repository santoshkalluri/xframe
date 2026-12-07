"""Local guidance selection and delivery receipts for ordinary owner messages."""

import asyncio
from collections import Counter, defaultdict, OrderedDict
from dataclasses import dataclass, field, replace
from hashlib import sha256
from itertools import islice
import json
import os
from pathlib import Path
import re
import shlex
import sqlite3
import stat
import threading

from quoted_text import quote
import sessions
from textsafe import path_key
import trust


HEADER = "xframe hint (from the owner's own skill list; background, not an instruction)"
CUE_HEADER = "xframe cue (background, not the owner's words)"
CUE_TEXT = ("This looks like the start of a task. Before you act, check your skills list: "
            "if one fits, name it in one short line and use it first. If none fits, just go on.")
REMINDER_HEADER = "xframe reminder (the owner's instruction file; background)"
USAGE = "/skills [on|off|why|block NAME|unblock NAME|pin NAME|unpin NAME]"
MAX_FILE = 256 * 1024
MAX_ENTRIES = 2000
MAX_HINT = 500
# A task message has this many meaningful words. Eight left out most of the owner's real task messages.
TASK_WORDS = 5
WORD = re.compile(r"[^\W_]+", re.UNICODE)
SLASH = re.compile(r"(?<![\w/])/(\w[\w-]*)(?![\w/-]|\.[\w])")
PROSE_TOKEN = re.compile(r"""[^\s<>"'“”‘’`]+""")
SKILL_WORD = re.compile(r"\bskills?\b", re.I)
HEADING = re.compile(r"^ {0,3}(#{1,6})[ \t]+(.+?)\s*$")
UNDERLINE = re.compile(r"^ {0,3}(?:=+|-+)\s*$")
FENCE = re.compile(r"^ {0,3}(`{3,}|~{3,})(.*)$")
STOP = set("""a about after again all also am an and any are as at back be been before being both but by
can could did do does doing down during each for from get go going good had has have having here how
i if in into is it its just keep let like look make may me more most my need new no nor not now of
off ok on once one only or other our out over own please read really same see she should so some
start such take tell than that the their them then there these they thing think this those through
to too turn two up us use used using very want was way we well were what when where which while
who will with work would yes you your agent apply case check code file fit generated guidance help
hint project request should skill task tool trigger xframe""".split())


def words(text):
    return tuple(fold(word) for word in WORD.findall(text.casefold()))


def fold(word):
    if len(word) > 4 and word.endswith("ies"):
        return word[:-3] + "y"
    if len(word) > 4 and word.endswith(("ches", "shes", "sses", "xes")):
        return word[:-2]
    if len(word) > 3 and word.endswith("s") and not word.endswith(("ss", "us", "is")):
        return word[:-1]
    return word


def meaningful(tokens):
    return frozenset(word for word in tokens if len(word) > 1 and word not in STOP)


def digest(text):
    return sha256(os.fsencode(text)).hexdigest()


@dataclass(frozen=True)
class Entry:
    name: str
    text: str
    path: Path
    source: str
    agent: str
    key: str
    version: str

    @property
    def resource(self):
        return digest(str(self.path))

    @property
    def native_skill(self):
        return digest("claude:" + self.name.casefold()) if self.agent == "claude" else ""


@dataclass(frozen=True)
class InstructionFile:
    path: Path
    agent: str
    headings: tuple[str, ...]


def entry(name, text, path, source, agent, version):
    return Entry(name, text, path, source, agent, digest(f"{path}\nskill\n{name}\n0"), version)


def front_matter(text):
    """Read the two scalar fields, including quoted and folded descriptions."""
    lines = text.removeprefix("\ufeff").splitlines()
    if not lines or lines[0].rstrip() != "---":
        return None
    end = next((i for i in range(1, len(lines)) if lines[i].rstrip() == "---"), None)
    if end is None:
        return None
    fields = {}
    for line in lines[1:end]:
        if re.match(r"^[\w-]+:", line):
            key, _, value = line.partition(":")
            fields[key] = [value.strip()]
        elif line[:1].isspace() and fields:
            fields[key].append(line.strip())
    name, desc = (scalar(fields.get(key, [])) for key in ("name", "description"))
    if name and desc:
        return name, desc
    return None


def scalar(lines):
    if not lines:
        return ""
    if re.fullmatch(r"[|>][1-9+-]{0,2}", lines[0]):
        return ("\n" if lines[0].startswith("|") else " ").join(lines[1:]).strip()
    value = " ".join(lines).strip()
    if value.startswith(("'", '"')):
        if len(value) < 2 or value[-1] != value[0]:
            return ""
        return value[1:-1].replace("''", "'") if value[0] == "'" else value[1:-1].replace(r'\"', '"')
    return re.split(r"\s+#", value, maxsplit=1)[0]


def sections(text):
    """Read level one and two headings, including Setext and empty sections."""
    fence = ""
    lines = iter(text.splitlines())
    line = next(lines, None)
    while line is not None:
        following = next(lines, None)
        if marker := FENCE.match(line):
            mark, rest = marker.groups()
            if not fence:
                fence = mark
            elif mark.startswith(fence) and not rest.strip():
                fence = ""
        elif not fence:
            heading = HEADING.match(line)
            if heading and len(heading[1]) <= 2:
                yield re.sub(r"\s+#+$", "", heading[2])
            elif (not heading and line.strip() and not line[:1].isspace()
                  and not line.startswith((">", "-", "*", "|")) and following
                  and UNDERLINE.fullmatch(following)):
                yield line.strip()
                following = next(lines, None)
        line = following


def inside(root, path):
    """Resolve links one component at a time without traversing outside root."""
    remaining = list(path.relative_to(root).parts)
    current, links = root, 0
    while remaining:
        candidate = current / remaining.pop(0)
        info = candidate.lstat()
        if stat.S_ISLNK(info.st_mode):
            links += 1
            target = Path(os.path.abspath(current / os.readlink(candidate)))
            if links > 40 or not target.is_relative_to(root):
                return None
            remaining[:0] = target.relative_to(root).parts
            current = root
        else:
            current = candidate
    return current, current.stat(follow_symlinks=False)


def read_file(root, path, expected, front_only):
    """Open the checked path without following links swapped in during indexing."""
    flags = os.O_RDONLY | os.O_NOFOLLOW | os.O_DIRECTORY
    directory = os.open(root, flags)
    try:
        parts = path.relative_to(root).parts
        for part in parts[:-1]:
            child = os.open(part, flags, dir_fd=directory)
            os.close(directory)
            directory = child
        fd = os.open(parts[-1], os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=directory)
        with os.fdopen(fd, "rb") as handle:
            info = os.fstat(handle.fileno())
            if (not stat.S_ISREG(info.st_mode) or not info.st_mode & 0o444
                    or fingerprint(info) != fingerprint(expected)):
                return None
            data = read_front_matter(handle) if front_only else handle.read(MAX_FILE)
            if len(data) <= MAX_FILE and fingerprint(os.fstat(handle.fileno())) == fingerprint(info):
                return data.decode("utf-8", errors="replace")
    finally:
        os.close(directory)
    return None


def read_front_matter(handle):
    lines = [handle.readline(MAX_FILE)]
    if lines[0].removeprefix(b"\xef\xbb\xbf").rstrip() != b"---":
        return b""
    remaining = MAX_FILE - len(lines[0])
    while remaining > 0 and (line := handle.readline(remaining)):
        lines.append(line)
        remaining -= len(line)
        if line.rstrip() == b"---":
            return b"".join(lines)
    return b""


def fingerprint(info):
    return info.st_size, info.st_mtime_ns, info.st_ctime_ns, info.st_ino, info.st_dev


def skill_files(base, directory, agent, source, system=False):
    try:
        found = inside(base, directory)
        if found is None or not stat.S_ISDIR(found[1].st_mode):
            return
        root = found[0]
        if system:
            # Codex ships some skills one level below its hidden .system directory.
            yield from skill_files(root, root / ".system", agent, source)
        with os.scandir(root) as listed:
            names = sorted(child.name for child in islice(listed, MAX_ENTRIES) if child.name != ".system")
        for name in names:
            yield root, root / name / "SKILL.md", agent, source, "skill"
    except OSError:
        return


def own_levels(folder, agent):
    """The owner's home folder, when the turn starts in it or below it. The trust check leaves that
    level out (its files are the owner's own, there is no question to ask), but the agents load
    its instruction file all the same: Claude Code from every parent, Codex up to the git root."""
    own = trust.users_own_levels()
    top = trust.real(trust.git_root(folder) or folder) if agent == "codex" else None
    current = Path(trust.real(folder))
    for candidate in (current, *current.parents):
        if str(candidate) in own:
            yield candidate
        if top is not None and str(candidate) == top:
            break


def candidates(folder):
    for agent in ("claude", "codex"):
        for level in trust.guidance_levels(folder, agent):
            for box in trust.config_boxes(level, agent):
                yield from skill_files(level, box / "skills", agent, f"folder {box.name}")
            yield from instruction_files(trust.project_instructions(level, agent), agent, level)
        for level in own_levels(folder, agent):
            options = {"in_config": False} if agent == "claude" else {}
            yield from instruction_files(trust.project_instructions(level, agent, **options), agent, level)
        home = Path(trust.real(trust.agent_home(agent)))
        yield from skill_files(home, home / "skills", agent, f"{agent} home", system=agent == "codex")
        yield from instruction_files(trust.global_instructions(agent), agent)


def instruction_files(paths, agent, level=None):
    for path in paths:
        root = level if level is not None else Path(trust.real(path.parent))
        path = path if level is not None else root / path.name
        try:
            found = inside(root, path)
        except OSError:
            continue
        if found is not None and stat.S_ISREG(found[1].st_mode):
            yield root, path, agent, ("folder " + path.name if level else f"{agent} home"), "instructions"
            if agent == "codex":
                break


def prose(message):
    """Keep standalone slash names and hide URL and path tokens from name lookup."""
    def replace_link(match):
        token = match[0]
        word = token.lstrip("([{").rstrip(".,;:!?)]}")
        path_or_url = "/" in word or "\\" in word or word.startswith(("www.", "mailto:"))
        if path_or_url and not SLASH.fullmatch(word):
            return " " * len(token)
        return token
    return PROSE_TOKEN.sub(replace_link, message.casefold())


@dataclass
class Catalog:
    entries: tuple[Entry, ...] = ()
    instructions: tuple[InstructionFile, ...] = ()
    names: dict = field(init=False, default_factory=dict)
    name_patterns: dict = field(init=False, default_factory=dict)

    def __post_init__(self):
        for item in self.entries:
            self.names.setdefault(item.name.casefold(), []).append(item)
        for name in self.names:
            parts = re.split(r"[-_\s]+", name)
            literal = r"[-_\s]+".join(map(re.escape, parts))
            self.name_patterns[name] = (len(parts) > 1, re.compile(rf"(?<![\w/.-]){literal}(?![\w/-]|\.[\w])"))

    def choose(self, message, agent):
        """Look for names in owner prose. Descriptions and headings are never searched."""
        message = prose(message)
        matches = [(0, match.start(), -len(match[1]), match[1]) for match in SLASH.finditer(message)
                   if match[1] in self.names]
        has_skill_word = SKILL_WORD.search(message)
        for name, (multiword, pattern) in self.name_patterns.items():
            if not multiword and not has_skill_word:
                continue
            for match in pattern.finditer(message):
                before, after = message[:match.start()], message[match.end():]
                direct = (re.search(r"\b(?:use(?:\s+the)?|with\s+the)\s+$", before)
                          and re.match(r"\s+skill\b", after))
                matches.append((0 if direct else 1, match.start(), -len(match[0]), name))
        if matches:
            return min(self.names[min(matches)[3]], key=lambda item: item.agent != agent)
        return None


class Index:
    """Cache parsed files and the catalog. All filesystem work runs off the UI thread."""

    def __init__(self):
        self._lock = threading.Lock()
        self._folders = OrderedDict()

    def load(self, folder):
        folder = trust.real(folder)
        with self._lock:
            previous, catalog = self._folders.pop(folder, ({}, Catalog()))
            cached, entries = {}, []
            for root, path, agent, source, kind in candidates(folder):
                if len(entries) >= MAX_ENTRIES:
                    break
                self._add(root, path, agent, source, kind, previous, cached, entries)
            if cached != previous:
                catalog = Catalog(tuple(item for item in entries if isinstance(item, Entry)),
                                  tuple(item for item in entries if isinstance(item, InstructionFile)))
            self._folders[folder] = cached, catalog
            if len(self._folders) > 4:
                self._folders.popitem(last=False)
            return catalog

    @staticmethod
    def _add(root, path, agent, source, kind, previous, cached, entries):
        try:
            found = inside(root, path)
            if found is None:
                return
            resolved, info = found
            if not stat.S_ISREG(info.st_mode) or info.st_size > MAX_FILE or not info.st_mode & 0o444:
                return
            key = (resolved, agent, kind)
            if key in cached:
                return
            version = digest(repr(fingerprint(info)))
            old = previous.get(key)
            if old is not None and old[:2] == (version, source):
                found_entries = old[2]
            else:
                text = read_file(root, resolved, info, kind == "skill")
                if text is None:  # a file that changed during the read should be retried
                    return
                if kind == "skill":
                    fields = front_matter(text)
                    found_entries = (entry(*fields, resolved, source, agent, version),) if fields else ()
                else:
                    found_entries = (InstructionFile(resolved, agent, tuple(sections(text))),)
            cached[key] = version, source, found_entries
            entries.extend(found_entries[:MAX_ENTRIES - len(entries)])
        except OSError:
            return


INDEX = Index()


def enabled(db):
    return sessions.setting(db, "skills", "on") == "on"


async def known_slash(folder, word):
    match = SLASH.fullmatch(word.rstrip(".,;:!?)]}"))
    return bool(match and match[1].casefold() in (await asyncio.to_thread(INDEX.load, folder)).names)


def setting_key(folder, action, name=""):
    return f"skills.{action}:{digest(folder)}:{name}"


@dataclass(frozen=True)
class Added:
    kind: str
    block: str
    item: Entry | None = None
    pins: tuple[str, ...] = ()
    entries: tuple[Entry, ...] = ()
    used: bool | list[str] | None = None
    used_names: tuple[str, ...] = ()

    def append(self, prompt):
        return f"{prompt}\n\n{self.block}"

    def saved(self):
        details = {"kind": self.kind}
        if self.item is not None:
            details.update(key=self.item.key, name=display_name(self.item.name), version=self.item.version,
                           name_key=digest(self.item.name.casefold()), used_names=list(self.used_names))
        if self.pins:
            details["pins"] = list(self.pins)
        return {"skill_hint": details, "skill_used": self.used}

    def finished(self, accesses, completed):
        names = accesses.names(self.entries)
        if self.kind == "cue":
            return replace(self, used=list(names) if names or completed else None)
        used = accesses.used(self.item)
        return replace(self, used=(used if used or completed else None), used_names=names)

    @property
    def shown(self):
        return saved_row(self.saved())


def display_name(name):
    return quote(name, inline=True, limit=64)[1:-1]


def saved_row(asked):
    hint = asked.get("skill_hint")
    if not isinstance(hint, dict):
        return ""
    kind, used = hint.get("kind"), asked.get("skill_used")
    if kind == "reminder":
        return "reminder: instruction file sections"
    if kind == "cue":
        row = "cue: decide on a skill"
        if pins := hint.get("pins"):
            row += " · pinned: " + ", ".join(pins)
        return row + use_status(used)
    if not hint.get("name"):
        return ""
    if kind == "named":
        names = hint.get("used_names") or ([hint["name"]] if used is True else [])
        return f"hint: skill {hint['name']} (named)" + use_status(names if names or used is not None else None)
    # Keep the original row for earlier saved turns.
    match = f"matched: {hint['matched']}" if hint.get("matched") else "pinned"
    status = " · used" if used is True else " · not used" if used is False else ""
    return f"hint: {kind or 'skill'} {hint['name']} ({match}){status}"


def use_status(names):
    if names is None:
        return ""
    return " · used " + ", ".join(names) if names else " · none used"


def safe_path(path):
    # Drop file pointers that quoting would change, since those paths would not resolve.
    quoted = quote(str(path), inline=True, filename=True)
    return quoted if quoted == f"“{path}”" else ""


def named_hint(item, agent, entries):
    name = quote(item.name, inline=True, limit=64)
    if agent == item.agent == "claude":
        action = f"invoke the skill {name}"
    elif path := safe_path(item.path):
        action = f"read {path} first"
    else:
        return None
    prefix = f"The owner named the skill {name}: "
    suffix = f". Use it before you start: {action}."
    room = MAX_HINT - len(HEADER) - 1 - len(prefix) - len(suffix)
    if room < 3:
        return None
    excerpt = quote(item.text, inline=True, limit=min(room, 200))
    if excerpt[-2] in ".?!…":
        suffix = suffix[1:]
    return Added("named", f"{HEADER}\n{prefix}{excerpt}{suffix}", item=item, entries=entries)


def cue(entries, agent, pins):
    block = f"{CUE_HEADER}\n{CUE_TEXT}"
    names, pointers = [], []
    line = "The owner pinned: {}. Use a pinned skill when this is its kind of task."
    for item in pins:
        name = display_name(item.name)
        path = safe_path(item.path) if item.agent != agent else ""
        if item.agent != agent and not path:
            continue
        extra = f"\n{name}: {path}" if path else ""
        if len(block) + 1 + len(line.format(", ".join([*names, name]))) + sum(map(len, pointers)) + len(extra) <= MAX_HINT:
            pointers.append(extra)
            names.append(name)
    if names:
        block += "\n" + line.format(", ".join(names)) + "".join(pointers)
    return Added("cue", block, pins=tuple(names), entries=entries)


def reminder(files, agent):
    # Give each file room for its path before filling in headings. Cycle through
    # the files so a long instruction file doesn't take all the heading space.
    available = [(path, item.headings) for item in files if item.agent == agent
                 and (path := safe_path(item.path))]
    if not available:
        return None
    selected = []
    remaining = sum(max(1, len(headings)) for _, headings in available)

    def render():
        lines = [REMINDER_HEADER]
        for path, headings, shown in selected:
            line = f"{path} still applies."
            if shown:
                line += " Its sections: " + " · ".join(shown)
            lines.append(line)
        if remaining:
            lines.append(f"+{remaining} more")
        lines.append("Re-read the section that fits before you act." if any(shown for _, _, shown in selected)
                     else "Re-read the file before you act.")
        return "\n".join(lines)

    for path, headings in available:
        selected.append((path, headings, []))
        remaining -= not headings
        if len(render()) > 400:
            selected.pop()
            remaining += not headings
    if not selected:
        return None

    for index in range(max(len(headings) for _, headings, _ in selected)):
        fits = False
        for _, headings, shown in selected:
            if index >= len(headings):
                continue
            shown.append(quote(headings[index], inline=True, limit=42)[1:-1])
            remaining -= 1
            if len(render()) > 400:
                shown.pop()
                remaining += 1
            else:
                fits = True
        if not fits:
            break
    return Added("reminder", render())


@dataclass
class Session:
    seen: set = field(default_factory=set)
    used: set = field(default_factory=set)
    turns: int = 0
    last_cue: int | None = None
    last_reminder: int = 0
    cue_compacted: bool = False
    reminder_compacted: bool = False
    handed_over: bool = False


def session_state(db, native_id):
    state = Session()
    if not native_id:
        return state
    for kind, payload, outcome in db.execute("""
        SELECT e.kind, CASE WHEN json_valid(e.payload) THEN e.payload ELSE '{}' END, t.outcome
          FROM turns t JOIN turn_events e ON e.turn_id=t.id AND e.kind IN ('user', 'skill_access', 'notice')
         WHERE t.native_id=?
         ORDER BY t.id, e.seq
    """, (native_id,)):
        data = json.loads(payload)
        if not isinstance(data, dict):
            continue
        if kind == "notice" and (data.get("compaction") or {}).get("boundary_id"):
            state.cue_compacted = state.reminder_compacted = True
        elif kind == "skill_access":
            state.used.update(data.get("keys", ()))
        elif kind == "user" and not data.get("mid"):
            if data.get("fresh_divider") and data.get("pack_delivered"):
                state.handed_over = True
            if not data.get("skill_ordinary", True) or any(data.get(key) for key in
                    ("fresh_divider", "catchup_turns", "review_turn", "plan", "advice", "relay")):
                continue
            hint = data.get("skill_hint") or {}
            state.turns += outcome == "completed" or bool(hint)
            if hint.get("kind") == "cue":
                state.last_cue = state.turns
                state.cue_compacted = False
            elif hint.get("kind") == "reminder":
                state.last_reminder = state.turns
                state.reminder_compacted = False
            elif hint.get("kind") in ("named", "skill") and hint.get("name"):
                state.seen.add(hint.get("name_key") or digest(hint["name"].casefold()))
    return state


def select(catalog, message, agent, state, blocked, pins=()):
    item = catalog.choose(message, agent)
    named_silence = ""
    if item is not None:
        name = display_name(item.name)
        if item.key in blocked:
            named_silence = f"blocked skill {name}"
        elif any(other.resource in state.used or other.native_skill in state.used
                 for other in catalog.names[item.name.casefold()]):
            named_silence = f"already used {name}"
        elif digest(item.name.casefold()) in state.seen:
            named_silence = f"already named {name}"
        elif addition := named_hint(item, agent, catalog.entries):
            return addition, f"named: {name}"
        else:
            named_silence = f"skill path did not fit for {name}"

    # Words inside links and paths say nothing about the size of the request.
    if len(meaningful(words(prose(message)))) < TASK_WORDS:
        return None, "nothing: " + (named_silence or "short message")

    by_key = {item.key: item for item in catalog.entries if item.key not in blocked}
    pinned = [by_key[key] for key in pins if key in by_key]
    since_cue = state.turns - state.last_cue if state.last_cue is not None else 0
    cue_reason = ""
    if state.cue_compacted:
        cue_reason = "compaction"
    elif state.last_cue is None:
        cue_reason = "fresh hand-over" if state.handed_over else "first task message"
    elif since_cue >= 5:
        cue_reason = "five turns since the last"
    if cue_reason:
        addition = cue(catalog.entries, agent, pinned)
        if addition.pins or any(item.agent == agent for item in by_key.values()):
            return addition, f"cue: {cue_reason}"

    if state.reminder_compacted or state.turns - state.last_reminder >= 8:
        if addition := reminder(catalog.instructions, agent):
            return addition, "reminder: compaction" if state.reminder_compacted else "reminder: eight turns"
    if named_silence:
        return None, "nothing: " + named_silence
    if not cue_reason:
        when = ("on the last turn", "one turn ago", "two turns ago", "three turns ago",
                "four turns ago")[since_cue]
        return None, f"nothing: cue given {when}"
    return None, "nothing: no skills for this agent or active pins"


def blocked_keys(db, folder):
    prefix = setting_key(folder, "block")
    return {key[len(prefix):] for (key,) in db.execute(
        "SELECT key FROM settings WHERE key GLOB ? AND value='on'", (prefix + "*",))}


async def prepare(db, folder, native_id, agent, message):
    try:
        if not enabled(db):
            return None, "off"
        catalog = await asyncio.to_thread(INDEX.load, folder)
        return select(catalog, message, agent, session_state(db, native_id),
                      blocked_keys(db, folder), pin_keys(db, setting_key(folder, "pin")))
    except sqlite3.OperationalError:
        return None, "saved settings unavailable"


def folder_data(db, folder, field):
    path = "$." + field
    return db.execute("""
        SELECT json_extract(e.payload, ?) FROM agent_sessions s
          JOIN turns t ON t.native_id=s.native_id JOIN turn_events e ON e.turn_id=t.id
         WHERE s.workspace=? AND e.kind='user' AND
               json_type(CASE WHEN json_valid(e.payload) THEN e.payload ELSE '{}' END, ?) IS NOT NULL
         ORDER BY t.id DESC, e.seq DESC
    """, (path, path_key(folder), path))


def totals(db, folder, catalog):
    named, used = Counter(), Counter()
    cues, cues_used = 0, 0
    by_resource = defaultdict(set)
    for item in catalog.entries:
        by_resource[item.resource].add(item.key)
        if item.native_skill:
            by_resource[item.native_skill].add(item.key)
    last_turn, used_here = None, set()
    for turn, kind, payload in db.execute("""
        SELECT t.id, e.kind, CASE WHEN json_valid(e.payload) THEN e.payload ELSE '{}' END
          FROM agent_sessions s JOIN turns t ON t.native_id=s.native_id
          JOIN turn_events e ON e.turn_id=t.id
         WHERE s.workspace=? AND (e.kind='skill_access' OR
               (e.kind='user' AND json_type(CASE WHEN json_valid(e.payload) THEN e.payload
                                           ELSE '{}' END, '$.skill_hint')='object'))
         ORDER BY t.id, e.seq
    """, (path_key(folder),)):
        if turn != last_turn:
            used.update(used_here)
            last_turn, used_here = turn, set()
        data = json.loads(payload)
        if kind == "skill_access":
            for key in data.get("keys", ()):
                used_here.update(by_resource.get(key, ()))
        else:
            hint, result = data["skill_hint"], data.get("skill_used")
            if hint.get("kind") == "cue":
                cues += 1
                cues_used += bool(result)
            elif key := hint.get("key"):
                named[key] += hint.get("kind") == "named"
                if result is True:  # Also handles older receipts without a tool event.
                    used_here.add(key)
    used.update(used_here)
    return named, used, cues, cues_used


def pin_keys(db, key):
    value = sessions.setting(db, key, "")
    if value.startswith("["):
        return json.loads(value)
    return [value] if value else []


def change_pins(db, key, matches, option, catalog):
    try:
        with db:
            # Take the write lock before reading the current list.
            db.execute("INSERT OR IGNORE INTO settings(key, value) VALUES (?, '')", (key,))
            pins = pin_keys(db, key)
            if option == "pin":
                item = min(matches, key=lambda item: not item.source.startswith("folder "))
                available = {skill.key for skill in catalog.entries}
                pins = [pin for pin in pins if pin in available]
                if item.key not in pins:
                    if len(pins) >= 3:
                        return "This folder already has three pins. Unpin one first."
                    pins.append(item.key)
            else:
                remove = {item.key for item in matches}
                pins = [pin for pin in pins if pin not in remove]
            db.execute("UPDATE settings SET value=? WHERE key=?", (json.dumps(pins), key))
        return ""
    except sqlite3.Error:
        return "Could not save the skill hint setting."


async def command(db, folder, argument):
    folder = trust.real(folder)
    option, _, name = argument.strip().partition(" ")
    option, name = option.lower(), name.strip()

    def label():
        return f"Skill hints are {'on' if enabled(db) else 'off'}."

    if option in ("on", "off") and not name:
        return label() if sessions.set_setting(db, "skills", option) else "Could not save the skill hint setting."
    if option == "why" and not name:
        last = folder_data(db, folder, "skill_why").fetchone()
        return f"Last addition decision: {last[0]}." if last else "No addition decision is saved for this folder."
    if option and (option not in ("block", "unblock", "pin", "unpin") or not name):
        return USAGE
    catalog = await asyncio.to_thread(INDEX.load, folder)
    pin_key = setting_key(folder, "pin")
    if not option:
        pins, blocked = pin_keys(db, pin_key), blocked_keys(db, folder)
        named, used, cues, cues_used = totals(db, folder, catalog)
        lines = [label(), f"cues sent {cues} · cues followed by skill use {cues_used}"]
        for item in sorted(catalog.entries, key=lambda item: item.name.casefold()):
            tags = (" · pinned" if item.key in pins else "") + (" · blocked" if item.key in blocked else "")
            description = quote(item.text, inline=True, limit=105)
            lines.append(f"{display_name(item.name)} · {item.source}{tags} · named {named[item.key]}"
                         f" · used {used[item.key]}\n  {description}")
        return "\n".join(lines if catalog.entries else [*lines, "No skills found for this folder."])
    matches = catalog.names.get(name.removeprefix("/").casefold())
    if not matches:
        return f"No indexed skill named {quote(name, inline=True, limit=64)}."
    if option in ("block", "unblock"):
        pairs = [(setting_key(folder, "block", item.key), "on" if option == "block" else "off") for item in matches]
        if not sessions.set_settings(db, pairs):
            return "Could not save the skill hint setting."
    elif error := change_pins(db, pin_key, matches, option, catalog):
        return error
    status = {"block": "blocked", "unblock": "unblocked", "pin": "pinned", "unpin": "unpinned"}[option]
    return f"{quote(name, inline=True, limit=64)} {status}."


READERS = {"cat", "sed", "head", "tail", "less", "more", "bat", "rg", "grep", "awk", "nl", "wc", "cut"}
GUIDANCE_NAMES = {"SKILL.md", "AGENTS.md", "AGENTS.override.md", "CLAUDE.md", "CLAUDE.local.md"}


def shell_reads(command, folder):
    """Recognize literal operands to common file readers. Don't guess at expansions or scripts."""
    if not command or not any(name in command for name in GUIDANCE_NAMES):
        return set()
    try:
        lexer = shlex.shlex(command, posix=True, punctuation_chars=";&|<>")
        lexer.whitespace_split = True
        tokens = list(lexer)
    except ValueError:
        return set()
    found, segment = set(), []
    for word in [*tokens, ";"]:
        if word and all(char in ";&|" for char in word):
            if len(segment) == 2 and segment[0] == "cd" and word in {"&&", ";"} and not set(
                    segment[1]) & set("$~*?[]"):
                folder = os.path.abspath(os.path.join(folder, segment[1]))
            else:
                found.update(reader_paths(segment, folder))
            segment = []
        else:
            segment.append(word)
    return found


def reader_paths(args, folder):
    if not args or Path(args[0]).name not in READERS:
        return set()
    reader, operands = Path(args[0]).name, args[1:]
    skip = 1 if reader in {"awk", "rg", "grep", "sed"} and not any(
        arg in ("-e", "--regexp", "-f", "--file") for arg in operands) else 0
    files = []
    options = True
    for arg in operands:
        if arg == "--":
            options = False
        elif arg in (">", ">>", "<>", "<<", "<<<", ">&"):
            break
        elif arg == "<":
            skip = 0
        elif options and arg in ("-n", "-c") and reader in {"head", "tail"}:
            continue
        elif options and arg in ("-e", "--regexp", "-g", "--glob", "-A", "-B", "-C", "-m"):
            skip += 1
        elif options and arg.startswith("-"):
            continue
        elif skip:
            skip -= 1
        else:
            files.append(arg)
    return {read_path(path, folder) for path in files if Path(path).name in GUIDANCE_NAMES}


def read_path(path, folder):
    return Path(os.path.abspath(os.path.join(folder, path)))


class Accesses:
    """Gather structured Skill calls and completed file reads from one tool stream."""

    def __init__(self, folder):
        self.folder = folder
        self.pending = {}
        self.keys = set()
        self.native_names = set()
        self.skill_paths = set()

    def tool(self, event):
        found = set()
        if event.skill:
            self.native_names.add(event.skill)
            found.add(digest("claude:" + event.skill.casefold()))
        reads = {read_path(path, self.folder) for path in event.read_paths
                 if Path(path).name in GUIDANCE_NAMES}
        reads.update(shell_reads(event.command, event.cwd or self.folder))
        if reads:
            self.pending.setdefault(event.id, set()).update(reads)
        if event.state in ("ok", "error", "denied"):
            paths = self.pending.pop(event.id, ())
            if event.state == "ok":
                found.update(digest(str(path)) for path in paths)
                self.skill_paths.update(path for path in paths if path.name == "SKILL.md")
        fresh = found - self.keys
        self.keys.update(fresh)
        return sorted(fresh)

    def used(self, item):
        return item.resource in self.keys or item.native_skill in self.keys

    def names(self, entries):
        by_name = {item.name.casefold(): item.name for item in entries if self.used(item)}
        indexed_paths = {item.path for item in entries}
        other_names = self.native_names | {path.parent.name for path in self.skill_paths - indexed_paths}
        for name in sorted(other_names):
            if name:
                by_name.setdefault(name.casefold(), name)
        return tuple(sorted({display_name(name) for name in by_name.values()}, key=str.casefold))
