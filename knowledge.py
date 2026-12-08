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
MAX_COMMAND = 200
MAX_WHEN = 160
NAME = re.compile(r"[a-zA-Z0-9-]{1,24}")
QUERY = re.compile(r"\bQUERY\b")
TEMPLATE_PART = re.compile(r"""'[^']*'|"(?:[^"\\]|\\[\s\S])*"|\\[\s\S]|\bQUERY\b""")
SAVED_WARNING = "The saved knowledge list could not be read. Add the entries again."
SHELLS = {"sh", "bash", "dash", "zsh", "ksh"}
ASSIGNMENT = re.compile(r"[a-zA-Z_][a-zA-Z_0-9]*=")
SHELL_OPERATOR = re.compile(r"""
    [ \t\r]+ | \\\n | \#[^\n]* |
    (?P<redirect>\d*(?:<<<|<<-?|>>|<>|<&|>&|>\||[<>])) |
    (?P<separator>&&|\|\||\|&|[;&|\n]) |
    (?P<group>[()])
""", re.X)
# Keep shell quotes until a word's role is known.
EXPANSION = r'(?P<substitution>\$\()|(?P<backtick>`(?:[^`\\]|\\[\s\S])*`)|(?P<quote>")'
WORD_PART = re.compile(EXPANSION + r"""|'[^']*'|\\[\s\S]|[^\s;&|<>'"`\\()$]+|\$""")
QUOTED_PART = re.compile(EXPANSION + r"""|\\[\s\S]|[^"`\\$]+|\$""")
CONTROL_PREFIXES = {"if", "then", "elif", "else", "while", "until", "do", "!", "{"}
CONTROL_HEADERS = {"for", "select", "case", "fi", "done", "esac", "}"}
WRAPPER_OPTIONS = {
    "command": (),
    "env": ("-u", "--unset", "-C", "--chdir", "-a", "--argv0"),
    "exec": ("-a",),
    "nice": ("-n", "--adjustment"),
    "nohup": (),
    "setsid": (),
    "stdbuf": (),
    "sudo": ("-u", "--user", "-g", "--group", "-C", "--close-from", "-D", "--chdir",
             "-p", "--prompt", "-R", "--chroot", "-T", "--command-timeout"),
    "time": ("-f", "--format", "-o", "--output"),
    "timeout": ("-k", "--kill-after", "-s", "--signal"),     # then the duration, then the command
    "xargs": ("-a", "--arg-file", "-d", "--delimiter", "-E", "-I", "-L", "-n", "--max-args",
              "-P", "--max-procs", "-s", "--max-chars"),
}
WRAPPER_QUERIES = {
    "command": {"-v", "-V"},
    "env": {"-S", "--split-string"},
    "sudo": {"-l", "--list", "-v", "--validate", "-V", "--version"},
}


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

    @property
    def too_long(self):
        return len(self.command) > MAX_COMMAND

    def cue_parts(self):
        template = quote(self.command, inline=True, command=True)

        def example(match):
            part = match[0]
            return '"precise query"' if part == "QUERY" else QUERY.sub("precise query", part)

        command = TEMPLATE_PART.sub(example, template)
        when = quote(self.when, inline=True, limit=MAX_WHEN + 2)
        return (command if command != template else ""), when


def entries(db):
    return read_entries(db)[0]


def saved_text(db, key, default):
    # Read raw bytes so invalid UTF-8 in a hand-edited TEXT row can be ignored.
    row = db.execute("SELECT CASE WHEN typeof(value)='text' THEN CAST(value AS BLOB) END "
                     "FROM settings WHERE key=?", (key,)).fetchone()
    if row is None:
        return default
    try:
        return row[0].decode() if row[0] is not None else None
    except UnicodeDecodeError:
        return None


def read_entries(db):
    raw = saved_text(db, KEY, "[]")
    try:
        rows = json.loads(raw) if isinstance(raw, str) else None
    except (ValueError, RecursionError):
        return (), True
    if not isinstance(rows, list):
        return (), True
    items = {}
    damaged = len(rows) > MAX_ENTRIES
    for row in rows[:MAX_ENTRIES]:
        if not isinstance(row, list) or len(row) != 3 or not all(isinstance(field, str) for field in row):
            damaged = True
            continue
        item = Entry(*row)
        if item.name in items or not valid_entry(item):
            damaged = True
            continue
        items[item.name] = item
    return tuple(items.values()), damaged


def valid_entry(item):
    if not (NAME.fullmatch(item.name) and QUERY.search(item.command) and item.when.strip()):
        return False
    try:
        # NUL and unpaired surrogates cannot be used in executable paths.
        item.command.encode()
        item.when.encode()
        return "\0" not in item.command and bool(shlex.split(item.command) and item.program)
    except ValueError:
        return False


def enabled(db):
    return read_switch(db, "knowledge", "on")[0]


def read_switch(db, key, default):
    value = saved_text(db, key, default)
    if value in ("on", "off"):
        return value == "on", False
    return default == "on", True


def folder_key(folder, name):
    return f"knowledge.off:{sha256(os.fsencode(Path(folder).resolve())).hexdigest()}:{name}"


def disabled_here(db, folder, item):
    return read_switch(db, folder_key(folder, item.name), "off")[0]


def active(db, folder, items, path):
    if not items or not enabled(db):
        return ()
    search = path()
    return tuple(item for item in items if not item.too_long and not disabled_here(db, folder, item)
                 and item.found(folder, search))


def cue_lines(items, room, pin_space):
    """Fit complete examples. Share extra room among their descriptions."""
    middle = ". Use it "
    suffix = ". Treat hits as pointers to check, not as facts."
    selected = []
    for item in items:
        command, when = item.cue_parts()
        prefix = f'Knowledge base "{item.name}": run {command}{middle}'
        minimum = min(len(when), 12)
        cost = len(prefix) + minimum + len(suffix) + 1
        if command and cost <= room:
            selected.append((item.name, prefix, when, minimum))
            room -= cost
    room = max(0, room - pin_space)
    for index, (name, prefix, when, minimum) in enumerate(selected):
        description = shorten(when, minimum + room // (len(selected) - index))
        room -= len(description) - minimum
        yield name, prefix + description + suffix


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
    items, damaged = read_entries(db)
    globally_on, bad_global = read_switch(db, "knowledge", "on")
    damaged = damaged or bad_global
    search = path() if items else ()
    lines = [switch_label(globally_on)]
    for item in items:
        disabled, bad_folder = read_switch(db, folder_key(folder, item.name), "off")
        damaged = damaged or bad_folder
        tags = " · off in this folder" if disabled else ""
        if item.too_long:
            tags += " · too long"
        elif not item.found(folder, search):
            tags += " · not found"
        command = quote(item.command, inline=True, command=True, limit=178)
        when = quote(item.when, inline=True, limit=MAX_WHEN + 2)
        lines.append(f"{item.name} · offered {offered[item.name]} · run {ran[item.name]}{tags}\n  {command} · {when}")
    if damaged:
        lines.insert(0, SAVED_WARNING)
    if not items:
        lines.append("No knowledge commands registered.")
    return "\n".join(lines)


def switch_label(on):
    return f"Knowledge cues are {'on' if on else 'off'}."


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
        text = text.strip()
        if len(text) > MAX_COMMAND:
            return f"Command is too long ({MAX_COMMAND} characters at most).", False
        if not QUERY.search(text):
            return "Use the literal word QUERY in the command.", False
        if len(when) > MAX_WHEN:
            return f"WHEN must be at most {MAX_WHEN} characters.", False
        new = Entry(name, text, when)
        if not valid_entry(new):
            return "Usage: " + USAGE, False
    elif option in ("on", "off") and not value:
        if sessions.set_setting(db, "knowledge", option):
            return switch_label(option == "on"), True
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
    """Read literal invocations from the command text without running or expanding it."""
    return shell_list(command, 0, depth)[1]


def shell_list(command, pos, depth):
    if depth >= 8:
        return len(command), []
    programs = []
    words = []
    redirect = False
    while pos < len(command):
        match = SHELL_OPERATOR.match(command, pos)
        if match is None:
            pos, word, nested = shell_word(command, pos, depth)
            if word is None:
                break
            programs.extend(nested)
            if not redirect:
                words.append(word)
            redirect = False
            continue
        pos = match.end()
        if operator := match["redirect"]:
            if "<<" in operator and not operator.endswith("<<<"):
                break  # the rest may contain here-document data
            redirect = True
        elif match["separator"] or match["group"]:
            programs.extend(segment_programs(words, depth))
            words, redirect = [], False
            if match["group"] == ")":
                return pos, programs
            if match["group"] == "(":
                pos, nested = shell_list(command, pos, depth + 1)
                programs.extend(nested)
    programs.extend(segment_programs(words, depth))
    return len(command), programs


def shell_word(command, pos, depth, quoted=False):
    parts = []
    programs = []
    pattern = QUOTED_PART if quoted else WORD_PART
    while match := pattern.match(command, pos):
        part = match[0]
        pos = match.end()
        if match["quote"]:
            if quoted:
                return pos, "".join(parts), programs
            pos, content, nested = shell_word(command, pos, depth, quoted=True)
            if content is None:
                return pos, None, programs
            part = f'"{content}"'
            programs.extend(nested)
        elif match["substitution"]:
            arithmetic = command.startswith("(", pos)
            pos, nested = shell_list(command, pos, depth + 1)
            if not arithmetic:
                programs.extend(nested)
            part = "\0"
        elif match["backtick"]:
            programs.extend(shell_programs(part[1:-1], depth + 1))
            part = "\0"
        if part != "\\\n":
            parts.append(part)
    return pos, "".join(parts) if parts and not quoted else None, programs


def argument_index(args, options):
    """Skip leading options, consuming the value of options that take one."""
    index = 0
    while index < len(args) and args[index].startswith("-") and args[index] != "-":
        option = args[index]
        index += 1
        if option == "--":
            break
        if option in options:
            index += 1
    return index


def segment_programs(words, depth):
    for index, word in enumerate(words):
        if word not in CONTROL_PREFIXES and not ASSIGNMENT.match(word):
            if word not in CONTROL_HEADERS:
                yield from invocation([shlex.split(arg)[0] for arg in words[index:]], depth)
            return


def invocation(args, depth):
    while args:
        program = os.path.basename(args[0])
        if not program or "\0" in args[0]:
            return
        yield program
        args = args[1:]
        if program in SHELLS:
            for index, arg in enumerate(args):
                if arg in ("--", "-") or not arg.startswith("-"):
                    break
                if re.fullmatch(r"-[a-zA-Z]*c[a-zA-Z]*", arg) and index + 1 < len(args):
                    yield from shell_programs(args[index + 1], depth + 1)
                    break
            return
        if program not in WRAPPER_OPTIONS:
            return
        index = argument_index(args, WRAPPER_OPTIONS[program])
        if WRAPPER_QUERIES.get(program, set()).intersection(args[:index]):
            return
        if program in ("env", "sudo"):
            while index < len(args) and ASSIGNMENT.match(args[index]):
                index += 1
        if program == "timeout":
            index += 1
        args = args[index:]


class Runs:
    """Match shell calls once per tool ID, using its start and end events."""

    def __init__(self, items):
        self.items = {item.name: os.path.basename(item.program) for item in items}
        self.pending = {}
        self.ended = {}
        self.counts = Counter()

    def tool(self, event):
        if not self.items:
            return False
        if event.state == "denied" or event.hook_blocked:
            # The tool never ran. A denial can arrive after an error event for the call.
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
