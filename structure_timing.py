"""Place saved checks against a file change using the available clocks and tool events."""
from dataclasses import dataclass
import json
import os
from pathlib import Path
import shlex

import chat_evidence
import redact
import reply_places

# One full second gives more room than millisecond rounding, coarse filesystem
# timestamps, and short stream delays. The start receipt is still an estimate.
CLOCK_MARGIN_NS = 10**9
_NS = 10**9

_PRINT_OPTIONS = {"-h", "-V", "--help", "--version", "--showConfig", "--print-config",
                  "--show-settings", "--show-files", "--listFilesOnly", "--explainFiles", "--inspect-config",
                  "--list-tests", "--listTests", "--collect-only", "--co"}


def _matches(prefix, args):
    if prefix[0] == "npx":
        if args[:1] == ["--no-install"]:
            args = args[1:]
        if not args:
            return False
        prefix = (os.path.basename(args[0]), *args[1:3])
        args = args[1:]
    options = args[:args.index("--")] if "--" in args else args
    if _PRINT_OPTIONS.intersection(word.split("=", 1)[0] for word in options):
        return False
    # git diff --check is normally quiet. --name-only and --name-status take
    # precedence over --check in Git's output mode.
    if prefix[:2] == ("git", "diff") and {"--name-only", "--name-status"}.intersection(options):
        return False
    if prefix[:2] == ("go", "test") and any(word.split("=", 1)[0] in ("-list", "--list") for word in options):
        return False
    required = chat_evidence._STRUCTURE_CHECK_OPTIONS.get(prefix[:2])
    if required is not None:
        return required in options
    return any(prefix[:size] in chat_evidence._CHECKS or prefix[:size] in chat_evidence._STRUCTURE_CHECKS
               for size in (1, 2, 3))


@dataclass
class Step:
    start: tuple | None = None
    end: tuple | None = None
    summary: str = ""
    shell: str = ""
    paths: tuple = ()
    cwd: str | None = None
    exit_code: int | None = None
    state: str = ""


def observed_steps(db, turn_id):
    steps = {}
    for kind, seq, stamp, payload in db.execute(
            """SELECT kind, seq, stamp, json_remove(payload, '$.output') FROM turn_events
               WHERE turn_id=? AND kind IN ('tool_start', 'tool_end') ORDER BY seq""", (turn_id,)):
        data = json.loads(payload)
        if not (key := data.get("id")):
            continue
        step = steps.setdefault(key, Step())
        step.summary = data.get("summary") or step.summary
        step.shell = data.get("shell") or step.shell
        step.paths = tuple((entry["path"], entry.get("kind")) for entry in data.get("paths", ())
                           if entry.get("path")) or step.paths
        step.cwd = data.get("cwd") or step.cwd
        moment = (seq, round(stamp * _NS))
        if kind == "tool_start":
            step.start = step.start or moment
        else:
            step.end = moment
            step.exit_code = data.get("exit_code")
            step.state = data.get("state", "")
    return steps


def write_steps(steps):
    for key, step in steps.items():
        if step.state not in ("ok", "error") or not step.end:
            continue
        if step.state == "ok" and step.paths:
            yield key, step, False
        elif step.shell and step.start:
            reading, background = chat_evidence._read_checks(step.shell, step.exit_code, matches=_matches)
            if not background and reading is not True:
                yield key, step, True


def _writers(path, changed, write_steps, check_id):
    for key, step, shell in write_steps:
        if key != check_id and changed <= step.end[1] and (not step.start or step.start[1] <= changed):
            if shell or any(name == str(path) and kind not in ("reported", "removed") for name, kind in step.paths):
                yield step


def _order(command, path, changed, steps, write_steps):
    if changed is None:
        return "Timing could not be placed", "file change time unavailable"
    step = steps.get(command.get("id"))
    start, end = command.get("start"), command.get("end")
    reported_start = round(start * 1000) * 10**6 if start is not None and command.get("started_reported") else None
    reported_end = round(end * 1000) * 10**6 if end is not None and command.get("ended_reported") else None
    observed_end = step.end[1] if step and step.end else round(end * _NS) if end is not None else None
    if observed_end is None:
        return "Timing could not be placed", "check end unavailable"

    before = "Before the file's last change"
    after = "After the file's last change"
    by_agent = "by times reported by the agent"
    by_order = "by the order of the agent's steps"
    by_clock = "by xframe's clock"
    if reported_end is not None and reported_end + 10**6 <= changed:
        return before, by_agent
    later = changed > observed_end
    if not later and reported_start is not None and changed < reported_start <= observed_end:
        if reported_end is None or reported_start <= reported_end:
            return after, by_agent

    writers = list(_writers(path, changed, write_steps, command.get("id")))
    overlap = len(writers) > 1
    if step and step.start and step.end and len(writers) == 1:
        writer = writers[0]
        if later and writer.start and step.end[0] < writer.start[0]:
            return before, by_order
        if not later and writer.end[0] < step.start[0]:
            return after, by_order
        overlap = True
    if later:
        return before, by_clock
    observed_start = step.start[1] if step and step.start else (
        round(start * _NS) if start is not None and not command.get("started_reported") else None)
    if observed_start is not None and observed_end >= observed_start >= changed + CLOCK_MARGIN_NS:
        return after, by_clock
    if overlap:
        return "Timing could not be placed", "steps overlapped"
    if observed_start is None:
        return "Timing could not be placed", "check start unavailable"
    if observed_start < changed:
        return "Timing could not be placed", "change fell within check window"
    return "Timing could not be placed", "check start too close to change"


def checks(commands):
    for number, command in enumerate(commands, 1):
        shell = command.get("shell", "")
        exit_code = command.get("exit_code")
        check_shell = shell
        if exit_code is None and command.get("state") == "ok":
            # Claude Code reports success without a numeric exit status.
            entered, rest = reply_places._leading_cd(shell)
            if entered and not any(operator for _, operator in chat_evidence._shell_tokens(rest.strip())):
                check_shell = rest
        reading, background = chat_evidence._read_checks(
            check_shell, exit_code, matches=_matches) if check_shell else (None, False)
        if not (reading is True if shell else command.get("check")):
            continue
        label = chat_evidence.command_label(command) or command.get("command") or "command text unavailable"
        label = redact.terminal(label).replace("\n", " ")
        foreground = command.get("foreground")
        if foreground is None:
            foreground = bool(shell and len(shell) < chat_evidence._COMMAND_LIMIT)
        yield command, f"#{number} {label}", foreground and not background


def _shell_removals(step, folder):
    entered, command = reply_places._leading_cd(step.shell)
    tokens = list(chat_evidence._shell_tokens(command.strip()))
    if not tokens or any(operator for _, operator in tokens):
        return
    words, raw = chat_evidence._launch_words([word for word, _ in tokens])
    if not words:
        return
    name = os.path.basename(words[0])
    if name in ("rm", "unlink"):
        args = raw[1:]
    elif name == "git" and words[1:2] == ["rm"]:
        args = raw[2:]
    else:
        return
    options = True
    files = []
    for word in args:
        if options and word == "--":
            options = False
        elif options and word.startswith("-"):
            if word not in ("-f", "-r", "-R", "-rf", "-fr", "--force", "--recursive"):
                return
        elif reply_places._LITERAL_PATH.fullmatch(word):
            files.append(shlex.split(word)[0])
        else:
            return
    base = folder / step.cwd if step.cwd else folder
    if entered:
        base = reply_places._from_working_folder(base, entered)
    if base is not None:
        yield from (base / name for name in files)


def removals(steps, folder):
    """Attribute a removal only to a successful step naming that exact path."""
    observed = {}
    for step in steps.values():
        if step.state != "ok" or not step.end:
            continue
        paths = [folder / name for name, kind in step.paths if kind == "removed"]
        if not paths and step.shell and step.start:
            paths = _shell_removals(step, folder)
        for path in set(paths):
            try:
                path = path.parent.resolve() / path.name
            except (OSError, RuntimeError, ValueError):
                continue
            observed[path] = step if path not in observed else None
    return observed


def _around_removal(check, removal):
    if not check or not check.end:
        return "Timing could not be placed", "check end unavailable"
    if removal.start and check.end[0] < removal.start[0]:
        return "Before the file's last change", "by the order of the agent's steps"
    if not check.start:
        return "Timing could not be placed", "check start unavailable"
    if removal.end[0] < check.start[0]:
        return "After the file's last change", "by the order of the agent's steps"
    if not removal.start:
        return "Timing could not be placed", "file change time unavailable"
    return "Timing could not be placed", "steps overlapped"


def line(path, changed, commands, steps, write_steps, removal=None):
    groups = {}
    for command, label, foreground in commands:
        if not foreground:
            title = "Timing could not be placed", "foreground check unverified"
        elif removal is not None:
            title = _around_removal(steps.get(command.get("id")), removal)
        else:
            title = _order(command, path, changed, steps, write_steps)
        groups.setdefault(title, []).append(label)
    if not groups:
        return "No command naming a test runner or check was recorded for this reply."
    return " · ".join(f"{title} ({reason}): {', '.join(labels)}" for (title, reason), labels in groups.items())
