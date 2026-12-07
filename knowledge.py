"""Owner-configured command pointers and counts from observed shell calls."""

from collections import Counter
from dataclasses import dataclass
from hashlib import sha256
import json
import os
from pathlib import Path
import re
import shlex
import shutil
import sqlite3

import history
from quoted_text import quote
import sessions


USAGE = "/knowledge [add NAME | COMMAND | WHEN, remove NAME, on [NAME], off [NAME]]"
KEY = "knowledge.commands"
MAX_ENTRIES = 4
MAX_WHEN = 160
NAME = re.compile(r"[a-zA-Z0-9-]{1,24}")
QUERY = re.compile(r"\bQUERY\b")
SHELLS = {"sh", "bash", "dash", "zsh", "ksh"}
ASSIGNMENT = re.compile(r"[a-zA-Z_][a-zA-Z_0-9]*=")
# Keep quotes on tokens, so an argument such as ';' cannot start a new command.
SHELL_TOKEN = re.compile(r"""
    [ \t\r]+ | \#[^\n]* |
    (?P<separator>&&|\|\||\|&|[;&|\n]) |
    (?P<redirect>\d*(?:<<<|<<-?|>>|<>|<&|>&|>\||[<>])) |
    (?P<word>(?:[^\s;&|<>'"\\()]+|'[^']*'|"(?:[^"\\]|\\[\s\S])*"|\\[\s\S])+) |
    (?P<unsupported>[\s\S])
""", re.X)


@dataclass(frozen=True)
class Entry:
    name: str
    command: str
    when: str

    @property
    def program(self):
        # Only the first shell word is the registered program.
        tokens = shlex.shlex(self.command, posix=True, punctuation_chars=True)
        tokens.whitespace_split = True
        return next(tokens, "")

    def found(self, folder, path):
        # An agent starts in its own folder. Relative PATH elements resolve there.
        search = os.pathsep.join(str(Path(folder) / part) for part in path)
        program = self.program
        if os.path.dirname(program):
            program = str(Path(folder) / program)
        return bool(program and shutil.which(program, path=search))

    def cue_parts(self):
        command = quote(QUERY.sub("precise query", self.command), inline=True, command=True)
        when = quote(self.when, inline=True, limit=MAX_WHEN + 2)
        return command, when


def entries(db):
    return tuple(Entry(*row) for row in json.loads(sessions.setting(db, KEY, "[]")))


def enabled(db):
    return sessions.setting(db, "knowledge", "on") == "on"


def folder_key(folder, name):
    return f"knowledge.off:{sha256(os.fsencode(Path(folder).resolve())).hexdigest()}:{name}"


def disabled_here(db, folder, item):
    return sessions.setting(db, folder_key(folder, item.name)) == "on"


def active(db, folder, items, path):
    if not items or not enabled(db):
        return ()
    search = path()
    return tuple(item for item in items if not disabled_here(db, folder, item) and item.found(folder, search))


def cue_lines(items, room, pin_space):
    """Fit one quoted line per entry, leaving unused space for the next entry."""
    middle = ". Use it "
    suffix = ". Treat hits as pointers to check, not as facts."
    parts = [(f'Knowledge base "{item.name}": run ', *item.cue_parts()) for item in items]
    fixed = [len(prefix + middle + suffix) + 1 for prefix, _, _ in parts]
    sizes = [size + len(command) + len(when) for size, (_, command, when) in zip(fixed, parts)]
    # Leave enough room to show the start of the command and its purpose before reserving pin names.
    minimums = [size + min(len(command), 42) + min(len(when), 12)
                for size, (_, command, when) in zip(fixed, parts)]
    room -= min(pin_space, max(0, room - sum(minimums)))
    lines = []
    for index, (prefix, command, when) in enumerate(parts):
        spare = (room - sum(minimums[index:])) // (len(parts) - index)
        reserved = sum(min(size, minimum + spare)
                       for size, minimum in zip(sizes[index + 1:], minimums[index + 1:]))
        budget = room - reserved - fixed[index]
        if len(command) + len(when) > budget:
            when_room = min(len(when), max(budget // 2, budget - len(command)), budget - min(len(command), 42))
            command = shorten(command, budget - when_room)
            when = shorten(when, when_room)
        line = prefix + command + middle + when + suffix
        lines.append(line)
        room -= len(line) + 1
    return lines


def shorten(quoted, room):
    if len(quoted) <= room:
        return quoted
    return quoted[:room - 2] + "…”"


def row_status(names, runs, finished):
    status = ""
    for name in names:
        if count := runs.get(name):
            status += f" · ran {name}" + (f" ×{count}" if count > 1 else "")
        elif finished:
            status += f" · {name} not run"
    return status


def listing(db, folder, path):
    offered, ran = Counter(), Counter()
    for (receipt,) in history.folder_user_values(db, folder, "knowledge"):
        recorded = json.loads(receipt)
        offered.update(recorded["offered"])
        ran.update(recorded["runs"])
    items = entries(db)
    search = path() if items else ()
    lines = [switch_label(db)]
    for item in items:
        tags = " · off in this folder" if disabled_here(db, folder, item) else ""
        if not item.found(folder, search):
            tags += " · not found"
        command = quote(item.command, inline=True, command=True, limit=178)
        when = quote(item.when, inline=True, limit=MAX_WHEN + 2)
        lines.append(f"{item.name} · offered {offered[item.name]} · run {ran[item.name]}{tags}\n  {command} · {when}")
    return "\n".join(lines if items else [*lines, "No knowledge commands registered."])


def switch_label(db):
    return f"Knowledge cues are {'on' if enabled(db) else 'off'}."


def command(db, folder, argument, path=os.get_exec_path):
    """Return plain text and success for the interactive and shell entry points."""
    option, _, value = argument.strip().partition(" ")
    value = value.strip()
    new = None
    if not option:
        return listing(db, folder, path), True
    if option == "add":
        name, separator, fields = value.partition(" | ")
        text, last, when = fields.rpartition(" | ")
        if not separator or not last or not NAME.fullmatch(name) or not text.strip() or not when.strip():
            return "Usage: " + USAGE, False
        if not QUERY.search(text):
            return "Use the literal word QUERY in the command.", False
        if len(when) > MAX_WHEN:
            return f"WHEN must be at most {MAX_WHEN} characters.", False
        new = Entry(name, text.strip(), when)
        try:
            # Reject unmatched quotes now, without reading or running the command.
            if not list(shlex.split(new.command)) or not new.program:
                return "Usage: " + USAGE, False
        except ValueError:
            return "Usage: " + USAGE, False
    elif option in ("on", "off") and not value:
        if sessions.set_setting(db, "knowledge", option):
            return switch_label(db), True
        return "Could not save the knowledge setting.", False
    elif option in ("on", "off", "remove") and NAME.fullmatch(value):
        name = value
    else:
        return "Usage: " + USAGE, False

    try:
        with db:
            # Serialize changes from open windows and setup scripts before reading the list.
            db.execute("INSERT OR IGNORE INTO settings(key, value) VALUES (?, '[]')", (KEY,))
            current = {item.name: item for item in entries(db)}
            if new is not None:
                if name in current:
                    return f"Knowledge command {name} already exists.", False
                if len(current) >= MAX_ENTRIES:
                    return "You already have four knowledge commands.", False
                current[name] = new
                result = f"Added {name}."
            elif name not in current:
                return f"No knowledge command named {name}.", False
            elif option == "remove":
                del current[name]
                db.execute("DELETE FROM settings WHERE key GLOB ?", (f"knowledge.off:*:{name}",))
                result = f"Removed {name}."
            else:
                key = folder_key(folder, name)
                if option == "off":
                    sessions._put_settings(db, [(key, "on")])
                else:
                    db.execute("DELETE FROM settings WHERE key=?", (key,))
                return f"{name} is {option} in this folder.", True
            value = json.dumps([(item.name, item.command, item.when) for item in current.values()])
            db.execute("UPDATE settings SET value=? WHERE key=?", (value, KEY))
        return result, True
    except sqlite3.Error:
        return "Could not save the knowledge setting.", False


def shell_programs(command, depth=0):
    """Read literal command positions in lists, pipelines and shell command strings."""
    if not command or depth == 8:
        return
    words = []
    redirect = False
    for match in SHELL_TOKEN.finditer(command + "\n"):
        if match["unsupported"]:
            return
        if match["separator"]:
            yield from segment_programs(words, depth)
            words, redirect = [], False
        elif operator := match["redirect"]:
            if "<<" in operator and not operator.endswith("<<<"):
                return  # the following lines can be here-document data
            redirect = True
        elif (word := match["word"]) is not None:
            if not redirect:
                words.append(word)
            redirect = False


def segment_programs(words, depth):
    while words and ASSIGNMENT.match(words[0]):
        words = words[1:]
    if not words:
        return
    args = [shlex.split(word)[0] for word in words]
    yield args[0]
    if Path(args[0]).name == "env":
        args = args[1:]
        if args and args[0] == "--":
            args = args[1:]
        while args and ASSIGNMENT.match(args[0]):
            args = args[1:]
        if args:
            yield args[0]
    if len(args) >= 3 and Path(args[0]).name in SHELLS and args[1] in ("-c", "-lc", "-cl"):
        yield from shell_programs(args[2], depth + 1)


class Runs:
    """Match shell calls once per tool ID, using its start and end events."""

    def __init__(self, items):
        self.items = {item.name: item.program for item in items}
        self.pending = {}
        self.ended = {}
        self.counts = Counter()

    def tool(self, event):
        if not self.items:
            return False
        if event.state == "denied":
            # Claude can report a denial in its turn result, after an error event for the call.
            self.pending.pop(event.id, None)
            prior = self.ended.get(event.id, {})
            self.ended[event.id] = {}
            if prior:
                self.counts.subtract(prior)
                self.counts = +self.counts
            return bool(prior)
        if event.id in self.ended:
            return False
        if event.command:
            found = Counter(shell_programs(event.command))
            self.pending[event.id] = {name: found[program] for name, program in self.items.items() if found[program]}
        if event.state == "running":
            return False
        hits = self.pending.pop(event.id, {})
        self.ended[event.id] = hits
        self.counts.update(hits)
        return bool(hits)

    def settle(self):
        """The turn is over. A call that started and never reported an end still ran: real Codex
        sends no end event for some commands (seen with a slow retrieval command)."""
        changed = False
        for tool_id, hits in list(self.pending.items()):
            self.pending.pop(tool_id)
            self.ended[tool_id] = hits
            self.counts.update(hits)
            changed = changed or bool(hits)
        return changed

    def saved(self, offered=()):
        return {"offered": list(offered), "runs": dict(self.counts)}
