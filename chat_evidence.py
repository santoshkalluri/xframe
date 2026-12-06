"""What xframe observed during an ordinary reply."""

import asyncio
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from itertools import chain
import os
import re
import shlex
import time
import unicodedata
from pathlib import Path

import folder_snapshot as folders
import history
import redact
import reply_places

LOOK_SECONDS = .12
END_SECONDS = .285
HOME_NOTE = "Hidden files and folders at the top of your home folder are left out."
STALE_NOTE = "Stale means the command ended before the last change xframe saw."
_COMMAND_LIMIT = 4096

# Deliberately small: these are the commands that can establish a test run.
_CHECKS = {
    ("pytest",), ("python", "-m", "pytest"), ("python", "-m", "unittest"), ("unittest",),
    ("npm", "test"), ("yarn", "test"), ("pnpm", "test"), ("cargo", "test"), ("go", "test"),
    ("make", "test"), ("make", "check"), ("tox",), ("nox",), ("ctest",), ("mvn", "test"),
    ("gradle", "test"), ("jest",), ("vitest",), ("phpunit",), ("rspec",),
}
_ASSIGNMENT = re.compile(r"[A-Za-z_][A-Za-z_0-9]*=")
_TIMEOUT = re.compile(r"(?:\d+(?:\.\d*)?|\.\d+)[smhd]?")
_PYTHON = re.compile(r"python(?:\d+(?:\.\d+)?)?")
_SOURCE_EXTENSIONS = frozenset(".c .cc .cpp .h .hpp .cs .go .java .kt .rs .swift .m .mm .py .rb .php "
                               ".js .jsx .ts .tsx .sh .bash .zsh .lua .ex .exs .vue .svelte .css .html".split())
_RUNNER_MENTION = re.compile(r"\b(?:" + "|".join(
    sorted(r"\s+".join(check) for check in _CHECKS if check[0] != "python")) + r")\b", re.I)
_TEST_NAME = re.compile(r"(?:^|[^a-z0-9])(?:tests?|specs?|checks?)(?:$|[^a-z0-9])", re.I)
_SHELLS = {"bash", "sh"}
_SCRIPT_INTERPRETERS = _SHELLS | {"dash", "zsh", "node", "ruby", "perl", "php", "deno", "bun"}
_PACKAGE_MANAGERS = {"npm", "yarn", "pnpm"}
_REDIRECT = {"<", ">", ">>", "<>", "<&", ">&", "&>", "&>>", "<<<"}
_PIPE = {"|", "|&"}
_NO_COMMAND_AFTER = _PIPE | {"&", ")", "}", "||"}
_CONTINUATION = _PIPE | {"&&", "||"}
_CASE_SEPARATOR = {";;", ";&", ";;&"}
_SHELL_PART = re.compile(
    r"(?P<space>[ \t\r]+)|(?P<join>\\\n)|(?P<quoted>'[^']*'|\"(?:\\.|[^\"\\])*\"|`(?:\\.|[^`\\])*`|\\.)|"
    r"(?P<expansion>\$[({]|[<>]\(|\(\(|\[\[(?=\s|$))|(?P<close>\]\](?=\s|[;&|)]|$))|"
    r"(?P<op>&&|\|\||\|&|;;&|;;|;&|<<<|<<-?|>>|<>|[<>]&|&>>?|[\n;|&()<>])|"
    r"[^\s\\'\"`$#;|&(){}<>]+|.", re.S)

# Read only the owner's words. These are cues, with a small allowance for typing slips.
_LOOK = ("check", "review", "look at", "audit", "inspect", "verify", "what do you think", "is it ok",
         "is it okay", "don't change", "dont change", "do not change", "don't touch", "dont touch",
         "just look", "read only", "without changing", "no changes")
_CHANGE = ("fix", "change", "update", "implement", "add", "write", "remove", "delete", "refactor",
           "make it", "build", "create", "install", "commit")
_WORK = ("do it", "doit", "go ahead", "proceed", "continue", "start", "finish", "run", "test", "try",
         "work on", "supervise", "send", "push", "merge", "set up", "setup", "configure", "clean", "move",
         "rename", "replace", "apply", "improve", "speed up", "hunt", "get", "deploy", "launch", "restart",
         "enable", "disable", "save", "record", "report to", "tell it", "ask it", "stop", "turn off", "turn on",
         "kill", "close", "open it", "undo", "revert", "reset", "check out", "checkout", "check off", "check in",
         "mark", "tick", "complete it", "as complete", "sign off", "approve", "open a", "file a", "submit",
         "check the box", "check all boxes")
_CHECK_NOUN = {"the", "a", "this", "that", "each"}
_NEGATE = ("don't", "dont", "do not", "without", "no")
_COMMON_SHORT_WORDS = {"ads", "aid", "and", "fax", "fib", "fig", "fin", "fir", "fit", "fox", "mix", "odd", "six"}
_OWNER_WORD = re.compile(r"[a-z]+(?:'[a-z]+)?|[.!?,;:\n]")
_RELAY_MARK = re.compile(r"\[reply from\b", re.I)
_RELAY_HEADER = re.compile(r"\[Reply from [^\]\n]+:\][ \t]*(?:\r?\n|$)", re.I)
# Plain mode runs each reply in its own event loop. Its loop shutdown must not
# wait for a folder read that already exceeded the evidence deadline.
_LOOK_WORKERS = ThreadPoolExecutor(max_workers=4, thread_name_prefix="chat-evidence")


@dataclass
class Recorded:
    text: str


def _shell_tokens(text):
    """Keep quoted words intact and read shell separators without expanding anything."""
    word, expansion = [], []
    end = 0
    while end < len(text):
        part = _SHELL_PART.match(text, end)
        token, kind, end = part[0], part.lastgroup, part.end()
        if kind == "expansion" or expansion:
            if kind == "expansion" or token in ("(", "{"):
                if not expansion:
                    word.append("$")  # Opaque shell text, including inside assignments.
                expansion.extend({"((": [")", ")"], "[[": ["]]"]}.get(
                    token, [")" if token.endswith("(") else "}"]))
            elif token == expansion[-1]:
                expansion.pop()
            elif token == "#" and text[part.start() - 1] in " \t\r\n(;|&":
                end = text.find("\n", end)
                if end == -1:
                    break
            continue
        if kind == "join":
            continue
        if token == "#" and not word:
            end = text.find("\n", end)
            if end == -1:
                break
        elif kind in ("space", "op"):
            if word:
                yield "".join(word), False
                word.clear()
            if kind == "op":
                yield token, True
        else:
            word.append(token)
    if word:
        yield "".join(word), False


def _launch_words(raw):
    """Peel the recognized wrapper prefixes and keep the original quotes for shell -c."""
    try:
        words = shlex.split(" ".join(raw))
    except ValueError:
        return [], []
    index = 0
    while index < len(words):
        name = words[index].rsplit("/", 1)[-1]
        tail = words[index + 1:index + 3]
        arg = tail[0] if tail else ""
        if _ASSIGNMENT.match(raw[index]):
            index += 1
        elif name in ("env", "time", "nohup", "nice"):
            index += 1
            if name == "nice" and arg == "-n" and len(tail) == 2 and re.fullmatch(r"[+-]?\d+", tail[1]):
                index += 2
            elif arg == "--" or name == "time" and arg == "-p" or name == "nice" and re.fullmatch(
                    r"(?:--adjustment=[+-]?|-)[0-9]+", arg):
                index += 1
        elif (name in ("uv", "poetry") and arg == "run") or (name == "timeout" and _TIMEOUT.fullmatch(arg)):
            index += 2
        elif name == "frostkeep" and tail == ["run", "--"]:
            index += 3
        else:
            break
    return words[index:], raw[index:]


def _command_positions(text, exit_code):
    words, allowed = [], [True]
    branches, cases = [], []
    previous = None
    tokens = list(_shell_tokens(text.rstrip()))
    for index, (token, operator) in enumerate(chain(tokens, [("", True)])):
        if (not operator and token not in ("{", "}")) or token in _REDIRECT:
            if cases and cases[-1] == "header" and token == "in" and words != ["case"]:
                cases[-1] = "pattern"
                words.clear()
                continue
            if not words:
                if token == "case" and (not cases or cases[-1] == "body"):
                    cases.append("header")
                elif token == "esac" and cases and (cases[-1] == "body" or previous not in ("(", "|")):
                    cases.pop()
                elif not cases:
                    if token == "if":
                        branches.append(False)
                    elif token == "fi" and branches:
                        branches.pop()
                    elif token in ("then", "else", "elif") and branches:
                        branches[-1] = True
                        continue
                    elif token == "do":
                        continue
            words.append(token)
            continue
        if token == "\n" and previous in _CONTINUATION and not words:
            continue
        active = (allowed[-1] and not cases and not any(branches)
                  and previous not in _NO_COMMAND_AFTER and (previous != "&&" or exit_code == 0))
        if words:
            final = index == len(tokens) or token == "&" and index == len(tokens) - 1
            yield words, active, final
        if token in ("<<", "<<-"):
            return  # The following lines may be here-document data.
        if cases:
            # Pattern parentheses are part of the case syntax, not a command group.
            if token == ")" and cases[-1] == "pattern":
                cases[-1] = "body"
            elif token in _CASE_SEPARATOR:
                cases[-1] = "pattern"
        elif token in ("(", "{"):
            allowed.append(active and not _launch_words(words)[0])
        elif token in (")", "}") and len(allowed) > 1:
            allowed.pop()
        previous, words = token, []


def _read_checks(command, exit_code):
    """Read whether a runner was reached and whether it supplied the shell status."""
    uncertain = bool(_RUNNER_MENTION.search(command))
    seen, supplies_status = False, False
    scripts = [(command, True, len(command) < _COMMAND_LIMIT)]
    while scripts:
        text, allowed, can_supply_status = scripts.pop()
        for raw, active, final in _command_positions(text, exit_code):
            words, raw = _launch_words(raw)
            if not words:
                continue
            name = words[0].rsplit("/", 1)[-1]
            python = _PYTHON.fullmatch(name)
            prefix = ("python" if python else name, *words[1:3])
            if any(prefix[:size] in _CHECKS for size in (1, 2, 3)):
                if allowed and active:
                    seen = True
                    supplies_status |= final and can_supply_status
                uncertain = True
            if name in _SHELLS and words[1:2] in (["-c"], ["-lc"]) and len(words) > 2 and raw[2][0] in "'\"":
                scripts.append((words[2], allowed and active, final and can_supply_status))
            elif name == "make" or name in _PACKAGE_MANAGERS and words[1:2] == ["run"]:
                uncertain |= "verify" in words[1:] or any(_TEST_NAME.search(arg) for arg in words[1:])
            elif python or name in _SCRIPT_INTERPRETERS:
                uncertain |= any(_TEST_NAME.search(arg) for arg in words[1:] if not arg.startswith("-"))
            elif words[0] != "test":  # Plain shell `test` checks a condition.
                uncertain |= bool(_TEST_NAME.search(words[0]))
    return (True if seen else None if uncertain else False), supplies_status


def _check_reading(command, exit_code=None):
    """True for a runner, None for a possible test, False for neither."""
    return _read_checks(command, exit_code)[0]


def is_check(command, exit_code=None):
    return _check_reading(command, exit_code) is True


def _word_matches(word, expected, *, short_substitutions=True):
    if word == expected:
        return True
    if len(expected) <= 2 or (not word.isalpha() and "'" not in word):
        return False
    short, long = sorted((word, expected), key=len)
    if len(long) == len(short) + 1:
        # Leave ordinary plurals and past tense alone ("review the changes").
        return word not in (expected + "s", expected + "d") and any(
            short == long[:i] + long[i + 1:] for i in range(len(long)))
    if len(long) != len(short):
        return False
    mismatches = [i for i, (a, b) in enumerate(zip(word, expected)) if a != b]
    if len(mismatches) == 1:
        # Don't read ordinary words like "and", "dont" or "mode" as work cues.
        return (short_substitutions or len(expected) > 4) and word not in _COMMON_SHORT_WORDS
    if len(mismatches) == 2:
        first, second = mismatches
        return second == first + 1 and word[first] == expected[second] and word[second] == expected[first]
    return False


def look_only(message):
    message = str(message)
    if relay := _RELAY_MARK.search(message):
        start = relay.start()
        if not start or message[start - 1] != "\n" or not _RELAY_HEADER.match(message, start):
            return False
        message = message[:start]
    words = _OWNER_WORD.findall(message.lower().replace("’", "'"))

    def matches(start, phrase, *, short_substitutions=True):
        cue = phrase.split()
        return (0 <= start <= len(words) - len(cue)
                and all(_word_matches(words[start + offset], word, short_substitutions=short_substitutions)
                        for offset, word in enumerate(cue)))

    def negated(start):
        return any(matches(start - len(phrase.split()), phrase) for phrase in _NEGATE)

    look, negated_change = False, False
    for index, word in enumerate(words):
        if not word[0].isalpha() or word in ("and", "but", "then"):
            negated_change = False
            continue
        if word == "check" and index and words[index - 1] in _CHECK_NOUN:
            continue
        for phrase in _CHANGE + _WORK:
            if matches(index, phrase, short_substitutions=phrase not in _WORK):
                if phrase == "get" and words[index - 2:index] == ["when", "you"] and words[index + 1:index + 3] in (
                        ["a", "sec"], ["a", "second"], ["a", "minute"], ["a", "moment"]):
                    continue
                joined = negated_change and index > 0 and words[index - 1] == "or"
                if not joined and not negated(index):
                    return False
                negated_change = True
        if not look:
            look = any(matches(index, phrase) for phrase in _LOOK) and not negated(index)
    return look


def _look(folder, ignored, deadline):
    try:
        return folders.snapshot(folder, ignored, chat=True, walk_seconds=max(0, deadline - time.monotonic()))
    except (OSError, ValueError, RecursionError):
        return {"error": "xframe could not look at the folder"}


def _has_git(folder):
    return (any(os.getenv(key) for key in ("GIT_DIR", "GIT_COMMON_DIR", "GIT_WORK_TREE"))
            or any((path / ".git").exists() or (path / "HEAD").exists()
                   for path in (folder, *folder.parents)))


def _starting_look(folder, ignored, deadline):
    commit = None
    if _has_git(folder):
        try:
            head = folders.git_result(folder, "rev-parse", "--verify", "-q", "HEAD",
                                      deadline=deadline, read_only=True, snapshot_seconds=LOOK_SECONDS)
            if head.returncode == 0:
                commit = head.stdout.decode("ascii").strip()
        except folders.FolderLook:
            pass
    look = _look(folder, ignored, deadline)
    if commit:
        look["start_commit"] = commit
    return look


def _source(folder, look, deadline):
    def git(*args):
        return folders.git_result(folder, *args, deadline=deadline, read_only=True,
                                  snapshot_seconds=LOOK_SECONDS)

    # With no worktree or bare-repository marker, Git would only report no repository.
    if look.get("kind") == "walk" and not _has_git(folder):
        return {"snapshot": folders.fingerprint(look)}
    head = git("rev-parse", "--show-toplevel", "--verify", "-q", "HEAD")
    if head.returncode not in (0, 1):
        if b"not a git repository" in head.stderr and look.get("kind") == "walk":
            return {"snapshot": folders.fingerprint(look)}
        return {}
    commit = head.stdout.rstrip(b"\n").rsplit(b"\n", 1)[-1].decode("ascii") if head.returncode == 0 else None
    source = {"commit": commit, "dirty": None}
    try:
        status = git("status", "--porcelain=v1", "-z", "--untracked-files=normal")
        if status.returncode == 0:
            source["dirty"] = bool(status.stdout)
    except folders.FolderLook:
        pass
    return source


def _cutoff(look):
    if look and look.get("over"):
        return "size"
    if look and "in time" in look.get("error", ""):
        return "time"


def _finish(folder, ignored, before, tools, sent_at_ns, end, deadline, tool_limit):
    if reason := _cutoff(before):
        return reply_places.look(folder, ignored, tools, sent_at_ns, end, deadline, reason, tool_limit)
    deadline_exact = min(deadline, time.monotonic() + LOOK_SECONDS)
    after = _look(folder, ignored, deadline_exact)
    if reason := _cutoff(after):
        return reply_places.look(folder, ignored, tools, sent_at_ns, end, deadline, reason, tool_limit)
    book = {"method": "exact", "files": [], "notes": [], "source": {}}
    try:
        book["source"] = _source(folder, after, deadline_exact)
    except folders.FolderLook:
        pass
    if folder == Path.home().resolve():
        book["notes"].append(HOME_NOTE)
    looks = (before or {}, after)
    if error := next((look["error"] for look in looks if look.get("error")), None):
        book["files_note"] = "could not look at the folder"
        book["notes"].append(error + ". Changed files were not compared.")
    elif before is None:
        book["files_note"] = "first folder look was still running"
        book["notes"].append("The first folder look was still running when xframe saw a tool call or the reply end. "
                             "Changed files were not compared.")
    else:
        book["files"] = _files(folder, before, after, deadline_exact)
    pruned = sorted(set((before or {}).get("pruned", ())) | set(after.get("pruned", ())))
    if pruned:
        book["notes"].append("Git-ignored dependency folders left out: " + ", ".join(p + "/" for p in pruned) + ".")
    source = book["source"]
    if not source or "dirty" in source and source["dirty"] is None:
        book["notes"].append("xframe could not read the source version." if not source else
                             "xframe could not tell whether the git tree was dirty.")
    return book


def _files(folder, before, after, deadline):
    paths = folders.changes(before, after)
    pruned = set(before.get("pruned", ())) | set(after.get("pruned", ()))
    result = []
    for path in paths:
        if pruned and path.split("/", 1)[0] in pruned:
            continue
        info = after["files"].get(path)
        kind = "removed" if info is None else "changed" if path in before["files"] else "new"
        note, digest = "", None
        if info is not None:
            if time.monotonic() < deadline:
                note, digest = folders.describe(folder / path, expected=info, deadline=deadline)
            else:
                note = "xframe ran out of time to hash it"
        result.append({"path": path, "kind": kind, "hash": digest,
                       **folders.change_times(info),
                       **({"note": note} if note and digest is None else {})})
    return result


def _failed_book(reason="could not look at the folder"):
    return {"method": "exact", "files": [], "notes": [f"xframe {reason}. Changed files were not compared.",
                                    "xframe could not read the source version."],
            "source": {}, "files_note": reason}


def _finish_safely(*args):
    try:
        return _finish(*args)
    except (OSError, ValueError, RecursionError):
        return _failed_book()


class FolderObservation:
    """Start both looks off the event loop. Never await the first before sending."""

    def __init__(self, folder, ignored, owner_message="", *, reviewing=False):
        self.folder, self.ignored = folder, ignored
        self.loop = asyncio.get_running_loop()
        self.before = self.loop.run_in_executor(
            _LOOK_WORKERS, _starting_look, folder, ignored, time.monotonic() + LOOK_SECONDS)
        self.before_look = None
        self.started = False
        self.after = None
        self.sent_at_ns = None
        self.tools = {}
        self.tool_limit = False
        self.owner_message = owner_message
        self.reviewing = reviewing

    def saw_reply(self):
        if not self.started:
            self.started = True
            self.before_look = self.before.result() if self.before.done() else None

    def saw_tool(self, event):
        self.saw_reply()
        if event.id in self.tools or event.file_paths or event.cwd or event.command:
            if event.id not in self.tools and len(self.tools) >= reply_places.TOOL_LIMIT:
                self.tool_limit = True
                return
            paths, cwd, command, _ = self.tools.get(event.id, ((), None, None, "running"))
            if event.file_paths and event.file_paths != paths:
                prior = {path: "reported" if event.state == "ok" else kind for path, kind in paths}
                paths = tuple((prior | dict(event.file_paths)).items())
            self.tools[event.id] = (paths, event.cwd or cwd,
                                    event.command[:_COMMAND_LIMIT] if event.command else command, event.state)

    def end(self):
        if self.after is None:
            self.saw_reply()
            if self.before_look is None and self.before.done() and _cutoff(self.before.result()):
                self.before_look = self.before.result()
            self.deadline = self.loop.time() + END_SECONDS
            self.after = self.loop.run_in_executor(
                _LOOK_WORKERS, _finish_safely, self.folder, self.ignored, self.before_look, tuple(self.tools.values()),
                self.sent_at_ns, time.time_ns(), time.monotonic() + END_SECONDS - .015, self.tool_limit)

    async def save(self, log):
        self.end()
        await asyncio.wait({self.after}, timeout=max(0, self.deadline - self.loop.time()))
        if self.after.done():
            book = self.after.result()
        else:
            self.after.cancel()
            book = {"method": reply_places.METHOD, "files": [], "source": {}, "projects": [],
                    "cutoff": _cutoff(self.before_look) or "time",
                    "notes": ["xframe ran out of time to look in the named folders."]}
        book["commands"], last_check = commands(log.db, log.turn_id, self.tools)
        if start_commit := (self.before_look or {}).get("start_commit"):
            book["start_commit"] = start_commit
        book["look_only"] = self.reviewing or look_only(self.owner_message)
        if self.reviewing:
            book["reviewing"] = True
        if book["method"] == reply_places.METHOD:
            book["notes"].insert(0, scope_note(book["cutoff"], book["projects"],
                                               commands_only=not book["files"] and bool(book["commands"])))
        if history.overlapping_turn(log.db, log.turn_id, pending=history.TurnLog.active_turns(log.db)):
            book["notes"].append(history.OVERLAP_NOTE)
        changed = [row for row in book["files"] if row["kind"] != "reported"]
        newest = _mark_commands(book["commands"], changed)
        active = book["files"] or book["commands"] or any(paths for paths, *_ in self.tools.values())
        book["text"] = summary(book, changed, newest, last_check) if active else ""
        log.event("chat_evidence", **book)
        return book


def commands(db, turn_id, tools):
    by_id = {}
    for kind, stamp, data in history.command_events(db, turn_id):
        row = by_id.setdefault(data["id"], {"id": data["id"], "command": "", "start": None, "end": None,
                                            "exit_code": None, "state": "running"})
        if text := data.get("summary"):
            row["command"] = text
        if shell := data.get("shell"):
            row["shell"] = shell
        if data.get("cwd"):
            row["cwd"] = data["cwd"]
        if kind == "tool_start":
            if data.get("started") is not None:
                row["start"] = data["started"]
            elif row["start"] is None:
                row["start"] = stamp
        else:
            if data.get("started") is not None:
                row["start"] = data["started"]
            row.update(end=data.get("ended", stamp), exit_code=data.get("exit_code"),
                       state=data.get("state"), duration=data.get("duration"))
    rows, last_check = [], None
    for tool_id, row in by_id.items():
        if (not row["command"] and not row.get("shell")) or row["state"] == "denied" and row["exit_code"] is None:
            continue
        # Use the original command, before masking, to read what checks it ran.
        command = tools[tool_id][2] if tool_id in tools else None
        code = row["exit_code"]
        reading, supplies_status = _read_checks(command, code) if command else (None, False)
        row["check"] = reading is True
        if row["check"] and row["end"] is not None and (last_check is None or row["end"] >= last_check[0]["end"]):
            last_check = row, supplies_status and code not in (None, 0)
        rows.append(row)
    return rows, last_check


def _mark_commands(commands, changed):
    newest = max((max(row["mtime_ns"], row["ctime_ns"]) // 10**9
                  for row in changed if row["kind"] != "removed" and "ctime_ns" in row), default=None)
    for cmd in commands:
        cmd["stale"] = newest is not None and cmd["end"] is not None and int(cmd["end"]) < newest
    return newest


def _failed(cmd):
    return cmd["state"] == "error" or cmd["exit_code"] not in (0, None)


def _test_parts(last_check, changed, newest, scoped):
    if last_check is None or not any(Path(row["path"]).suffix.lower() in _SOURCE_EXTENSIONS for row in changed):
        return []
    last, failed = last_check
    parts = ["last test run failed"] if failed else []
    suffix = " xframe saw" if scoped else ""
    if last["stale"]:
        parts.append("tests last ran before the last change" + suffix)
    elif (newest is not None and last["start"] is not None and int(last["start"]) > newest
          and all(row["kind"] != "removed" and "ctime_ns" in row for row in changed)):
        parts.append("tests ran after the last change" + suffix)
    return parts


def _count(number, noun):
    return f"{number:,} {noun}{'' if number == 1 else 's'}"


def _project_names(book, rows):
    return dict.fromkeys([p["path"] for p in book.get("projects", ())]
                         + [row["project"] for row in rows if row.get("project") is not None])


def path_label(name):
    return "".join(ascii(char)[1:-1] if char == "\\" or unicodedata.category(char) in
                   ("Cc", "Cf", "Cs", "Zl", "Zp") else char for char in redact.text(name))


def scope_note(reason, projects, *, commands_only=False):
    cutoff = reply_places.cutoff_note(reason)
    named = list(dict.fromkeys(path_label(reply_places.label(p["path"])) for p in projects))
    if commands_only and not any(p != "top level" for p in named):
        cutoff = ("The folder was too large to see what the commands changed." if reason == "size"
                  else "The whole-folder look ran out of time before xframe saw what the commands changed.")
    scope = (" xframe looked only where this reply's tools and commands worked and at the chat folder's "
             "top level when time allowed (" + ", ".join(named) + ")." if named else "")
    return (cutoff + scope + " A change elsewhere, and most removed files, are not seen."
            " Files that Git ignores are listed only when a file tool named them.")


def command_label(command):
    # Old books saved a shortened, whitespace-folded summary with no exact shell text.
    text = redact.terminal(command.get("shell", "")).replace("\n", "↵").replace("\t", "⇥")
    if len(text) <= _COMMAND_LIMIT:
        return text
    omitted = len(text) - _COMMAND_LIMIT
    while True:
        mark = f"\ncut here: {omitted} more characters\n"
        kept = _COMMAND_LIMIT - len(mark)
        if omitted == len(text) - kept:
            break
        omitted = len(text) - kept
    head = kept // 2
    return text[:head] + mark + text[-(kept - head):]


def summary(book, changed, newest, last_check):
    parts = []
    if book.get("files_note"):
        parts.append(book["files_note"])
    elif book["files"]:
        if changed:
            text = _count(len(changed), "file") + " changed"
            if book.get("method") == reply_places.METHOD:
                places = {row["project"] for row in changed}
                text += " in " + ", ".join("here" if p == "." else path_label(reply_places.label(p))
                                           for p in _project_names(book, changed) if p in places)
            parts.append(text)
        else:
            parts.append(_count(len(book["files"]), "file tool path") + " reported")
    if book["commands"]:
        failed = sum(_failed(cmd) for cmd in book["commands"])
        parts.append(_count(len(book["commands"]), "command") + (f", {failed:,} failed" if failed else ""))
    if changed:
        parts.extend(_test_parts(last_check, changed, newest, book["method"] == reply_places.METHOD))
        if book["look_only"]:
            if not book.get("reviewing"):
                return " · ".join(["you asked for a check", *parts])
            return " · ".join([history.review_change_line(len(changed)), *parts[1:]])
    if not parts and book.get("method") != reply_places.METHOD and any(
            note.startswith("xframe could not") for note in book["notes"]):
        parts.append("see /evidence for what could not be read")
    return "xframe saw: " + " · ".join(parts) if parts else ""


def details(book):
    """Headings and rows shared by the transcript list and plain view."""
    sections = []
    def file_rows(files):
        rows = []
        for file in files:
            path = path_label(file["path"])
            note = f" · {file['note']}" if file.get("note") else ""
            rows.append((file["kind"], path + note))
        return rows

    scoped = book.get("method") == reply_places.METHOD
    if book.get("reviewing") and (changed := sum(row["kind"] != "reported" for row in book["files"])):
        sections.append((history.review_change_line(changed), []))
    if scoped:
        for project in _project_names(book, book["files"]):
            rows = file_rows(f for f in book["files"] if f["project"] == project)
            source = next((p["source"] for p in book["projects"] if p["path"] == project), {})
            rows.extend(("commit", commit) for commit in source.get("commits", ()))
            sections.append((f"{path_label(reply_places.label(project))} · Source version · {_version(source)}", rows))
        if rows := file_rows(f for f in book["files"] if f["project"] is None):
            sections.append(("Tool paths outside the chat folder", rows))
    elif book["files"]:
        sections.append(("Files changed during this reply", file_rows(book["files"])))
    if book["commands"]:
        rows = []
        for cmd in book["commands"]:
            code = "no exit code reported" if cmd["exit_code"] is None else f"exit {cmd['exit_code']}"
            seconds = cmd.get("duration")
            if seconds is None and cmd["start"] is not None and cmd["end"] is not None:
                seconds = cmd["end"] - cmd["start"]
            took = f"{seconds:.3f} s" if seconds is not None and seconds >= 0 else "time unknown"
            marks = [mark for mark in ("check", "stale") if cmd.get(mark)]
            label = command_label(cmd)
            rows.append((code, " · ".join([took, *marks, *([label] if label else [])])))
        sections.append(("Commands in this reply", rows))
        if any(cmd.get("stale") for cmd in book["commands"]):
            sections.append((STALE_NOTE, []))
    if not book["files"] and not book["commands"] and not book.get("files_note"):
        sections.append(("No file changes or commands observed.", []))
    if not scoped:
        sections.append((f"Source version · {_version(book['source'])}", []))
    return [(redact.terminal(title), [(label, redact.terminal(value)) for label, value in rows])
            for title, rows in sections + [(note, []) for note in book["notes"]]]


def _version(source):
    if "commit" in source:
        dirty = {True: "dirty", False: "clean", None: "dirty state unknown"}[source["dirty"]]
        commit = source["commit"] or "no commits yet"
        return f"git {commit} · {dirty}"
    elif "snapshot" in source:
        return f"folder snapshot {source['snapshot']}"
    return "unavailable"
