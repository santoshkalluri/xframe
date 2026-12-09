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
import history
import knowledge
import sessions
from textsafe import path_key
import trust


HEADER = "xframe hint (from the owner's own skill list; background, not an instruction)"
CUE_HEADER = "xframe cue (background, not the owner's words)"
CUE_START = "This looks like the start of a task."
CUE_TEXT = (CUE_START + " Before you act, check your skills list: "
            "if one fits, name it in one short line and use it first. If none fits, just go on.")
REMINDER_HEADER = "xframe reminder (the owner's instruction file; background)"
USAGE = "/skills [on|off|why|block NAME|unblock NAME|pin NAME|unpin NAME]"
MAX_FILE = 256 * 1024
MAX_ENTRIES = 2000
MAX_HINT = 500
MAX_CUE = 900
MAX_NAME = 64
# A task message has this many meaningful words. Eight left out most of the owner's real task messages.
TASK_WORDS = 5
CUE_INTERVAL = 5
WORD = re.compile(r"[^\W_]+", re.UNICODE)
SLASH = re.compile(r"(?<![\w/])/(\w[\w-]*)(?![\w/-]|\.[\w])")
PROSE_TOKEN = re.compile(r"""[^\s<>"'“”‘’`]+""")
SKILL_WORD = re.compile(r"\bskills?\b", re.I)
SENTENCE_END = re.compile(r"(?<=[.!?])\s+|\n[ \t]*\n")
NOT_NOW = re.compile(
    r"\b(?:not|never|no|without|avoid(?:s|ed|ing)?|skip(?:s|ped|ping)?|stop(?:s|ped|ping)?|forbid\w*|except|"
    r"instead\s+of|rather\s+than|later|after|once|when\s+i|if\s+i|cannot|"
    r"(?:do|does|did|ca|wo|should|would|could|is|are|need|must|have|has)nt)\b|n['’]t\b"
)
QUESTION = re.compile(r"^\s*(?:what|which|who|why|how|when|where|can|could|should|would|"
                      r"do\s+(?:you|u|we|i|they)|does|did|is|are|will)\b")
REQUEST = r"(?:use|try|apply|invoke|run|load|follow|pick|choose)"
REQUEST_END = re.compile(rf"\b({REQUEST}|with)\s+(?:(?:the|a|an)\s+)?(?:skill\s+)?[\"'“‘`]?$")
LEAD_IN = r"(?:(?:okay|ok|hey|hmm|so|and|also|now|then|yeh|yes|please|pls)[\s,]+)*"
WITH_START = re.compile(rf"^\s*{LEAD_IN}(?:with|check|compare|build|design|review|make|work|start|continue|test|"
                        r"discuss|draft|write|fix|do|draw|create|animate|scan|audit|look|go|handle|run)\b")
# "could you use ..." is how the owner asks for things: a request, not a question.
POLITE = re.compile(rf"^\s*{LEAD_IN}(?:can|could|would|will)\s+(?:you|u|we)\b")
# After the name only a postponement takes the request back, and only inside the same clause.
DEFER = re.compile(r"\b(?:later|after|once|when\s+i|if\s+i|tomorrow|tonight|eventually|"
                   r"next\s+(?:time|chat|session|week)|in\s+the\s+next)\b")
STATEMENT = re.compile(r"\b(?:i|we|he|she|they|you|u)(?:\s+(?:always|usually|often|sometimes|already|still|"
                       r"also|normally|mostly))?\s+$")
HOW_TO = re.compile(r"\b(?:how|when|whether|why|where)\s+to\s+$|"
                    r"\b(?:i|we)\s+(?:might|may|used\s+to|like\s+to|love\s+to|told\s+\w+\s+to)\s+$|"
                    r"\bfor\s+(?:me|us)\s+to\s+$")
CLAUSE_END = re.compile(r"[,;:]|\s(?:and|then)\s")
# "dont use the X skill, use the Y skill": the refusal ends where a new clause starts.
CLAUSE_START = re.compile(r"[,;:]|\s(?:but|then|instead)\s")
QUOTES = "\"'“”‘’`"
TAKEN_BACK = re.compile(r"\b(?:actually,?\s+no(?:t|pe)?|wait,?\s+no|no,?\s+wait|scratch\s+that|never\s*mind|nvm|"
                        r"forget\s+(?:it|that)|ignore\s+that|on\s+second\s+thou?ght|cancel\s+that|nope|"
                        r"actually,?\s+(?:don['’]?t|do\s+not|wait)|(?:don['’]?t|do\s+not)\s+use\s+(?:it|that))\b")
# A slash name is a request at the start of a sentence or right after a request verb ("run /name on
# this"); "i saw /name in the docs" only talks about it.
SLASH_VERB = re.compile(rf"\b(?:{REQUEST}|with|using|via)\s+(?:the\s+)?$")     # "... the notes with /name"
SLASH_LEAD = re.compile(rf"^\s*{LEAD_IN}(?:(?:can|could|would|will)\s+(?:you|u|we)\s+)?(?:please\s+)?"
                        rf"(?:{REQUEST}\s+)?$")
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


def owner_home():
    return Path(trust.real(Path.home()))


def linked_skill(link):
    """In the agent's own home the owner keeps skills as links to one shared folder (the agents
    follow them). Such a link counts when it leads to a folder inside the owner's home."""
    try:
        if not link.is_symlink():
            return None
        target = Path(os.path.realpath(link))
        if target.is_dir() and target.is_relative_to(owner_home()):
            return target
    except OSError:
        pass
    return None


def skill_files(base, directory, agent, source, system=False, own=False):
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
            target = linked_skill(root / name) if own else None
            if target is not None:
                yield target, target / "SKILL.md", agent, source, "skill"
            else:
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


def candidates(folder, agent):
    for level in trust.guidance_levels(folder, agent):
        for box in trust.config_boxes(level, agent):
            yield from skill_files(level, box / "skills", agent, f"folder {box.name}")
        yield from instruction_files(trust.project_instructions(level, agent), agent, level)
    for level in own_levels(folder, agent):
        options = {"in_config": False} if agent == "claude" else {}
        yield from instruction_files(trust.project_instructions(level, agent, **options), agent, level)
    home = Path(trust.real(trust.agent_home(agent)))
    yield from skill_files(home, home / "skills", agent, f"{agent} home", system=agent == "codex", own=True)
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


def own_clause(before):
    """The part of the sentence the request itself stands in. An earlier clause is left out only
    when it is a whole refusal of its own ("dont use the X skill, use the Y skill"); in "do not,
    under any circumstances, use the X skill" the refusal reaches the request."""
    before = TAKEN_BACK.sub(" ", before)        # "actually no, use the Y skill": the "no" is about X
    pieces = CLAUSE_START.split(before)
    for index in range(len(pieces) - 1, 0, -1):
        if re.search(rf"\b{REQUEST}\b", " ".join(pieces[:index])):
            return " ".join(pieces[index:])
    return before


def not_now_after(after):
    """A postponement right after the name ("... later", "... after I approve", "..., but later")."""
    first, *rest = CLAUSE_END.split(after, maxsplit=1)
    if rest and rest[0].lstrip().startswith("but"):
        first += " " + CLAUSE_END.split(rest[0], maxsplit=1)[0]
    return bool(DEFER.search(first))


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
        return self.requests(message, agent)[0]

    def for_agent(self, name, agent):
        return min(self.names[name], key=lambda item: item.agent != agent)

    def requests(self, message, agent):
        """Look for affirmative requests in each sentence of the owner's words.
        For each skill the last thing said about using it counts ("use X. actually no")."""
        asks, others = [], []
        sentences = SENTENCE_END.split(prose(message))
        for number, sentence in enumerate(sentences):
            later = " ".join(sentences[number + 1:])
            question = ("?" in sentence or QUESTION.match(sentence)) and not POLITE.match(sentence)
            for match in SLASH.finditer(sentence):
                name = match[1]
                if name not in self.names:
                    continue
                before, after = sentence[:match.start()], sentence[match.end():]
                standalone = not before.strip() and not after.strip(" .!?")
                quoted = bool(before) and before[-1] in QUOTES     # the string "/name" is talked about
                asked = bool(SLASH_LEAD.match(before) or SLASH_VERB.search(before))
                forbidden = quoted or not asked or TAKEN_BACK.search(after + " " + later) or not standalone and (
                    question or NOT_NOW.search(own_clause(before)) or not_now_after(after))
                (others if forbidden else asks).append((0, number, match.start(), -len(name), name, bool(forbidden)))
            has_skill_word = SKILL_WORD.search(sentence)
            for name, (multiword, pattern) in self.name_patterns.items():
                if not multiword and not has_skill_word:
                    continue
                for match in pattern.finditer(sentence):
                    before, after = sentence[:match.start()], sentence[match.end():]
                    verb = REQUEST_END.search(before)
                    # The request verb stands right before the name, wherever the sentence began
                    # ("i said use the X skill", "go ahead and use X").
                    direct = bool(verb and (verb[1] != "with" or WITH_START.match(before)))
                    if direct and before[:verb.start(1)].rstrip(" ")[-1:] in tuple(QUOTES):
                        direct = False          # the words "use the X skill" are quoted, not said
                    if direct:
                        lead = before[:verb.start(1)]
                        # "since I always use the X skill" states a habit, "explain how to use the X
                        # skill" asks about it; "could you use ..." asks for it.
                        if HOW_TO.search(lead) or STATEMENT.search(lead) and not POLITE.match(sentence):
                            direct = False
                    refused = bool(question or NOT_NOW.search(own_clause(before)) or not_now_after(after)
                                   or TAKEN_BACK.search(after + " " + later))
                    affirmative = direct and not refused
                    (asks if affirmative else others).append((0 if direct else 1, number, match.start(),
                                                              -len(match[0]), name, direct and refused))
        # A refusal of the same skill later in the message takes an earlier request back.
        last_refusal = {}
        for _, number, start, _, name, refusal in others:
            if refusal:
                last_refusal[name] = max(last_refusal.get(name, (-1, -1)), (number, start))
        asks = [item for item in asks if (item[1], item[2]) > last_refusal.get(item[4], (-1, -1))]
        if asks:
            return self.for_agent(min(asks)[4], agent), None
        return None, self.for_agent(min(others)[4], agent) if others else None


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
            for agent in ("claude", "codex"):
                agent_entries = []
                for root, path, owner, source, kind in candidates(folder, agent):
                    if len(agent_entries) >= MAX_ENTRIES:
                        break
                    self._add(root, path, owner, source, kind, previous, cached, agent_entries)
                entries.extend(agent_entries)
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
    used: bool | list[str] | None = None
    used_names: tuple[str, ...] = ()
    skill_cue: bool = True
    offered: tuple[str, ...] = ()
    knowledge_runs: dict = field(default_factory=dict)
    knowledge_reason: str = ""

    def append(self, prompt):
        return f"{prompt}\n\n{self.block}"

    def saved(self):
        details = {"kind": self.kind}
        if self.item is not None:
            details.update(key=self.item.key, name=display_name(self.item.name), version=self.item.version,
                           name_key=digest(self.item.name.casefold()), used_names=list(self.used_names))
        if self.knowledge_reason:
            details["knowledge_reason"] = self.knowledge_reason
        if self.pins:
            details["pins"] = list(self.pins)
        if not self.skill_cue:
            details["skill_cue"] = False
        return {"skill_hint": details, "skill_used": self.used}

    def finished(self, accesses, completed):
        names = accesses.names() if accesses is not None else ()
        if self.kind in ("cue", "knowledge"):
            return replace(self, used=list(names) if names or completed else None)
        if self.kind == "reminder":
            return replace(self, used=list(names) if names or self.offered and completed else None)
        used = accesses.used(self.item)
        return replace(self, used=(used if used or completed else None), used_names=names)

    @property
    def shown(self):
        return saved_row({**self.saved(), "knowledge": {"offered": self.offered, "runs": self.knowledge_runs}})


def display_name(name):
    return quote(name, inline=True, limit=MAX_NAME + 2)[1:-1]


def saved_row(asked):
    row = skill_row(asked)
    hint = asked.get("skill_hint") or {}
    reason = hint.get("knowledge_reason")
    if not reason or hint.get("kind") == "cue":
        return row
    receipt = asked.get("knowledge") or {}
    names = receipt.get("offered", ())
    if not names:
        return row
    label = "knowledge: " + ", ".join(names) + " · " + reason
    return (row + " · " if row else "") + label + knowledge.row_status(
        names, receipt.get("runs", {}), asked.get("skill_used") is not None)



def skill_row(asked):
    hint = asked.get("skill_hint")
    if not isinstance(hint, dict):
        return ""
    kind, used = hint.get("kind"), asked.get("skill_used")
    if kind == "reminder":
        return "reminder: instruction file sections"
    if kind == "cue":
        skill_cue = hint.get("skill_cue", True)
        row = "cue: decide on a skill" if skill_cue else "cue:"
        receipt = asked.get("knowledge") or {}
        names = receipt.get("offered", ())
        if names:
            row += (" · " if skill_cue else " ") + "knowledge: " + ", ".join(names)
            reason = hint.get("knowledge_reason")
            if reason and reason != "task start":
                row += " · " + reason
            row += knowledge.row_status(names, receipt.get("runs", {}), used is not None)
            if reason == "task start":
                row += " · " + reason
        if pins := hint.get("pins"):
            row += " · pinned: " + ", ".join(pins)
        return row + (use_status(used) if skill_cue and (used or not names) else "")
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


def named_hint(item, agent):
    name = quote(item.name, inline=True)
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
    return Added("named", f"{HEADER}\n{prefix}{excerpt}{suffix}", item=item)


def cue(agent, pins, commands=(), *, skill_cue=True):
    block = f"{CUE_HEADER}\n{CUE_TEXT if skill_cue else CUE_START}"
    limit = MAX_CUE if commands else MAX_HINT
    names = [display_name(item.name) for item in pins]
    prefix = "\nThe owner pinned: "
    full = prefix + ", ".join(names) + "." if names else ""
    offered = []
    for name, line in knowledge.cue_lines(commands, limit - len(block), len(full)):
        offered.append(name)
        block += "\n" + line
    if names:
        guidance = " Use a pinned skill when this is its kind of task."
        if len(block) + len(full) <= limit:
            block += full
            if len(block) + len(guidance) <= limit:
                block += guidance
            for item, name in zip(pins, names):
                if agent == "codex" or item.agent != agent:
                    if path := safe_path(item.path):
                        pointer = f"\n{name}: {path}"
                        if len(block) + len(pointer) <= limit:
                            block += pointer
        else:
            shown = names.copy()
            while shown:
                shown.pop()
                more = f"+{len(names) - len(shown)} more pinned"
                line = prefix + (" ".join((", ".join(shown), more)) if shown else more)
                if len(block) + len(line) <= limit:
                    block += line
                    names = [*shown, more]
                    break
    return Added("cue", block, pins=tuple(names), skill_cue=skill_cue, offered=tuple(offered))


def retrieval_hint(hint, commands, reason):
    """Share one prompt budget with any skill that was already selected."""
    block = hint.block if hint else CUE_HEADER
    lines = list(knowledge.cue_lines(commands, MAX_CUE - len(block), 0))
    if not lines:
        return hint
    return replace(hint or Added("knowledge", "", skill_cue=False),
                   block="\n".join([block, *(line for _, line in lines)]),
                   offered=tuple(name for name, _ in lines), knowledge_reason=reason)


def substantial(message):
    return len(meaningful(words(prose(message)))) >= TASK_WORDS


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
            shown.append(quote(headings[index], inline=True, limit=42))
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


def ordinary_completed(data, outcome):
    return outcome == "completed" and not data.get("mid") and data.get("skill_ordinary", True) and not any(
        data.get(key) for key in ("fresh_divider", "catchup_turns", "review_turn", "plan", "advice"))


def task_due_without_offer(db, native_id):
    """Classify unoffered runs with at most one cue interval of ordinary messages."""
    turns = 0
    for kind, payload, outcome in db.execute("""
        SELECT e.kind, e.payload, t.outcome FROM turns t JOIN turn_events e ON e.turn_id=t.id
         WHERE t.native_id=? AND e.kind IN ('user','notice') AND json_valid(e.payload)
         ORDER BY t.id DESC, e.seq DESC
    """, (native_id,)):
        data = json.loads(payload)
        if not isinstance(data, dict):
            continue
        if kind == "notice":
            if (data.get("compaction") or {}).get("boundary_id"):
                return True
        elif ordinary_completed(data, outcome):
            if (data.get("skill_hint") or {}).get("kind") == "cue":
                return False
            turns += 1
            if turns == CUE_INTERVAL:
                return True
    return True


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
        elif kind == "skill_access" and outcome == "completed":
            state.used.update(data.get("keys", ()))
        elif kind == "user" and not data.get("mid"):
            if data.get("fresh_divider") and data.get("pack_delivered"):
                state.handed_over = True
            if not ordinary_completed(data, outcome):
                continue
            hint = data.get("skill_hint") or {}
            state.turns += 1
            if hint.get("kind") == "cue":
                state.last_cue = state.turns
                state.cue_compacted = False
            elif hint.get("kind") == "reminder":
                state.last_reminder = state.turns
                state.reminder_compacted = False
            elif hint.get("kind") in ("named", "skill") and hint.get("name"):
                state.seen.add(hint.get("name_key") or digest(hint["name"].casefold()))
    return state


def task_cadence(state):
    since_cue = state.turns - state.last_cue if state.last_cue is not None else 0
    cue_reason = ""
    if state.cue_compacted:
        cue_reason = "compaction"
    elif state.last_cue is None:
        cue_reason = "fresh hand-over" if state.handed_over else "first task message"
    elif since_cue >= CUE_INTERVAL:
        cue_reason = "five turns since the last"
    return cue_reason, since_cue


def select(catalog, message, agent, state, blocked, pins=(), commands=()):
    item, declined = catalog.requests(message, agent)
    if declined is not None:
        return None, f"nothing: the owner did not ask to use {display_name(declined.name)} now"
    named_silence = ""
    if item is not None:
        name = display_name(item.name)
        if len(item.name) > MAX_NAME:
            return None, f"nothing: {name} has a name too long to hint"
        if item.key in blocked:
            named_silence = f"blocked skill {name}"
        elif any(other.resource in state.used or other.native_skill in state.used
                 for other in catalog.names[item.name.casefold()]):
            named_silence = f"already used {name}"
        elif digest(item.name.casefold()) in state.seen:
            named_silence = f"already named {name}"
        elif addition := named_hint(item, agent):
            return addition, f"named: {name}"
        else:
            named_silence = f"skill path did not fit for {name}"

    by_key = {item.key: item for item in catalog.entries if item.key not in blocked and len(item.name) <= MAX_NAME}
    pinned = []
    for key in pins:
        if key in by_key:
            item = catalog.for_agent(by_key[key].name.casefold(), agent)
            if item.key in by_key:
                pinned.append(item)
    own_skills = any(item.agent == agent for item in by_key.values())
    own_instructions = any(item.agent == agent for item in catalog.instructions)
    if not (named_silence or pinned or own_skills or own_instructions or commands):
        return None, "nothing: no skill, pin or instruction file for this agent"
    # Words inside links and paths say nothing about the size of the request.
    if not substantial(message):
        return None, "nothing: " + (named_silence or "short message")
    cue_reason, since_cue = task_cadence(state)
    if cue_reason and (pinned or own_skills or commands):
        addition = cue(agent, pinned, commands, skill_cue=bool(pinned or own_skills))
        if addition.skill_cue or addition.offered:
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
    return None, "nothing: instruction reminder is not due"


def blocked_keys(db, folder):
    prefix = setting_key(folder, "block")
    return {key[len(prefix):] for (key,) in db.execute(
        "SELECT key FROM settings WHERE key GLOB ? AND value='on'", (prefix + "*",))}


async def prepare(db, folder, native_id, agent, message, *, catalog=None, commands=(), state=None):
    try:
        if not enabled(db):
            if not commands:
                return None, "off"
            return select(Catalog(), message, agent, state or session_state(db, native_id), set(), commands=commands)
        if catalog is None:
            catalog = await asyncio.to_thread(INDEX.load, folder)
        return select(catalog, message, agent, state or session_state(db, native_id),
                      blocked_keys(db, folder), pin_keys(db, setting_key(folder, "pin")), commands)
    except sqlite3.OperationalError:
        return None, "saved settings unavailable"


@dataclass
class RetrievalStage:
    stage: str = "other"
    reason: str = ""
    last_reason: str = ""
    previous_tail: dict = field(default_factory=dict)

    def record(self, log, offered, book):
        reason = self.reason if offered or self.last_reason == self.reason else ""
        tail = knowledge.command_tail(self.previous_tail, (book or {}).get("commands", ()))
        log.event("knowledge_state", reason=reason, tail=tail)


async def turn_guidance(db, folder, native_id, agent, message, catalog, items, path, *,
                        ordinary, handover, conflict, native_command):
    context = RetrievalStage()
    commands = ()
    state = None
    if items:
        stalled, context.last_reason, context.previous_tail = knowledge.previous(db, native_id)
    if items and (ordinary or handover or conflict):
        eligible = conflict or (not native_command and substantial(message))
        if handover:
            eligible = not message or substantial(message)
            context.stage = "fresh"
        elif conflict:
            context.stage = "conflict"
        elif stalled:
            context.stage, context.reason = "stalled", stalled
        context.reason = context.reason or knowledge.REASONS.get(context.stage, "")
        if eligible:
            fitting = [item for item in items if item.category in knowledge.STAGES[context.stage]]
            if context.reason != context.last_reason:
                commands = knowledge.active(db, folder, fitting, path)
            # If a stall has no fitting offer, old entries still get their ordinary task cue when due.
            if context.stage == "other":
                candidates = [item for item in items if item.category in knowledge.STAGES["task"]]
            elif context.stage == "stalled" and not commands:
                candidates = [item for item in items if not item.category]
            else:
                candidates = []
            available = knowledge.active(db, folder, candidates, path)
            if available:
                state = session_state(db, native_id)
                due, _ = task_cadence(state)
                if due:
                    task_reason = {"compaction": "after compaction", "five turns since the last": "five turns later",
                                   "fresh hand-over": "after hand-over"}.get(due, knowledge.REASONS["task"])
                    if task_reason == context.last_reason:
                        available = [item for item in available if not item.category]
                    commands = available
                    if commands or context.stage == "other":
                        context.stage, context.reason = "task", task_reason
            elif context.stage == "other" and task_due_without_offer(db, native_id):
                context.stage = "task"

        if ordinary and not native_command and (question := knowledge.map_question(message)):
            maps = [item for item in items if isinstance(item, knowledge.CodeMap)]
            if available := knowledge.active(db, folder, maps, path):
                others = tuple(item for item in commands if not isinstance(item, knowledge.CodeMap))
                commands = (replace(available[0], question=question), *others)
                if not others:
                    context.stage, context.reason = "structure", knowledge.REASONS["structure"]

    hint, why = (None, "")
    if ordinary:
        hint, why = await prepare(db, folder, native_id, agent, message, catalog=catalog, state=state,
                                  commands=commands if context.stage == "task" else ())
    if commands:
        if hint and hint.offered:
            hint = replace(hint, knowledge_reason=context.reason)
        else:
            hint = retrieval_hint(hint, commands, context.reason)
            if hint and hint.offered:
                why = "cue: " + context.reason
    return hint, why, context


def totals(db, folder, catalog):
    named, used = Counter(), Counter()
    cues, cues_used = 0, 0
    by_resource = defaultdict(set)
    for item in catalog.entries:
        key = item.agent, item.key
        by_resource[item.agent, item.resource].add(key)
        if item.native_skill:
            by_resource[item.agent, item.native_skill].add(key)
    last_turn, used_here = None, set()
    for turn, agent, outcome, kind, payload in db.execute("""
        SELECT t.id, s.agent, t.outcome, e.kind, CASE WHEN json_valid(e.payload) THEN e.payload ELSE '{}' END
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
                used_here.update(by_resource.get((agent, key), ()))
        elif outcome == "completed":
            hint, result = data["skill_hint"], data.get("skill_used")
            if hint.get("kind") == "cue" and hint.get("skill_cue", True):
                cues += 1
                cues_used += bool(result)
            elif key := hint.get("key"):
                named[agent, key] += hint.get("kind") == "named"
                if result is True:  # Also handles older receipts without a tool event.
                    used_here.add((agent, key))
    used.update(used_here)
    return named, used, cues, cues_used


def pin_keys(db, key):
    value = sessions.setting(db, key, "")
    if value.startswith("["):
        return json.loads(value)
    return [value] if value else []


def change_selection(db, folder, key, matches, option, catalog):
    try:
        with db:
            # Take the write lock before reading the current list.
            db.execute("INSERT OR IGNORE INTO settings(key, value) VALUES (?, '')", (key,))
            blocked = blocked_keys(db, folder)
            pins = [pin for pin in pin_keys(db, key) if pin not in blocked]
            matched_keys = {item.key for item in matches}
            if option == "pin":
                item = min(matches, key=lambda item: not item.source.startswith("folder "))
                if matched_keys & blocked:
                    return f"{display_name(item.name)} is blocked. Unblock it first."
                if len(item.name) > MAX_NAME:
                    return f"{display_name(item.name)}: name too long to hint."
                available = {skill.key for skill in catalog.entries if len(skill.name) <= MAX_NAME}
                pins = [pin for pin in pins if pin in available]
                if item.key not in pins:
                    if len(pins) >= 3:
                        return "This folder already has three pins. Unpin one first."
                    pins.append(item.key)
            if option in ("block", "unblock"):
                pairs = [(setting_key(folder, "block", item.key), "on" if option == "block" else "off")
                         for item in matches]
                sessions._put_settings(db, pairs)
            if option in ("block", "unpin"):
                pins = [pin for pin in pins if pin not in matched_keys]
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
        last = history.folder_user_values(db, folder, "skill_why").fetchone()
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
            too_long = len(item.name) > MAX_NAME
            tags = (" · blocked" if item.key in blocked else
                    " · pinned" if item.key in pins and not too_long else "")
            if too_long:
                tags += " · name too long to hint"
            description = quote(item.text, inline=True, limit=105)
            key = item.agent, item.key
            lines.append(f"{display_name(item.name)} · {item.source}{tags} · named {named[key]}"
                         f" · used {used[key]}\n  {description}")
        return "\n".join(lines if catalog.entries else [*lines, "No skills found for this folder."])
    matches = catalog.names.get(name.removeprefix("/").casefold())
    if not matches:
        return f"No indexed skill named {quote(name, inline=True, limit=64)}."
    if error := change_selection(db, folder, pin_key, matches, option, catalog):
        return error
    status = {"block": "blocked", "unblock": "unblocked", "pin": "pinned", "unpin": "unpinned"}[option]
    return f"{quote(name, inline=True)} {status}."


READERS = {"cat", "sed", "head", "tail", "less", "more", "bat", "rg", "grep", "awk", "nl", "wc", "cut"}
SHELLS = {"sh", "bash", "dash", "zsh", "ksh"}


def shell_reads(command, folder, depth=0):
    """Recognize literal operands to common file readers, including shell command strings."""
    if not command or depth == 8:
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
                folder = Path(folder) / segment[1]
            elif (len(segment) >= 3 and Path(segment[0]).name in SHELLS
                  and segment[1] in {"-c", "-lc", "-cl"}):
                found.update(shell_reads(segment[2], folder, depth + 1))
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
            skip += 1
        elif options and arg in ("-e", "--regexp", "-g", "--glob", "-A", "-B", "-C", "-m"):
            skip += 1
        elif options and arg.startswith("-"):
            continue
        elif skip:
            skip -= 1
        else:
            files.append(arg)
    return {Path(folder) / path for path in files if not (path.startswith("~") or set(path) & set("$*?[]"))}


class Accesses:
    """Gather structured Skill calls and completed file reads from one tool stream."""

    def __init__(self, folder, entries):
        self.folder = folder
        self.entries = entries
        self.resources = {item.path: item.resource for item in entries}
        self.pending = {}
        self.keys = set()
        self.native_names = set()

    def tool(self, event):
        found = set()
        if event.skill:
            self.native_names.add(event.skill)
            found.add(digest("claude:" + event.skill.casefold()))
        if self.resources:
            reads = {Path(self.folder) / path for path in event.read_paths}
            reads.update(shell_reads(event.command, event.cwd or self.folder))
            if reads:
                self.pending.setdefault(event.id, set()).update(reads)
        if event.state in ("ok", "error", "denied"):
            paths = self.pending.pop(event.id, ())
            if event.state == "ok":
                for path in paths:
                    try:
                        if key := self.resources.get(path.resolve(strict=True)):
                            found.add(key)
                    except (OSError, RuntimeError, ValueError):
                        continue
        fresh = found - self.keys
        self.keys.update(fresh)
        return sorted(fresh)

    def used(self, item):
        return item.resource in self.keys or item.native_skill in self.keys

    def names(self):
        by_name = {item.name.casefold(): item.name for item in self.entries if self.used(item)}
        for name in sorted(self.native_names):
            if name:
                by_name.setdefault(name.casefold(), name)
        return tuple(sorted({display_name(name) for name in by_name.values()}, key=str.casefold))
