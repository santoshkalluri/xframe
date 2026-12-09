"""What xframe observed during an ordinary reply."""

import asyncio
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from hashlib import sha256
from itertools import chain
import json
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
import structure_symbols

LOOK_SECONDS = .12
END_SECONDS = .285
HOME_NOTE = "Hidden files and folders at the top of your home folder are left out."
RUNNER_MARK = "names a test runner"
ORDER_MARK = "ended before the last change xframe saw"
_COMMAND_LIMIT = 4096

# Deliberately small: these spellings name a known runner in a shell command.
_CHECKS = {
    ("pytest",), ("python", "-m", "pytest"), ("python", "-m", "unittest"), ("unittest",),
    ("npm", "test"), ("yarn", "test"), ("pnpm", "test"), ("cargo", "test"), ("go", "test"),
    ("make", "test"), ("make", "check"), ("tox",), ("nox",), ("ctest",), ("mvn", "test"),
    ("gradle", "test"), ("jest",), ("vitest",), ("phpunit",), ("rspec",),
}
# Structure also places linters, type checkers, and validation commands.
_STRUCTURE_CHECKS = {
    ("ruff", "check"), ("flake8",), ("mypy",), ("pyright",), ("tsc",), ("eslint",),
    ("cargo", "check"), ("cargo", "clippy"), ("go", "vet"),
    ("python", "-m", "flake8"), ("python", "-m", "mypy"),
}
_STRUCTURE_CHECK_OPTIONS = {
    ("git", "diff"): "--check",
    ("ruff", "format"): "--check",
}
_ASSIGNMENT = re.compile(r"[A-Za-z_][A-Za-z_0-9]*=")
_TIMEOUT = re.compile(r"(?:\d+(?:\.\d*)?|\.\d+)[smhd]?")
_PYTHON = re.compile(r"python(?:\d+(?:\.\d+)?)?")
_PYTHON_OPTION = re.compile(r"-[bBdEiIOPqRsSuvx]*(?:([mWX])(.*))?", re.S)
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

# A clause needs a known opening. Allow the typing slips in the existing look phrases.
_LOOK = ("check", "review", "look", "audit", "inspect", "verify")
_TELL = ("read", "see", "examine", "compare", "tell", "say", "report", "explain", "list",
         "show", "summarize", "describe", "let me know", "give me")
_POLITE = ("please", "can you", "could you", "just", "also", "kindly")
_NEGATE = ("don't", "dont", "do not", "never", "without")
_CHANGE = ("change", "edit", "modify", "touch", "fix", "write",
           "changing", "editing", "modifying", "touching", "fixing", "writing")
_NO_CHANGES = ("no edits", "no changes", "read only", "look only")
_EXPLICIT_LOOK = ("what do you think", "is it ok", "is it okay", "take a look", "would you look")
_OTHER_MEANINGS = ("check out", "check off", "check in", "report to", "tell it")
_COMMON_SHORT_WORDS = {"ads", "aid", "and", "fax", "fib", "fig", "fin", "fir", "fit", "fox", "mix", "odd", "six"}
# A period inside a path or before a dotfile is part of the filename.
_CLAUSES = re.compile(r"\b(?:and|then|but|also)\b|[,;!?\r\n]+|\.(?![\w/-])")
_OWNER_WORD = re.compile(r"[a-z]+(?:'[a-z]+)?|[^\s]", re.I)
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


def _command_positions(tokens, exit_code):
    words, allowed = [], [True]
    branches, cases = [], []
    previous = None
    for token, operator in chain(tokens, [("", True)]):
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
            yield words, active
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


def _python_module(args):
    """Read interpreter options up to the module, script, or inline program."""
    args = iter(args)
    for word in args:
        if word == "--check-hash-based-pycs":
            next(args, None)
            continue
        option = _PYTHON_OPTION.fullmatch(word)
        if option is None or word == "-":
            return None
        kind, value = option.groups()
        if kind is not None:
            argument = value or next(args, None)
            if kind == "m":
                return argument
    return None


def _read_checks(command, exit_code, *, matches=None):
    """Recognize runner spellings and shell background operators without running anything."""
    uncertain = bool(_RUNNER_MENTION.search(command))
    seen, background = False, False
    scripts = [(command, True)]
    while scripts:
        text, allowed = scripts.pop()
        tokens = list(_shell_tokens(text.rstrip()))
        background |= any(token == "&" and operator for token, operator in tokens)
        for raw, active in _command_positions(tokens, exit_code):
            words, raw = _launch_words(raw)
            if not words:
                continue
            name = words[0].rsplit("/", 1)[-1]
            python = _PYTHON.fullmatch(name)
            prefix = ("python", "-m", _python_module(words[1:])) if python else (name, *words[1:3])
            if (matches(prefix, words[1:]) if matches is not None
                    else any(prefix[:size] in _CHECKS for size in (1, 2, 3))):
                if allowed and active:
                    seen = True
                uncertain = True
            if name in _SHELLS and words[1:2] in (["-c"], ["-lc"]) and len(words) > 2 and raw[2][0] in "'\"":
                scripts.append((words[2], allowed and active))
            elif name == "make" or name in _PACKAGE_MANAGERS and words[1:2] == ["run"]:
                uncertain |= "verify" in words[1:] or any(_TEST_NAME.search(arg) for arg in words[1:])
            elif python or name in _SCRIPT_INTERPRETERS:
                uncertain |= any(_TEST_NAME.search(arg) for arg in words[1:] if not arg.startswith("-"))
            elif words[0] != "test":  # Plain shell `test` checks a condition.
                uncertain |= bool(_TEST_NAME.search(words[0]))
    return (True if seen else None if uncertain else False), background


def _check_reading(command, exit_code=None):
    """True for a runner, None for a possible test, False for neither."""
    return _read_checks(command, exit_code)[0]


def is_check(command, exit_code=None):
    return _check_reading(command, exit_code) is True


def _word_matches(word, expected, *, substitutions=True):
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
        return substitutions and word not in _COMMON_SHORT_WORDS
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
    def starts(words, phrase, *, typos=False, substitutions=True):
        cue = phrase.split()
        if typos:
            return len(words) >= len(cue) and all(
                _word_matches(word, expected, substitutions=substitutions) for word, expected in zip(words, cue))
        return words[:len(cue)] == cue

    saw_request = saw_no_changes = needs_no_changes = False
    for clause in _CLAUSES.split(message.lower().replace("’", "'")):
        words = _OWNER_WORD.findall(clause)
        while polite := next((phrase for phrase in _POLITE if starts(words, phrase, typos=True)), None):
            words = words[len(polite.split()):]
        if not words:
            continue
        if words[0] == "only" and len(words) > 1:
            words = words[1:]
        if any(starts(words, phrase) for phrase in _OTHER_MEANINGS) or (
                words[0] == "check" and any(word in ("box", "boxes", "checkbox", "checkboxes")
                                            for word in words[1:3])):
            return False
        if (saw_request and words == ["nothing", "else"]
                or saw_no_changes and words == ["even", "if", "a", "fix", "is", "obvious"]):
            continue
        saw_request = True
        cue = [word for word in words[:3] if word != "-"]
        if words == ["leave", "every", "file", "untouched"] or any(
                starts(cue, phrase, typos=True) for phrase in _NO_CHANGES) or any(
                starts(words, f"{negation} {verb}", typos=True) for negation in _NEGATE for verb in _CHANGE):
            saw_no_changes = True
        elif any(starts(words, phrase) for phrase in _TELL) or any(
                starts(words, phrase, typos=True, substitutions=False) for phrase in _LOOK):
            continue
        elif any(starts(words, phrase, typos=True) for phrase in _EXPLICIT_LOOK):
            needs_no_changes = True
        else:
            return False
    return saw_request and (saw_no_changes or not needs_no_changes)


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
    def head_at(path):
        try:
            head = folders.git_result(path, "rev-parse", "--verify", "-q", "HEAD",
                                      deadline=deadline, snapshot_seconds=LOOK_SECONDS)
            if head.returncode == 0:
                return head.stdout.decode("ascii").strip()
        except folders.FolderLook:
            pass

    commit = head_at(folder) if _has_git(folder) else None
    look = _look(folder, ignored, deadline)
    if commit:
        look["start_commit"] = commit
    nested = []
    for path in sorted(look.pop("repositories", ())):
        if time.monotonic() >= deadline:
            break
        if commit := head_at(path):
            nested.append({"path": path.relative_to(folder).as_posix(), "commit": commit})
    if nested:
        look["start_commits"] = nested
    if look.get("kind") == "walk":
        # Keep the extra read small and tied to the first look's metadata.
        budget = structure_symbols.TOTAL_BYTES
        hash_deadline = min(deadline, time.monotonic() + structure_symbols.READ_SECONDS)
        hashes = look["hashes"] = {}
        for name, info in look["files"].items():
            if time.monotonic() >= hash_deadline or budget <= 0:
                break
            if info[0] <= min(structure_symbols.FILE_BYTES, budget):
                _, digest = folders.describe(folder / name, expected=info, deadline=hash_deadline)
                if digest:
                    hashes[name] = digest
                    budget -= info[0]
    return look


def _source(folder, look, deadline, notes):
    def git(*args):
        return folders.git_result(folder, *args, deadline=deadline,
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
        source["dirty"] = folders.git_dirty(git, commit)
    except folders.FolderLook as exc:
        if "split Git index" in str(exc):
            notes.append(str(exc) + ".")
    return source


def _cutoff(look):
    if look and look.get("over"):
        return "size"
    if look and "in time" in look.get("error", ""):
        return "time"


def _finish(folder, ignored, before, tools, sent_at_ns, end, deadline, tool_limit, before_sources):
    if reason := _cutoff(before):
        return reply_places.look(folder, ignored, tools, sent_at_ns, end, deadline, reason, tool_limit)
    deadline_exact = min(deadline, time.monotonic() + LOOK_SECONDS)
    after = _look(folder, ignored, deadline_exact)
    if reason := _cutoff(after):
        return reply_places.look(folder, ignored, tools, sent_at_ns, end, deadline, reason, tool_limit)
    book = {"method": "exact", "files": [], "notes": [], "source": {}}
    try:
        book["source"] = _source(folder, after, deadline_exact, book["notes"])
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
        book["files"] = _files(folder, before, after, deadline_exact, before_sources)
    pruned = sorted(set((before or {}).get("pruned", ())) | set(after.get("pruned", ())))
    if pruned:
        book["notes"].append("Git-ignored dependency folders left out: " + ", ".join(p + "/" for p in pruned) + ".")
    source = book["source"]
    if not source or "dirty" in source and source["dirty"] is None:
        book["notes"].append("xframe could not read the source version." if not source else
                             "xframe did not check unstaged tracked content for Git dirtiness.")
    return book


def _files(folder, before, after, deadline, before_sources):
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
        if kind == "changed" and digest and info[4] == before["files"][path][4]:
            prior = before.get("hashes", {}).get(path)
            if prior is None and path in before_sources:
                prior = sha256(before_sources[path]).hexdigest()
            if prior == digest:
                continue
        result.append({"path": path, "kind": kind, "hash": digest,
                       **folders.change_metadata(info),
                       **({"note": note} if note and digest is None else {})})
    # First keep the same file observations. Use any remaining time to compare source lines.
    for row in result:
        if time.monotonic() >= deadline:
            break
        path, kind = row["path"], row["kind"]
        old = b"" if kind == "new" else before_sources.get(path)
        if old is not None:
            new = b"" if kind == "removed" else structure_symbols.read_source(folder / path, after["files"][path])
            if new is not None:
                row.update(structure_symbols.changed_parts(old, new))
    return _renamed_files(folder, before, result, deadline)


def _renamed_files(folder, before, rows, deadline):
    removed = {row["path"] for row in rows if row["kind"] == "removed"}
    added = {row["path"]: row for row in rows if row["kind"] == "new"}
    if not removed or not added:
        return rows
    commits = ([{"path": ".", "commit": before["start_commit"]}] if before.get("start_commit") else [])
    commits.extend(before.get("start_commits", ()))
    renamed = set()
    for saved in commits:
        if time.monotonic() >= deadline:
            break
        project = folder / saved["path"]
        commit = saved["commit"]
        changes = ("--name-status", "-z", "--relative", "--no-ext-diff", "--no-textconv",
                   "--ignore-submodules=all", "--diff-filter=R", "--find-renames", "--")
        for endpoint in ("HEAD", "--cached"):
            revision = (commit, endpoint) if endpoint == "HEAD" else (endpoint, commit)
            try:
                diff = folders.git_result(project, "diff", *revision, *changes, deadline=deadline)
            except folders.FolderLook:
                break
            if diff.returncode:
                continue
            fields = diff.stdout.removesuffix(b"\0").split(b"\0")
            for status, old, new in zip(fields[::3], fields[1::3], fields[2::3]):
                old, new = (str(Path(saved["path"]) / os.fsdecode(name)) for name in (old, new))
                if status.startswith(b"R") and old in removed and old not in renamed and new in added:
                    added.pop(new).update(kind="renamed", renamed_from=old)
                    renamed.add(old)
    return [row for row in rows if row["path"] not in renamed]


def _failed_book(reason="could not look at the folder"):
    return {"method": "exact", "files": [], "notes": [f"xframe {reason}. Changed files were not compared.",
                                    "xframe could not read the source version."],
            "source": {}, "files_note": reason}


def _finish_safely(folder, ignored, before, tools, sent_at_ns, end, deadline, tool_limit, before_sources):
    try:
        linked_output = reply_places.outside_link_output(folder, tools, min(deadline, time.monotonic() + .02))
        book = _finish(folder, ignored, before, tools, sent_at_ns, end, deadline, tool_limit, before_sources)
        for path in linked_output:
            book["notes"].append("A command named an output redirect through a directory link outside the chat folder "
                                 f"({path_label(path)}). Changes there were not checked.")
        return book
    except (OSError, ValueError, RecursionError):
        return _failed_book()


def merge_call(calls, event, now):
    call = calls.setdefault(event.id, {"id": event.id, "start": None, "seconds": None})
    # Some terminal events omit the arguments already reported on the start.
    for key, value in event.mcp.items():
        if value or key not in call:
            call[key] = value
    if event.started is not None:
        call["reported_start"] = event.started
    if event.state == "running":
        if call["start"] is None:
            call["start"] = now
        call.setdefault("status", "unfinished")
    else:
        call.setdefault("end", now)
        call["status"] = ("blocked" if event.hook_blocked else
                          {"ok": "ok", "error": "failed", "denied": "denied", "unknown": "result without a start"}[event.state])
        if event.duration is not None:
            call["seconds"] = event.duration
        elif (reported := call.get("reported_start")) is not None and event.ended is not None:
            if event.ended >= reported:
                call["seconds"] = event.ended - reported
        elif call["start"] is not None:
            call["seconds"] = max(0, call["end"] - call["start"])


class FolderObservation:
    """Start both looks off the event loop. Never await the first before sending."""

    def __init__(self, folder, ignored, owner_message="", *, reviewing=False):
        self.folder, self.ignored = folder, ignored
        self.loop = asyncio.get_running_loop()
        self.before = self.loop.run_in_executor(
            _LOOK_WORKERS, _starting_look, folder, ignored, time.monotonic() + LOOK_SECONDS)
        self.source_read = self.loop.create_task(self._read_sources())
        self.before_sources = {}
        self.before_look = None
        self.started = False
        self.after = None
        self.sent_at_ns = None
        self.tools = {}
        self.tool_limit = False
        self.mcp_calls = {}
        self.hooks = {}
        self.owner_message = owner_message
        self.reviewing = reviewing

    async def _read_sources(self):
        look = await asyncio.shield(self.before)
        return await self.loop.run_in_executor(_LOOK_WORKERS, structure_symbols.before_sources, self.folder, look)

    def saw_reply(self):
        if not self.started:
            self.started = True
            self.before_look = self.before.result() if self.before.done() else None
            if self.source_read.done():
                self.before_sources = self.source_read.result()
            else:
                self.source_read.cancel()

    def saw_tool(self, event):
        self.saw_reply()
        if event.mcp:
            merge_call(self.mcp_calls, event, time.time())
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

    def saw_hook(self, event):
        history.merge_hook(self.hooks, {"event": event.event, "tool": event.tool, "id": event.id,
                                        "tool_id": event.tool_id, "blocked": event.blocked,
                                        "message": event.message, "stamp": time.time()})

    def end(self):
        if self.after is None:
            self.saw_reply()
            if self.before_look is None and self.before.done() and _cutoff(self.before.result()):
                self.before_look = self.before.result()
            self.deadline = self.loop.time() + END_SECONDS
            observed_end_ns = time.time_ns()
            self.observed_end = observed_end_ns / 1_000_000_000
            self.after = self.loop.run_in_executor(
                _LOOK_WORKERS, _finish_safely, self.folder, self.ignored, self.before_look, tuple(self.tools.values()),
                self.sent_at_ns, observed_end_ns, time.monotonic() + END_SECONDS - .015, self.tool_limit,
                self.before_sources)

    async def save(self, log, *, hook_stream=True, retrieval=None):
        self.end()
        await asyncio.wait({self.after}, timeout=max(0, self.deadline - self.loop.time()))
        if self.after.done():
            book = self.after.result()
        else:
            self.after.cancel()
            book = {"method": reply_places.METHOD, "files": [], "files_checked": False, "source": {}, "projects": [],
                    "cutoff": _cutoff(self.before_look) or "time",
                    "notes": ["xframe ran out of time to look in the named folders."]}
        book["commands"] = commands(log.db, log.turn_id, self.tools)
        book["mcp_calls"] = list(self.mcp_calls.values())
        book["hooks"] = list(self.hooks.values()) if hook_stream or self.hooks else None
        if retrieval is not None and (sources := retrieval.sources()):
            book["knowledge_sources"] = sources
        book["folder"] = str(self.folder)
        if start_commit := (self.before_look or {}).get("start_commit"):
            book["start_commit"] = start_commit
        if start_commits := (self.before_look or {}).get("start_commits"):
            book["start_commits"] = start_commits
        book["look_only"] = self.reviewing or look_only(self.owner_message)
        if self.reviewing:
            book["reviewing"] = True
        if book["method"] == reply_places.METHOD:
            book["notes"].insert(0, scope_note(book["cutoff"], book["projects"],
                                               commands_only=not book["files"] and bool(book["commands"])))
        if history.overlapping_turn(log.db, log.turn_id, pending=history.TurnLog.active_turns(log.db),
                                    observed_end=self.observed_end):
            book["notes"].append(history.OVERLAP_NOTE)
        changed = [row for row in book["files"] if row["kind"] != "reported"]
        _mark_commands(book["commands"], changed)
        active = book["files"] or book["commands"] or any(paths for paths, *_ in self.tools.values())
        book["text"] = summary(book, changed) if active or book["mcp_calls"] or book["hooks"] else ""
        log.event("chat_evidence", **book)
        return book


def commands(db, turn_id, tools):
    return commands_from_events(history.command_events(db, turn_id), tools)


def commands_from_events(events, tools):
    by_id = {}
    for kind, stamp, data in events:
        row = by_id.setdefault(data["id"], {"id": data["id"], "command": "", "start": None, "end": None,
                                            "exit_code": None, "state": "running"})
        if text := data.get("summary"):
            row["command"] = text
        if shell := data.get("shell"):
            row["shell"] = shell
        if data.get("cwd"):
            row["cwd"] = data["cwd"]
        if data.get("started") is not None:
            row["start"] = data["started"]
            row["started_reported"] = True
        if kind == "tool_start":
            if row["start"] is None:
                row["start"] = stamp
        else:
            row.update(end=data.get("ended", stamp), exit_code=data.get("exit_code"),
                       state="denied" if data.get("hook_blocked") else data.get("state"), duration=data.get("duration"))
            if data.get("ended") is not None:
                row["ended_reported"] = True
                # An agent can finish before xframe saves the start of a fast tool.
                # Keep its finish time for ordering and use receipt times for duration.
                start = row["start"]
                if (row["duration"] is None and not row.get("started_reported")
                        and start is not None and row["end"] <= start):
                    row["duration"] = stamp - start
    rows = []
    for tool_id, row in by_id.items():
        if (not row["command"] and not row.get("shell")) or row["state"] == "denied" and row["exit_code"] is None:
            continue
        # Use the original command, before masking or shortening the displayed label.
        command = tools[tool_id][2] if tool_id in tools else None
        reading, background = _read_checks(command, row["exit_code"]) if command else (None, False)
        row["check"] = reading is True
        row["foreground"] = bool(command) and len(command) < _COMMAND_LIMIT and not background
        rows.append(row)
    return rows


def _mark_commands(commands, changed):
    newest = max((row["ctime_ns"] // 10**9
                  for row in changed if row["kind"] != "removed" and "ctime_ns" in row), default=None)
    for cmd in commands:
        foreground = cmd["foreground"]
        cmd["ended_before_change"] = (cmd["check"] and foreground and newest is not None
                                      and cmd["end"] is not None and int(cmd["end"]) < newest)


def command_marks(command):
    # Older books used mtime and recorded order even for non-runners and background shells.
    if command.get("check"):
        return [RUNNER_MARK, ORDER_MARK] if command.get("ended_before_change") else [RUNNER_MARK]
    return []


def _failed(cmd):
    return cmd.get("state") == "error" or cmd.get("exit_code") not in (0, None)


def command_status(cmd):
    if (code := cmd.get("exit_code")) is not None:
        return f"exit {code}"
    if _failed(cmd):
        return "failed (no exit code reported)"
    if cmd.get("state") == "ok":
        return "ok (no exit code reported)"
    return "no exit code reported"


def _count(number, noun):
    return f"{number:,} {noun}{'' if number == 1 else 's'}"


def _project_names(book, rows):
    return dict.fromkeys([p["path"] for p in book.get("projects", ())]
                         + [row["project"] for row in rows if row.get("project") is not None])


def path_label(name):
    return "".join(ascii(char)[1:-1] if char == "\\" or unicodedata.category(char) in
                   ("Cc", "Cf", "Cs", "Zl", "Zp") else char for char in redact.path(name))


def file_label(row, path=None):
    label = path_label(row["path"] if path is None else path)
    if old := row.get("renamed_from"):
        return f"{path_label(old)} -> {label}"
    return label


def scope_note(reason, projects, *, commands_only=False):
    cutoff = reply_places.cutoff_note(reason)
    named = list(dict.fromkeys(path_label(reply_places.label(p["path"])) for p in projects))
    if commands_only and not any(p != "top level" for p in named):
        cutoff = ("The folder was too large to see what the commands changed." if reason == "size"
                  else "The whole-folder look ran out of time before xframe saw what the commands changed.")
    scope = (" xframe looked only where this reply's tools and commands worked and at the chat folder's "
             "top level when time allowed (" + ", ".join(named) + ")." if named else "")
    return (cutoff + scope + " A change elsewhere, and most removed files, are not seen."
            " Files that Git ignores can appear when a file tool names them or when xframe checks a folder"
            " without using Git's ignore rules.")


def command_label(command, *, on_cut=None):
    # Old books saved a shortened, whitespace-folded summary with no exact shell text.
    text = redact.command(command.get("shell", "")).replace("\n", "↵").replace("\t", "⇥")
    if len(text) <= _COMMAND_LIMIT:
        return text
    if on_cut:
        on_cut()
    omitted = len(text) - _COMMAND_LIMIT
    while True:
        mark = f"\ncut here: {omitted} more characters\n"
        kept = _COMMAND_LIMIT - len(mark)
        if omitted == len(text) - kept:
            break
        omitted = len(text) - kept
    head = kept // 2
    return text[:head] + mark + text[-(kept - head):]


def summary(book, changed):
    parts = []
    unchecked = not book["files"] and (book.get("files_note") or book.get("files_checked") is False)
    if book.get("files_note"):
        if not book["commands"]:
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
        if unchecked:
            parts.append("files not checked")
    for key, noun in (("mcp_calls", "MCP call"), ("hooks", "hook")):
        if book.get(key):
            parts.append(_count(len(book[key]), noun))
    if changed:
        if book.get("look_only"):
            if not book.get("reviewing"):
                return " · ".join(["you asked for a check", *parts])
            return " · ".join([history.review_change_line(len(changed)), *parts[1:]])
    if not parts and book.get("method") != reply_places.METHOD and any(
            note.startswith("xframe could not") for note in book.get("notes", ())):
        parts.append("see /evidence for what could not be read")
    return "xframe saw: " + " · ".join(parts) if parts else ""


def event_sections(book, *, group=None, expand=False):
    sections = []
    for name, key in (("MCP", "mcp_calls"), ("hooks", "hooks")):
        if group and name.lower() != group:
            continue
        records = book.get(key)
        if records is None:
            heading = ("Codex ran in its fallback mode: hooks not reported"
                       if key == "hooks" and book.get("codex_fallback") else f"{name}: not recorded")
            sections.append((heading, []))
            continue
        if key == "mcp_calls":
            failed = sum(call["status"] == "failed" for call in records)
            title = f"MCP: {_count(len(records), 'call')} · {failed} failed"
            if missing := sum(call["status"] == "result without a start" for call in records):
                title += f" · {_count(missing, 'result')} without a start"
        else:
            title = f"hooks: {len(records)} ran · {sum(h['blocked'] is True for h in records)} blocked"
            if pending := sum(h["blocked"] is None for h in records):
                title += f" · {_count(pending, 'outcome')} not recorded"
        rows = []
        if records and (expand or group):
            if key == "mcp_calls":
                for call in records:
                    if call["status"] == "result without a start":
                        rows.append(("unknown", "result without a start"))
                        continue
                    seconds = call["seconds"]
                    timing = "time not recorded" if seconds is None else f"{seconds:.3f} s"
                    name = ".".join(filter(None, (call.get("server"), call.get("tool")))) or "tool not recorded"
                    arguments = call.get("arguments") or "arguments not recorded"
                    rows.append((call["status"], redact.terminal(f"{name} · {timing} · {arguments}")))
            else:
                for hook in records:
                    tool = hook["tool"]
                    if not tool and hook["event"] in ("PreToolUse", "PostToolUse", "PostToolUseFailure"):
                        tool = "tool not reported"
                    detail = " · ".join(filter(None, (hook["event"], tool, hook["message"])))
                    state = {True: "blocked", False: "allowed", None: "outcome not recorded"}[hook["blocked"]]
                    rows.append((state, redact.terminal(detail)))
        elif records:
            title += f"   /evidence {name.lower()}"
        sections.append((title, rows))
    return sections


def outcome_label(outcome):
    return {"interrupted": "stopped", "crashed": "failed", "failed": "failed"}.get(outcome, "")


def saved_details(db, turn_id, *, group=None, expand=False, row_limit=None):
    from agents.base import Tool

    row = db.execute("SELECT outcome FROM turns WHERE id=?", (turn_id,)).fetchone()
    label = outcome_label(row[0]) if row else ""
    headings = [(f"Reply {label}", [])] if label else []
    book = history.reply_evidence(db, turn_id)
    fallback = False
    if book is None or book.get("hooks") is None:
        # The transport notice is saved before the first fallback tool event.
        fallback = bool(db.execute(
            "SELECT 1 FROM turn_events WHERE turn_id=? AND kind='notice' AND json_extract(payload,'$.text')=?",
            (turn_id, "Codex is using its fallback mode for this try.")).fetchone())
    if book is None and label:
        # A hard close can leave individual receipts without the final book.
        calls, hooks = {}, {}
        for kind, stamp, raw in db.execute("""
                SELECT kind,stamp,payload FROM turn_events WHERE turn_id=? AND
                (kind='hook' OR (kind IN ('tool_start','tool_end') AND json_type(payload,'$.mcp')='object'))
                ORDER BY seq""", (turn_id,)):
            row = json.loads(raw)
            if kind == "hook":
                history.merge_hook(hooks, row)
            else:
                tool = Tool(row["id"], state=row.get("state", "running"), mcp=row["mcp"],
                            started=row.get("started"), ended=row.get("ended"), duration=row.get("duration"),
                            hook_blocked=row.get("hook_blocked", False))
                merge_call(calls, tool, stamp)
        if calls or hooks or fallback:
            book = {"mcp_calls": list(calls.values()) or None, "hooks": list(hooks.values()) or None,
                    "codex_fallback": fallback}
            return headings + event_sections(book, group=group, expand=expand)
    if book is None:
        return headings + [("xframe has no saved evidence for this reply. MCP and hooks: not recorded.", [])]
    book["codex_fallback"] = fallback
    return headings + details(book, group=group, expand=expand, row_limit=row_limit)


def details(book, *, row_limit=None, group=None, expand=False):
    """Headings and rows shared by the transcript list and plain view."""
    if group:
        return event_sections(book, group=group)
    sections = []
    omitted = 0

    def take(rows):
        nonlocal row_limit, omitted
        if row_limit is None:
            return rows
        kept = rows[:row_limit]
        row_limit -= len(kept)
        omitted += len(rows) - len(kept)
        return kept

    def file_rows(files):
        rows = []
        for file in take(files):
            path = file_label(file)
            note = f" · {file['note']}" if file.get("note") else ""
            rows.append((file["kind"], path + note))
        return rows

    if sources := book.get("knowledge_sources"):
        from knowledge import source_line
        sections.append(("Knowledge sources", [("source", row["name"] + " · " + source_line(row, with_time=True))
                                               for row in take(sources)]))
    scoped = book.get("method") == reply_places.METHOD
    if book.get("reviewing") and (changed := sum(row["kind"] != "reported" for row in book["files"])):
        sections.append((history.review_change_line(changed), []))
    if scoped:
        for project in _project_names(book, book["files"]):
            rows = file_rows([f for f in book["files"] if f["project"] == project])
            source = next((p["source"] for p in book["projects"] if p["path"] == project), {})
            rows.extend(("commit", commit) for commit in take(source.get("commits", ())))
            sections.append((f"{path_label(reply_places.label(project))} · Source version · {_version(source)}", rows))
        if rows := file_rows([f for f in book["files"] if f["project"] is None]):
            sections.append(("Tool paths outside the chat folder", rows))
    elif book["files"]:
        if rows := file_rows(book["files"]):
            sections.append(("Files changed during this reply", rows))
    if book["commands"]:
        rows = []
        for cmd in take(book["commands"]):
            seconds = cmd.get("duration")
            if seconds is None and cmd.get("start") is not None and cmd.get("end") is not None:
                seconds = cmd["end"] - cmd["start"]
            took = [f"{seconds:.3f} s"] if seconds is not None and seconds > 0 else []
            marks = command_marks(cmd)
            label = command_label(cmd)
            rows.append((command_status(cmd), " · ".join([*took, *marks, *([label] if label else [])])))
        if rows:
            sections.append(("Commands in this reply", rows))
    if not book["files"] and not book["commands"] and not book.get("files_note"):
        sections.append(("No file changes or commands observed.", []))
    if not scoped:
        sections.append((f"Source version · {_version(book['source'])}", []))
    sections.extend(event_sections(book, expand=expand))
    sections.extend((note, []) for note in book["notes"])
    if omitted:
        sections.append((f"{omitted:,} more rows: /evidence all", []))
    return [(redact.terminal(title), [(label, redact.terminal(value)) for label, value in rows])
            for title, rows in sections]


def _version(source):
    if "commit" in source:
        dirty = {True: "dirty", False: "clean", None: "dirty state unknown"}[source["dirty"]]
        commit = source["commit"] or "no commits yet"
        return f"git {commit} · {dirty}"
    elif "snapshot" in source:
        return f"folder snapshot {source['snapshot']}"
    return "unavailable"
