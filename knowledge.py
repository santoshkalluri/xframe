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
import time

import history
import redact
from textsafe import path_key
from quoted_text import quote
import sessions
import structure_map


USAGE = "/knowledge [add NAME | COMMAND | WHEN [| CATEGORY], queries NAME, remove NAME, on [NAME], off [NAME]]"
KEY = "knowledge.commands"
MAX_ENTRIES = 4
MAX_COMMAND = 200
MAX_WHEN = 160
NAME = re.compile(r"[a-zA-Z0-9-]{1,24}")
QUERY = re.compile(r"\bQUERY\b")
TEMPLATE_PART = re.compile(r"""'[^']*'|"(?:[^"\\]|\\[\s\S])*"|\\[\s\S]|\bQUERY\b""")
SAVED_WARNING = "The saved knowledge list could not be read. Add the entries again."
# Uncategorised entries keep the original task cue cadence.
STAGES = {
    "task": ("", "methodology", "technical", "historical", "source"),
    "stalled": ("methodology", "technical", "historical"),
    "conflict": ("technical", "historical", "source"),
    "fresh": ("historical", "session"),
    "structure": (),  # A direct question selects the project map only.
    "other": (),
}
CATEGORIES = sorted(set().union(*STAGES.values()) - {""})
REASONS = {"structure": "structure question", "task": "task start", "conflict": "evidence conflicts", "fresh": "fresh hand-over"}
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
    category: str = ""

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


MAP_NAME = "code map"
MAP_QUESTION = re.compile(
    r"^\s*(?:please\s+)?(?P<form>where (?:is|are)|who calls|what (?:breaks|would break) if i change)\s+",
    re.I)


def map_question(message):
    match = MAP_QUESTION.match(message, 0, 160)
    if not match:
        return None
    form = match["form"].lower()
    if form.startswith("where"):
        operation = "query"
    elif form == "who calls":
        operation = "explain"
    else:
        operation = "impact"
    tail = message[match.end():] if len(message) - match.end() <= 100 else ""
    subject = tail.strip().rstrip("?.").strip()
    if operation == "impact" and "::" not in subject:
        subject = "FILE::SYMBOL"
    elif not re.fullmatch(r"[\w./: -]{1,96}", subject):
        subject = "search terms" if operation == "query" else "FILE::SYMBOL"
    return operation, subject


def map_lookup(args, cwd, database):
    selected = None
    if args[:1] == ["--db"] and len(args) >= 2:
        selected, args = args[1], args[2:]
    elif args and args[0].startswith("--db="):
        selected, args = args[0][5:], args[1:]
    if selected is not None:
        if os.path.abspath(os.path.join(cwd, selected)) != str(database):
            return None
    elif not Path(cwd).is_relative_to(database.parent.parent):
        return None
    if not args or args[0] not in ("query", "explain", "impact"):
        return None
    words = args[1:]
    if args[0] == "impact" and words[:1] == ["--depth"]:
        words = words[2:]
    if words[:1] == ["--"]:
        words = words[1:]
    return " ".join(words) if words else None


@dataclass(frozen=True, kw_only=True)
class CodeMap(Entry):
    project: structure_map.ProjectMap
    folder: str
    aliases: tuple = ()
    question: tuple = ("query", "search terms")

    def found(self, folder, path):
        return True  # The session's discovery already checked the file and executable.

    def cue(self):
        operation, subject = self.question
        db = os.path.relpath(structure_map.database(self.project.root), self.folder)
        command = shlex.join(structure_map.lookup_command("engram", db, operation, subject))
        refresh = "engram build " + os.path.relpath(self.project.root, self.folder)
        instruction = ("Use the qualified definition for FILE::SYMBOL. " if subject == "FILE::SYMBOL" else "")
        example = quote(command, inline=True, command=True)
        return (f'Knowledge base "{self.name}": run {example}. {instruction}Check the locations in your source.'
                + self.project.age_note(refresh))


def folder_entries(items, folder, path, *, refresh=False):
    folder = os.fspath(folder)
    project = structure_map.discover(folder, tuple(path()), refresh=refresh)
    if project and refresh:
        project.prepare()
    db = structure_map.database(project.root if project else Path(folder))
    aliases = []
    other = []
    for item in items:
        if os.path.basename(item.program) == "engram":
            args = shlex.split(item.command)[1:]
            if args == ["QUERY"] or map_lookup(args, folder, db) == "QUERY":
                aliases.append(item.name)
                continue
        other.append(item)
    if project:
        command = shlex.join(structure_map.lookup_command("engram", os.path.relpath(db, folder), "query", "QUERY"))
        other.insert(0, CodeMap(MAP_NAME, command, "Find definitions, callers and affected code",
                                "source", project=project, folder=folder, aliases=tuple(aliases)))
    return tuple(other)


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
        if not isinstance(row, list) or len(row) not in (3, 4) or not all(isinstance(field, str) for field in row):
            damaged = True
            continue
        item = Entry(*row)
        if item.name in items or not valid_entry(item):
            damaged = True
            continue
        items[item.name] = item
    return tuple(items.values()), damaged


def valid_entry(item):
    if item.category and item.category not in CATEGORIES:
        return False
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
    return any(read_switch(db, folder_key(folder, name), "off")[0]
               for name in (item.name, *getattr(item, "aliases", ())))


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
        if isinstance(item, CodeMap):
            line = item.cue()
            if len(line) + 1 <= room:
                yield item.name, line
                room -= len(line) + 1
            continue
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


def merge_map_receipt(aliases, offers, runs, sources):
    """Earlier releases could credit one shell invocation to multiple equivalent registrations."""
    names = {MAP_NAME, *aliases}
    offered = set(offers)
    if offered & names:
        offered = (offered - names) | {MAP_NAME}
    kept, occurrences, seen = [], Counter(), set()
    for row in sources:
        name = row["name"]
        if name not in names:
            kept.append(row)
            continue
        signature = (row.get("observed_at"), row["query"])
        occurrences[name, signature] += 1
        invocation = (signature, occurrences[name, signature])
        if invocation not in seen:
            kept.append({**row, "name": MAP_NAME})
            seen.add(invocation)
    # Old receipts can predate source rows. Keep the largest recorded count as a lower bound.
    merged = {name: count for name, count in runs.items() if name not in names}
    if names.intersection(runs):
        merged[MAP_NAME] = max(len(seen), *(runs.get(name, 0) for name in names))
    return offered, merged, kept


def quality(db, folder, items):
    """Read receipts newest first. Old offers predate stages and came from task cues."""
    def counters():
        return dict(offered=0, run=0, unoffered=0, used_after=0)

    result = {item.name: dict(name=item.name, category=item.category or None,
                             totals=counters(), stages={s: counters() for s in STAGES}, queries=[])
              for item in items}
    if not result:
        return result
    aliases = {alias for item in items for alias in getattr(item, "aliases", ())}
    rows = db.execute("""
        SELECT json_extract(u.payload,'$.knowledge'), json_extract(u.payload,'$.knowledge_stage'),
               coalesce(json_extract(b.payload,'$.knowledge_sources'), json_extract(u.payload,'$.knowledge_sources')), t.started
        FROM agent_sessions s JOIN turns t ON t.native_id=s.native_id
        JOIN turn_events u ON u.turn_id=t.id AND u.kind='user' AND json_valid(u.payload)
        LEFT JOIN turn_events b ON b.turn_id=t.id AND b.kind='chat_evidence' AND json_valid(b.payload)
        WHERE s.workspace=? AND json_type(u.payload,'$.knowledge')='object'
        ORDER BY t.id DESC, u.seq DESC
    """, (path_key(folder),))
    for receipt, stage, sources, started in rows:
        saved = json.loads(receipt)
        offers, runs = saved.get("offered", []), saved.get("runs", {})
        sources = json.loads(sources or "[]")
        if aliases.intersection(offers) or aliases.intersection(runs):
            offers, runs, sources = merge_map_receipt(aliases, offers, runs, sources)
        stage = stage if stage in STAGES else ("task" if offers else "other")
        for name in set(offers) | runs.keys():
            if name not in result:
                continue
            row = result[name]
            count = runs.get(name, 0)
            for bucket in (row["totals"], row["stages"][stage]):
                bucket["offered"] += name in offers
                bucket["run"] += count
                bucket["unoffered"] += count if name not in offers else 0
        for source in reversed(sources):
            if row := result.get(source["name"]):
                if source.get("used_after"):
                    row["totals"]["used_after"] += 1
                    row["stages"][stage]["used_after"] += 1
                recent = row["queries"]
                stamp = source.get("observed_at", started)
                if len(recent) < 5 or stamp > recent[-1]["observed_at"]:
                    recent.append({**source, "stage": stage, "observed_at": stamp})
                    recent.sort(key=lambda query: query["observed_at"], reverse=True)
                    del recent[5:]
    return result


def counts_line(counts):
    return (f"offered {counts['offered']} · run {counts['run']} · "
            f"run unoffered {counts['unoffered']} · used after {counts['used_after']}")


def listing(db, folder, path, *, as_json=False):
    items, damaged = read_entries(db)
    items = folder_entries(items, folder, path, refresh=True)
    globally_on, bad_global = read_switch(db, "knowledge", "on")
    damaged = damaged or bad_global
    report = quality(db, folder, items)
    if as_json:
        return json.dumps(dict(enabled=globally_on, entries=list(report.values())), ensure_ascii=False)
    search = path() if items else ()
    lines = [switch_label(globally_on)]
    for item in items:
        disabled, bad_folder = read_switch(db, folder_key(folder, item.name), "off")
        damaged = damaged or bad_folder
        tags = ""
        if isinstance(item, CodeMap):
            tags = " · found"
            if item.aliases:
                tags += " · registered as " + ", ".join(item.aliases)
            disabled = disabled_here(db, folder, item)
        if disabled:
            tags += " · off in this folder"
        if item.too_long:
            tags += " · too long"
        elif not item.found(folder, search):
            tags += " · not found"
        command = quote(item.command, inline=True, command=True)
        when = quote(item.when, inline=True, limit=MAX_WHEN + 2)
        row = report[item.name]
        counts = row["totals"]
        category = f" · {item.category}" if item.category else ""
        lines.append(f"{item.name} · offered {counts['offered']} · run {counts['run']}{tags}{category}"
                     f" · run unoffered {counts['unoffered']} · used after {counts['used_after']}"
                     f"\n  {command} · {when}")
        for stage, counts in row["stages"].items():
            if any(counts.values()):
                lines.append(f"  {stage} · {counts_line(counts)}")
    if items:
        lines.append("Used after is a rough sign. The answer mentions a path or identifier from the output."
                     "\n/knowledge queries NAME opens the last five queries. Stages with no activity are zero.")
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
    if option == "queries":
        items = [item for item in folder_entries(entries(db), folder, path)
                 if value in (item.name, *getattr(item, "aliases", ()))]
        if value != MAP_NAME and not NAME.fullmatch(value):
            return "Usage: /knowledge queries NAME", False
        if not items:
            return f"No knowledge command named {value}.", False
        rows = quality(db, folder, items)[items[0].name]["queries"]
        return "\n".join([f"Recent queries · {value}", *(row["stage"] + " · " + source_line(row) for row in rows)]
                         + ([] if rows else ["No saved queries."])), True
    if option == "add":
        name, separator, fields = value.partition(" | ")
        text, last, when = fields.rpartition(" | ")
        category = ""
        prefix, pipe, description = text.rpartition(" | ")
        if pipe:
            try:
                shlex.split(prefix)
            except ValueError:
                pipe = ""  # The separator is inside a quoted command argument.
        if pipe and QUERY.search(prefix):
            if when.strip().lower() in (*CATEGORIES, "none"):
                text, category, when = prefix, when.strip().lower(), description.strip()
                if category == "none":
                    category = ""
            elif " " not in when.strip():
                # A legacy command may end in a pipeline followed by a one-word WHEN.
                try:
                    legacy_pipe = Entry(name, description, when).found(folder, path())
                except ValueError:
                    legacy_pipe = False
                if not legacy_pipe:
                    return "Choose a category: " + ", ".join(CATEGORIES) + ".", False
        if not separator or not last or not NAME.fullmatch(name) or not text.strip() or not when.strip():
            return "Usage: " + USAGE, False
        text = text.strip()
        if len(text) > MAX_COMMAND:
            return f"Command is too long ({MAX_COMMAND} characters at most).", False
        if not QUERY.search(text):
            return "Use the literal word QUERY in the command.", False
        if len(when) > MAX_WHEN:
            return f"WHEN must be at most {MAX_WHEN} characters.", False
        new = Entry(name, text, when, category)
        if not valid_entry(new):
            return "Usage: " + USAGE, False
    elif option in ("on", "off") and not value:
        if sessions.set_setting(db, "knowledge", option):
            return switch_label(option == "on"), True
        return "Could not save the knowledge setting.", False
    elif option in ("on", "off", "remove") and (NAME.fullmatch(value) or value == MAP_NAME and option != "remove"):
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
            elif name not in current and not (name == MAP_NAME and structure_map.discover(
                    os.fspath(folder), tuple(path()))):
                return f"No knowledge command named {name}.", False
            elif option == "remove":
                del current[name]
                db.execute("DELETE FROM settings WHERE key GLOB ?", (f"knowledge.off:*:{name}",))
                result = f"Removed {name}."
            else:
                names = (name,)
                for item in folder_entries(current.values(), folder, path):
                    if isinstance(item, CodeMap) and name in (item.name, *item.aliases):
                        names = (item.name, *item.aliases)
                        break
                if option == "off":
                    sessions._put_settings(db, [(folder_key(folder, names[0]), "on")])
                else:
                    db.executemany("DELETE FROM settings WHERE key=?", [(folder_key(folder, n),) for n in names])
                return f"{name} is {option} in this folder.", True
            rows = [[item.name, item.command, item.when] + ([item.category] if item.category else [])
                    for item in current.values()]
            value = json.dumps(rows)
            db.execute("UPDATE settings SET value=? WHERE key=?", (value, KEY))
        return result, True
    except sqlite3.Error:
        return "Could not save the knowledge setting.", False


def shell_programs(command, depth=0):
    """Read literal invocations from the command text without running or expanding it."""
    return [os.path.basename(args[0]) for args in shell_list(command, 0, depth)[1]]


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
            programs.extend(shell_list(part[1:-1], 0, depth + 1)[1])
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
        yield args
        args = args[1:]
        if program in SHELLS:
            for index, arg in enumerate(args):
                if arg in ("--", "-") or not arg.startswith("-"):
                    break
                if re.fullmatch(r"-[a-zA-Z]*c[a-zA-Z]*", arg) and index + 1 < len(args):
                    yield from shell_list(args[index + 1], 0, depth + 1)[1]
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


# Match a complete path, dotted name or code-shaped identifier. Plain prose is deliberately excluded.
REFERENCE = re.compile(r"[A-Za-z0-9_./-]+")
IDENTIFIER = re.compile(r"(?:[A-Za-z_][\w]*_[\w]+|[A-Za-z]+[A-Z][a-zA-Z0-9]*|[A-Z]{2,}[0-9]*)$")


def references(text):
    tokens = (m[0].rstrip(".") for m in REFERENCE.finditer(text))
    return {t for t in tokens if len(t) >= 3 and
            (IDENTIFIER.fullmatch(t) or re.search(r"(?:/|\.[a-zA-Z])[^/]*[a-zA-Z0-9_]", t))}


def source_line(row, *, with_time=False):
    lines = row["lines"]
    size = "output unavailable" if lines is None else f"{lines} line{'s' if lines != 1 else ''}"
    outcome = row.get("shell_status") or row["status"]
    if outcome == "ok" and lines == 0:
        outcome = "empty"
    line = f"{row['query']} · {outcome} · {size}"
    if with_time and row.get("observed_at") is not None:
        line += " · " + time.strftime("%H:%M:%S", time.localtime(row["observed_at"]))
    if "offered" in row:
        line += " · offered" if row["offered"] else " · run unoffered"
        if row.get("used_after"):
            line += " · used after"
    return line


def query_match(item, args):
    """Compare fixed arguments either side of QUERY, including an embedded --option=QUERY."""
    template = shlex.split(item.command)[1:]
    for index, token in enumerate(template):
        match = QUERY.search(token)
        if match is None:
            continue
        ending = template[index + 1:]
        if args[:index] != template[:index] or ending and args[-len(ending):] != ending:
            return None
        value = " ".join(args[index:len(args) - len(ending)])
        prefix, suffix = token[:match.start()], token[match.end():]
        if value.startswith(prefix) and value.endswith(suffix) and len(value) >= len(prefix) + len(suffix):
            return value[len(prefix):len(value) - len(suffix)]
    return None


def source_queries(items, args, cwd=None):
    # Multiple collections can be subcommands of the same executable.
    if not items:
        return
    arguments = args[1:]
    matches = []
    for item in items:
        if isinstance(item, CodeMap):
            query = map_lookup(arguments, os.path.join(item.folder, cwd or ""), structure_map.database(item.project.root))
            if query is None:
                continue
        else:
            query = query_match(item, arguments)
        matches.append((item, query))
    exact = [(item, query) for item, query in matches if query is not None]
    raw = shlex.join(arguments)
    masked = redact.command(raw)
    if len(exact) > 1:
        # Prefer the more specific template to a catch-all PROGRAM QUERY alias.
        shortest = min(len(query) for _, query in exact)
        exact = [(item, query) for item, query in exact if len(query) == shortest]
    for item, query in exact or (matches if len(items) == 1 else []):
        if masked != raw:
            # Preserve flag/value context and quoting when masking the whole argument list.
            query = masked
        elif query is None:
            query = " ".join(arguments)
        yield item.name, quote(query.replace("\0", "(shell expansion)"), inline=True, command=True)[1:-1]


def single_invocation(command, calls):
    """A literal call (possibly wrapped) has its own result. A shell list has only a combined result."""
    if not calls:
        return False
    for index, args in enumerate(calls[:-1]):
        program = os.path.basename(args[0])
        if program in SHELLS:
            script = next((word for flag, word in zip(args[1:], args[2:])
                           if re.fullmatch(r"-[a-zA-Z]*c[a-zA-Z]*", flag)), None)
            if not script or not single_invocation(script, calls[index + 1:]):
                return False
            break
        if program not in WRAPPER_OPTIONS or program == "xargs":
            return False
    pos = 0
    while pos < len(command):
        if op := SHELL_OPERATOR.match(command, pos):
            if op["separator"] or op["group"] or op["redirect"]:
                return False
            pos = op.end()
        else:
            pos, word, nested = shell_word(command, pos, 0)
            if word is None or nested:
                return False
    return True


def previous(db, native_id):
    """A single indexed previous-turn lookup. Read only the short fields needed to choose a cue."""
    row = db.execute("""
        SELECT id, outcome,
               (SELECT e.payload FROM turn_events e WHERE e.turn_id=t.id AND e.kind='knowledge_state'
                 ORDER BY e.seq DESC LIMIT 1),
               CASE WHEN outcome='interrupted' THEN EXISTS(
                   SELECT 1 FROM turn_events e WHERE e.turn_id=t.id AND e.kind='error') END
          FROM turns t WHERE t.native_id=? ORDER BY id DESC LIMIT 1
    """, (native_id,)).fetchone()
    if not row:
        return "", "", {}
    turn, outcome, summary, error = row
    if summary:
        saved = json.loads(summary)
        last, tail = saved.get("reason"), saved.get("tail", {})
    else:
        # Two adjacent saved replies can each supply one failure on the first send after an upgrade.
        last, tail = "", {}
        books = db.execute("""
            SELECT json_extract(e.payload,'$.commands') FROM turn_events e
             WHERE e.turn_id IN (SELECT id FROM turns WHERE native_id=? AND id<=? ORDER BY id DESC LIMIT 2)
               AND e.kind='chat_evidence' AND json_valid(e.payload) ORDER BY e.turn_id
        """, (native_id, turn))
        for (commands,) in books:
            if commands:
                tail = command_tail(tail, json.loads(commands))
    if outcome in ("failed", "crashed") or outcome == "interrupted" and error:
        return "last reply failed", last, tail
    for key, reason in (("checks", "last check failed twice"), ("commands", "command failed twice")):
        pair = tail.get(key, [])
        if len(pair) == 2 and pair[0] and pair[0] == pair[1]:
            return reason, last, tail
    return "", last, tail


def command_tail(previous_tail, commands):
    tails = {kind: list(previous_tail.get(kind, ())) for kind in ("commands", "checks")}
    for cmd in sorted(commands, key=lambda c: c.get("start") or 0):
        shell = cmd.get("shell")
        failed = cmd.get("state") == "error" or cmd.get("exit_code") not in (0, None)
        signature = None
        if failed and shell and "[redacted:" not in shell:
            signature = sha256(os.fsencode((cmd.get("cwd") or "") + "\0" + shell)).hexdigest()
        tails["commands"].append(signature)
        if cmd.get("check"):
            tails["checks"].append(signature)
    return {kind: tail[-2:] for kind, tail in tails.items()}


class Runs:
    """Watch the adapter's tool calls. Keep only source metadata after each reply."""

    def __init__(self, items):
        self.items = {}
        for item in items:
            self.items.setdefault(os.path.basename(item.program), []).append(item)
        self.pending = {}
        self.ended = {}
        self.tokens = {}
        self.private_calls = {}
        self.counts = Counter()
        self.offered = ()

    def tool(self, event):
        if not self.items:
            return False
        if event.state == "denied" or event.hook_blocked:
            # This is the denial diagnostic. No lookup produced it.
            self.private_calls.pop(event.id, None)
            self.pending.pop(event.id, None)
            prior = self.ended.pop(event.id, ())
            self.counts.subtract(row["name"] for row in prior)
            self.counts = +self.counts
            self.ended[event.id] = []
            self.tokens.pop(event.id, None)
            return bool(prior)
        if event.id in self.ended:
            return False
        if event.command:
            calls = shell_list(event.command, 0, 0)[1]
            rows = []
            for args in calls:
                candidates = self.items.get(os.path.basename(args[0]))
                if candidates and any(not isinstance(item, CodeMap) for item in candidates):
                    self.private_calls.setdefault(event.id, time.time())
                for name, query in source_queries(candidates, args, event.cwd):
                    self.private_calls.setdefault(event.id, time.time())
                    rows.append(dict(name=name, query=query, status="end unknown",
                                     observed_at=self.private_calls[event.id], lines=None, used_after=None))
            if rows:
                # A compound shell's output and status belong to the entire shell call.
                direct = single_invocation(event.command, calls)
                self.pending[event.id] = rows, direct
        if event.state == "running":
            return False
        if event.id not in self.pending:
            return False
        rows, direct = self.pending.pop(event.id)
        status = "failed" if event.state == "error" or event.exit_code not in (None, 0) else "ok"
        if direct:
            for row in rows:
                row["status"] = status
                if event.output or event.output_seen:
                    row["lines"] = len(event.output.splitlines())
                    if status == "ok" and not row["lines"]:
                        row["status"] = "empty"
                    row["used_after"] = False
            if event.output:
                self.tokens[event.id] = references(redact.terminal(event.output))
        else:
            for row in rows:
                row["shell_status"] = f"shell {status}, individual result unknown"
        self.ended[event.id] = rows
        self.counts.update(row["name"] for row in rows)
        return True

    def matched(self, tool_id):
        return tool_id in self.private_calls

    def answer(self, text):
        if self.tokens:
            named = references(text)
            for tool_id, tokens in self.tokens.items():
                for row in self.ended[tool_id]:
                    row["used_after"] = bool(named & tokens)

    def settle(self):
        for tool_id, (rows, _) in self.pending.items():
            self.ended[tool_id] = rows
            self.counts.update(row["name"] for row in rows)
        changed = bool(self.pending)
        self.pending.clear()
        return changed

    def sources(self, *, live=False):
        rows = [row for key in self.private_calls for row in
                (self.pending[key][0] if live and key in self.pending else self.ended.get(key, ()))]
        return [{**row, "offered": MAP_NAME in self.offered} if row["name"] == MAP_NAME else row for row in rows]

    def saved(self, offered=None, *, live=False):
        counts = self.counts.copy()
        if live:
            for rows, _ in self.pending.values():
                counts.update(row["name"] for row in rows)
        return {"offered": list(self.offered if offered is None else offered), "runs": dict(counts)}
