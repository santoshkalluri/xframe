"""The agent adapter interface, the common turn events, and the turn runner.

The owner's architecture (docs/ARCHITECTURE.md, section 5) asks for one interface
around every agent CLI:

    detect()          locate the executable (returns its path or None)
    capabilities()    an explicit report: what is supported, with a reason when not
    start_session()   reserve a new native session id
    resume_session()  continue an existing native session id
    send_message()    start one interactive turn (returns the running Turn)
    stream_events()   the turn's common events, as they happen (Turn.events())
    interrupt()       stop the turn: the agent's whole process group
    open_native()     the command that hands the terminal to the agent's own UI
    get_status()      installed, version, sessions running here now, last usage seen

Everything agent-specific lives in that agent's module (agents/claude.py,
agents/codex.py): the executable, probing its --help, argv building, session-id
rules, stream parsing, usage reading, and how it phrases refusals. The rest of
XFRAME talks to agents only through this interface and the registry
(agents/__init__.py). Unsupported capabilities are reported, never simulated.
"""

import private_files
from agents import discovery
import asyncio
from dataclasses import dataclass, field, fields
import json
import os
from pathlib import Path
import re
import shutil
import signal
import subprocess
import threading
import time

import sessions
from sessions import ProtocolError
import redact
from textsafe import StreamCleaner, clean, one_line
import usage

LINE_LIMIT = 64 * 1024 * 1024
STDERR_KEEP = 16 * 1024
PROBE_VERSION = 5
PROBE_RETRY_SECONDS = 30


def neutral_folder(*avoid):
    """The working folder of every process XFRAME starts on its own (version and help
    probes, login checks, model lists, usage reads): a private, empty folder XFRAME owns,
    so no folder the user opened decides what those checks say. Measured: `claude auth
    status` run inside a folder whose .claude/settings.json sets apiKeyHelper answers with
    that helper as the login. Never inside XFRAME's own working folder or any of `avoid`
    (then "/", which only root can change); a check's answer describes the user's own setup."""
    import stat
    import trust
    try:
        here = os.getcwd()
    except OSError:                  # XFRAME's own folder was removed
        here = ""
    inside = [trust.real(a) for a in (here, *avoid) if a]

    def clear(folder):
        folder = trust.real(folder)
        return not any(folder == a or folder.startswith(a.rstrip(os.sep) + os.sep) for a in inside)

    folder = sessions.state_dir() / "neutral"
    try:
        private_files.directory(folder)
        info = os.lstat(folder)
        if stat.S_ISDIR(info.st_mode) and info.st_uid == os.getuid() and clear(folder):
            return str(folder)
    except OSError:
        pass
    return "/"


# -- events every adapter's parser produces ----------------------------------

@dataclass
class TextDelta:
    """A piece of the reply being streamed."""
    text: str


@dataclass
class Text:
    """A complete reply segment. When final, it replaces what was streamed for it."""
    text: str


@dataclass
class Tool:
    """A tool call. Sent again with the same id when it changes state."""
    id: str
    name: str = ""
    summary: str = ""
    state: str = "running"   # running, ok, error, denied, unknown (unidentified result)
    output: str = ""
    exit_code: int | None = None
    started: float | None = None
    ended: float | None = None
    duration: float | None = None
    cwd: str | None = None
    command: str | None = None
    file_paths: tuple[tuple[str, str], ...] = ()
    read_paths: tuple[str, ...] = ()
    skill: str | None = None
    hook_blocked: bool = False
    mcp: dict | None = None
    output_seen: bool = False


@dataclass
class Hook:
    """One reported hook run. A start carries blocked=None until an outcome arrives."""
    event: str
    tool: str
    blocked: bool | None
    message: str
    id: str = ""
    tool_id: str = ""


def event_label(value, limit=120):
    return one_line(redact.terminal(value), limit) if isinstance(value, str) else ""


def mcp_metadata(server, tool, arguments=None):
    """Describe JSON arguments without copying keys, values or nested material."""
    types = {str: "string", int: "number", float: "number", bool: "boolean",
             list: "array", dict: "object", type(None): "null"}
    if isinstance(arguments, dict):
        counts = {}
        for value in arguments.values():
            kind = types.get(type(value), "unknown")
            counts[kind] = counts.get(kind, 0) + 1
        shape = ", ".join(f"{count} {kind}" for kind, count in sorted(counts.items()))
        shape = shape or "no arguments"
    elif arguments is None:
        shape = ""
    else:
        shape = types.get(type(arguments), "unknown")
    return {"server": event_label(server, None), "tool": event_label(tool, None), "arguments": shape}


@dataclass
class Steered:
    """A message he sent while this turn runs (Turn.steer). state: "read" (the agent's own stream
    shows it was handed to the model), "lost" (it was never read: it goes after the reply). An
    adapter's parser gives "echo" for every user message its stream shows again; Turn sorts them."""
    text: str
    state: str = "read"
    style: str = ""
    awareness: str = ""

    @classmethod
    def from_sent(cls, sent, state):
        return cls(getattr(sent, "words", sent), state, getattr(sent, "style", ""))


class StyledSteer(str):
    """The wire text, with the owner's words kept apart from appended text."""

    def __new__(cls, words, style, *, awareness=None):
        wire = f"{words}\n\n{style}" if style else words
        sent = super().__new__(cls, awareness.append(wire) if awareness else wire)
        sent.words = words
        sent.style = style
        return sent


@dataclass
class Notice:
    text: str
    level: str = "warn"      # warn, info, config (an agent's own configuration warning), xframe (XFRAME's
                             # own note about this turn: never folded as a repeat)
    compaction: dict | None = None


@dataclass
class Compacting:
    active: bool


@dataclass
class Compacted:
    trigger: str | None = None
    pre_tokens: object = None       # raw counts, checked before display and storage
    post_tokens: object = None
    boundary_id: str | None = None


@dataclass
class Context:
    """How full the session's context window is, as the agent reported it: tokens in the last
    request's context and the window's size."""
    used: int
    size: int | None          # some stream readings give the used count without the window


@dataclass
class ContextWindow:
    """A model's reported capacity, even when there is no current reading for it."""
    model: str
    size: int


@dataclass
class Usage:
    """Plan usage the stream reported: [{window, percent, resets_at, status, plan}]."""
    observations: list


@dataclass
class Model:
    """The model the agent's stream reported for this turn."""
    name: str


@dataclass
class Error:
    text: str
    detail: str = ""
    raw: str = ""          # kept in the event log (redacted), never shown


@dataclass
class Done:
    """The agent reported the end of the turn."""
    ok: bool
    seconds: float | None = None
    cost: float | None = None
    tokens_in: int | None = None
    tokens_out: int | None = None


MAX_TOKEN_COUNT = 10**12


def valid_token_count(value):
    return type(value) is int and 0 <= value <= MAX_TOKEN_COUNT


def token_counts(counts, input_keys, output_key):
    """Read an input/output pair. An absent field is optional, but a bad value spoils the reading."""
    if not isinstance(counts, dict):
        return None, None
    values = [counts[key] for key in input_keys if key in counts]
    if not all(valid_token_count(counts[key]) for key in (*input_keys, output_key) if key in counts):
        return None, None
    tokens_in = sum(values) if values else None
    tokens_out = counts.get(output_key)
    return (tokens_in, tokens_out) if token_total(tokens_in, tokens_out) is not None else (None, None)


def token_total(tokens_in, tokens_out):
    """The same count for live readings and a finished try, with missing usage kept unknown."""
    values = [value for value in (tokens_in, tokens_out) if value is not None]
    if not values or not all(map(valid_token_count, values)):
        return None
    total = sum(values)
    return total if valid_token_count(total) else None


@dataclass
class Exit:
    """The process is gone. Always the last event of a turn."""
    code: int | None
    seconds: float
    interrupted: bool = False
    tools: int = 0
    delivered: bool | None = None   # interrupted: did the agent get (and keep) the message?


class ProtocolMismatch(RuntimeError):
    """The agent answered for a different session. The turn must stop."""


# -- the capability report ----------------------------------------------------

@dataclass
class Capability:
    supported: bool
    reason: str = ""         # why not, when unsupported

    def __bool__(self):
        return self.supported


def yes():
    return Capability(True)


def no(reason):
    return Capability(False, reason)


@dataclass
class Capabilities:
    """What one agent can do here. Each field says yes, or no and why."""
    id: str
    name: str
    installed: Capability
    version: str = ""
    sessions: Capability = field(default_factory=lambda: no(NOT_CHECKED))
    interactive: Capability = field(default_factory=lambda: no(NOT_CHECKED))
    native: Capability = field(default_factory=lambda: no(NOT_CHECKED))
    model: Capability = field(default_factory=lambda: no(NOT_CHECKED))
    effort: Capability = field(default_factory=lambda: no(NOT_CHECKED))
    usage: Capability = field(default_factory=lambda: no(NOT_CHECKED))
    interrupt: Capability = field(default_factory=lambda: no(NOT_CHECKED))
    model_aliases: tuple = ()
    effort_levels: tuple = ()
    problem: str = ""         # the CLI is installed but cannot be started (first useful error line)

    compact_limit_supported: bool | None = None  # unknown until the runtime has been checked

    WORDS = {"sessions": "saved sessions", "interactive": "interactive turns",
             "native": "a native terminal", "model": "model choice", "effort": "effort choice",
             "usage": "usage reporting", "interrupt": "interrupting a turn", "installed": "this machine"}

    def refusal(self, what):
        """A plain sentence: '<what> is not supported by <name>: <reason>.'"""
        capability = getattr(self, what)
        if capability.reason == NOT_CHECKED:       # unknown yet is never "not supported"
            return f"{self.name} is still being checked; try again in a moment."
        if what == "installed":
            if self.id in ("claude", "codex") and capability.reason.startswith("not found"):
                return f"{self.name} is not installed. /setup shows how to install it."
            return f"{self.name} is not installed ({capability.reason})."
        return f"{self.WORDS[what].capitalize()} is not supported by {self.name}: {capability.reason}."

    def report(self):
        """{capability: (supported, reason)} for every capability."""
        return {f.name: (bool(getattr(self, f.name)), getattr(self, f.name).reason)
                for f in fields(self) if isinstance(getattr(self, f.name), Capability)}


@dataclass
class Status:
    """What can be said about one agent right now. Every field comes from a real check."""
    id: str
    name: str
    installed: bool
    version: str
    running: list        # native ids of this workspace's sessions that are locked right now
    usage: list          # latest usage rows (usage.latest), may be empty
    state: str = "checking"   # checking, not installed, cannot start, not logged in, limit reached,
                              # native only, ready
    reason: str = ""          # why, in plain words (empty for ready)
    account: dict | None = None   # YOUR login {"logged_in", "method", "plan", "billed"}, None when unknown
    model: str = ""           # the model a turn would use, when known
    effort: str = ""
    model_source: str = ""    # "your choice", "config", "last seen", or the approved folder's file
    turns_via: str = ""       # how interactive turns run (e.g. "app-server", "exec --json")
    folder_login: str = ""    # how turns in the approved folder log in instead of yours, with its file
    unknown_model: str = ""   # said instead of a model when the next turn's is not known
    usage_note: str = ""      # why no usage is shown, when none is
    credit_balance: str = ""  # concise account balance when the provider reports dollars

    path: str | None = None
    outside_path: bool = False

    @property
    def usable(self):
        return self.state == "ready"


# -- helpers for reading --help text ------------------------------------------

def option_help(help_text, flag):
    """The description block of one option in a CLI's --help text, or None."""
    lines = help_text.splitlines()
    for index, line in enumerate(lines):
        if re.match(rf"^\s*(?:-\w, )?{re.escape(flag)}\b", line):
            block = [line]
            for follow in lines[index + 1:]:
                if re.match(r"^\s*-", follow) or not follow.strip():
                    break
                block.append(follow)
            return " ".join(" ".join(block).split())
    return None


def model_options(turn_help):
    """What a help text really advertises for --model (quoted aliases) and --effort (listed levels)."""
    model = option_help(turn_help, "--model")
    effort = option_help(turn_help, "--effort")
    aliases = re.findall(r"'([A-Za-z0-9][\w.\-]*)'", model or "")
    levels = []
    if effort:
        match = re.search(r"\(([a-z, ]+)\)", effort)
        if match:
            levels = [level.strip() for level in match.group(1).split(",") if level.strip()]
    return {"model_flag": model is not None, "model_aliases": aliases,
            "effort_flag": effort is not None, "effort_levels": levels}


def short_path(value, workspace):
    try:
        path = Path(value)
        if path.is_absolute() and workspace and path.is_relative_to(workspace):
            return redact.path(str(path.relative_to(workspace))) or "."
    except (TypeError, ValueError):
        pass
    return redact.path(str(value))


def tool_path(value, workspace):
    """Keep the full path apart from the shortened tool label."""
    if isinstance(value, str) and value and "\0" not in value:
        return os.path.join(workspace, value) if workspace else value


def tool_reads(name, arguments, workspace):
    """Paths explicitly passed to a read tool. Keep them separate from edits and labels."""
    if not isinstance(name, str) or not isinstance(arguments, dict):
        return ()
    name = name.rsplit("__", 1)[-1]
    if name in ("Read", "read_file", "read_text_file"):
        values = [arguments.get("file_path") or arguments.get("path")]
    elif name == "read_multiple_files" and isinstance(arguments.get("paths"), list):
        values = arguments["paths"]
    else:
        return ()
    return tuple(path for value in values if (path := tool_path(value, workspace)))


# -- the adapter base ----------------------------------------------------------

class AgentAdapter:
    """Base for one agent CLI. Subclasses fill in the agent-specific parts."""
    id = ""              # stored in the database (agent_sessions.agent): never change it
    name = ""            # shown to the user
    program_name = ""
    shows_usage_left = False
    worker_usage = "checked when the try ends"
    # Its own accent (tab, reply bar, footer name): a dark-theme starting point that ui.theme
    # passes through the colour rules, and the ANSI slot used when the terminal reports no
    # colours. tab_position orders the tab bar left to right.
    colour = "#a0a0a0"
    colour_slot = 7
    tab_position = 50

    # -- detect / capabilities / status ------------------------------------
    def compact_options(self, limit):
        return ()

    profile_key_names = frozenset()

    def process_env(self):
        """None inherits the native environment. Scoped runtimes supply their child environment."""
        if self.profile_key_names:
            return {k: v for k, v in os.environ.items() if k not in self.profile_key_names}
        return None

    def process_path(self):
        return os.get_exec_path(self.process_env())

    def output_secret(self):
        return ""

    def clean_output(self, value):
        return value

    def detect(self):
        """Refresh the location used by probes, account reads, turns and native windows."""
        name = self.program_name or type(self).executable  # older adapters supply a class string
        self._program = discovery.locate(name) if isinstance(name, str) and name else None
        self._search_env = (os.environ.get("HOME"), os.environ.get("PATH"))
        return self._program.path if self._program else None

    @property
    def program(self):
        if self.__dict__.get("_search_env") != (os.environ.get("HOME"), os.environ.get("PATH")):
            self.detect()
        return self._program

    @property
    def executable(self):
        program = self.program
        if program is None:
            raise FileNotFoundError(f"{self.name} is not installed")
        return program.path

    def still_installed(self):
        program = self.program
        return program is not None and os.path.isfile(program.path) and os.access(program.path, os.X_OK)

    def probe(self, path, cwd):
        """Ask the installed CLI what it supports (its --version and --help), run in `cwd` (a
        neutral folder, never the user's). Returns plain facts."""
        raise NotImplementedError

    def report(self, facts):
        """Turn probe facts into Capabilities."""
        raise NotImplementedError

    def capabilities(self, db=None, probe=True):
        """The capability report.

        Every launch probes the installed CLI once (check() or the first call with
        probe=True): a wrapper script on PATH can hide an upgrade, so nothing is
        trusted across launches. With probe=False and no probe yet in this run, the
        last report saved in the database is used for the first frame only, or None.
        """
        if probe:
            self.detect()
        program = self.program
        path = program.path if program else None
        if not path:
            return Capabilities(self.id, self.name, no("not found in PATH or the usual install folders"))
        if db is not None:
            try:
                database = db.execute("PRAGMA database_list").fetchone()[2]
            except Exception:
                database = ""
            if database:
                self.__dict__.setdefault("_probe_databases", {})[path] = database
        facts = self._facts.get(path)
        if facts is None and probe:
            facts = self.probe_now(path)            # in the neutral folder
            if db is not None and not facts.get("error"):
                sessions.set_setting(db, f"probe:{self.id}:{path}", json.dumps(facts))
        if facts is None and db is not None:
            try:
                cached = sessions.setting(db, f"probe:{self.id}:{path}")
                facts = json.loads(cached) if cached else None
            except Exception:
                facts = None
            if facts and facts.get("probe") != PROBE_VERSION:
                facts = None
            if facts:
                self.__dict__.setdefault("_cached_probe_facts", {})[path] = facts
        if facts is None:
            return None
        if facts.get("error"):
            return Capabilities(self.id, self.name, yes(), problem=facts["error"])
        return self.report(facts)

    @property
    def _facts(self):
        if "_facts_by_path" not in self.__dict__:
            self._facts_by_path = {}
        return self._facts_by_path

    def probe_now(self, path=None, near=None):
        """Probe the CLI now (blocking; safe in a thread) and remember it for this run. It
        runs in the neutral folder (never in or below `near`, the folder in use)."""
        path = path or (self.program.path if self.program else None)
        if not path:
            return {"error": "not found in PATH or the usual install folders", "probe": PROBE_VERSION}
        try:
            facts = {**self.probe(path, neutral_folder(near)), "probe": PROBE_VERSION}
        except subprocess.CalledProcessError as exc:
            facts = {"error": "cannot start: " + first_error_line(self.clean_output(exc.output), exc.returncode),
                     "probe": PROBE_VERSION}
        except subprocess.TimeoutExpired as exc:
            facts = {"error": f"did not answer `{' '.join(map(str, exc.cmd[1:])) or '--version'}` in "
                              f"{exc.timeout:.0f} s", "noanswer": True, "probe": PROBE_VERSION}
        except OSError as exc:
            facts = {"error": f"cannot start: {exc.strerror or exc}", "probe": PROBE_VERSION}
        except (IndexError, ValueError) as exc:
            facts = {"error": f"cannot start: unexpected answer ({exc.__class__.__name__})",
                     "probe": PROBE_VERSION}
        self._facts[path] = facts
        return facts

    def _cache_probe_facts(self, path, facts):
        """Keep background probe additions with the ordinary path-specific facts."""
        database = self.__dict__.get("_probe_databases", {}).get(path)
        if not database or facts.get("error"):
            return
        try:
            with private_files.connect(database, timeout=.2) as db:
                sessions.set_setting(db, f"probe:{self.id}:{path}", json.dumps(facts))
        except Exception:
            pass

    def check_once(self, workspace=None, again=False, refresh_account=False):
        """check(), once per run unless `again`: a second caller (a message sent while the
        start-up check still runs) waits for the first instead of probing again. again=True
        checks anew (back from the agent's own terminal, after a failed turn). Blocking:
        call it in a thread, never from the screen's own loop."""
        lock = self.__dict__.setdefault("_check_lock", threading.Lock())
        with lock:
            self.detect()
            program = self.program
            changed = program != getattr(self, "_checked_program", None)
            if again or changed or not getattr(self, "_checked", False) or (program and program.path not in self._facts):
                self.check(workspace)
                if program and not self.still_installed():
                    self.detect()                  # removed while it was being checked: never "ready"
                    if self.program != program:
                        self.check(workspace)
                return True
            if refresh_account and program and not self._facts.get(program.path, {}).get("error"):
                self.read_account(workspace)
                return True
            return False

    def refresh_installation(self, workspace, state, manual=False, waiting=True, account_wait=None):
        """Look for a changed executable. Reuse its version while checking sign-in."""
        needs_login = state in ("not logged in", "login unknown", "login failed")
        broken = state in ("cannot start", "did not answer")
        retry = manual or time.monotonic() - getattr(self, "_checked_at", 0) >= PROBE_RETRY_SECONDS
        # The sign-in check starts the agent's program: by itself only while no agent is usable, and then
        # not more often than the retry time (a program that hangs would otherwise be started without end).
        # The caller shortens the wait when the user comes back to the window.
        account_wait = PROBE_RETRY_SECONDS if account_wait is None else account_wait
        again_account = waiting and time.monotonic() - getattr(self, "_account_at", 0) >= account_wait
        return self.check_once(workspace, again=broken and retry,
                               refresh_account=manual or (needs_login and again_account))

    def mark_checking(self):
        """Show "checking" from the moment a new check is decided, before its thread runs."""
        self._checked = False

    def _begin_check(self):
        """Forget what the last check found before this one starts: until it ends, the state
        is "checking", never the old answer (an old "logged in" would show a green ready
        that nothing supports)."""
        self._checked = False
        for name in ("_account", "_server_info"):
            self.__dict__.pop(name, None)
        self.detect()
        self._checked_program = self.program
        if self.program:
            self._facts.pop(self.program.path, None)

    def check(self, workspace=None):
        """Everything slow, in one go (blocking; run it in a thread): probe, login state,
        and whatever else this agent can report without a turn. Kept for this run."""
        self._begin_check()
        facts = self.probe_now(near=workspace)
        if not facts.get("error"):
            self.read_account(workspace)
        self._checked = True
        self._checked_at = time.monotonic()
        return facts

    def read_account(self, workspace):
        self._account_at = time.monotonic()
        try:
            self._account = self.account(workspace)
        except Exception as exc:
            self._account = {"logged_in": None,
                             "reason": f"the login check failed: {one_line(exc, 120) or exc.__class__.__name__}"}

    def account(self, workspace=None):
        """Login state as the CLI reports it without a turn, or None when it cannot tell:
        {"logged_in": bool, "method": str, "plan": str, "billed": True | False | None}.
        The user's own login: asked from the neutral folder (never in or below `workspace`)."""
        return None

    unknown_model = ""               # what to say when the next turn's model is not known

    @property
    def short_name(self):
        """The name on a crowded agents line ("Claude" for "Claude Code")."""
        return self.name

    def short_model(self, model):
        """A model's name on a crowded agents line; never cut in the middle."""
        return model

    def same_model(self, chosen, running):
        """Whether a model chosen by name is the model an entry already runs (its reported id)."""
        return bool(chosen) and chosen == running

    shows_default = False            # True: its Default entry is shown as "default · <model>"

    def display_model(self, name):
        """How a model name is shown (the agent's own form when it has one)."""
        return name

    def model_label(self, value):
        """How a row of the model list is shown."""
        return self.display_model(value)

    def model_rows(self, aliases):
        """The model list after Default (values; model_label shows them)."""
        return list(aliases)
    usage_note = ""                  # why there is no usage yet (shown instead of nothing)
    # True when a resumed conversation keeps its own model (what it last reported is what
    # its next turn uses, unless you choose another); False when the agent's defaults apply.
    conversation_keeps_model = False

    def current_model(self, db, *, use_choices=True):
        """(model, effort, source) a turn would use, when really known; ("", "", "") otherwise."""
        if not use_choices:
            return "", "", ""
        chosen = sessions.setting(db, f"model:{self.id}") or ""
        chosen_effort = sessions.setting(db, f"effort:{self.id}") or ""
        if chosen or chosen_effort:
            return chosen, chosen_effort, "your choice"
        return "", "", ""

    def model_settings(self, db, view=None, *, use_choices=True):
        model, effort, source = self.current_model(db, use_choices=use_choices)
        view = view or {}
        if view.get("model") and source not in ("your choice", "environment"):
            model, source = view["model"]
        if view.get("effort") and (not use_choices or not sessions.setting(db, f"effort:{self.id}")):
            effort = view["effort"][0]
        return one_line(model, 80), one_line(effort, 40), source

    def get_status(self, db, workspace, probe=True, view=None):
        """Installed, version, state with a plain reason, login, model/effort, sessions of
        this workspace locked right now, and the last usage seen. With probe=False it never
        blocks (the app's case: slow facts come from check(), run in the background at
        start); otherwise an agent never looked at is probed (--version) first.

        What it means: the login, model and usage describe YOUR own setup (checked from the
        neutral folder). `view` (folder_view of a folder you approved) adds what a turn there
        uses instead, always with the file it comes from; before approval nothing in the
        folder changes what is shown."""
        caps = self.capabilities(db, probe=False)
        if caps is None and probe:
            caps = self.capabilities(db)
        running = [row["native_id"] for row in sessions.list_sessions(db, workspace)
                   if row["agent"] == self.id and sessions.is_locked(row["native_id"])]
        rows = usage.latest(db, self.id)
        if (self.__dict__.get("_account") or {}).get("billed") is True:
            rows = []          # paying per token: the plan's usage windows say nothing about this key
        model, effort, source = self.model_settings(db, view)
        view = view or {}
        if view.get("login"):
            rows = []          # another login: your plan's usage windows say nothing about it
        program = self.program
        status = Status(self.id, self.name, bool(caps and caps.installed),
                        one_line(caps.version, 60) if caps else "", running, rows,
                        account=self.__dict__.get("_account"), model=model,
                        effort=effort, model_source=source, turns_via=self.turns_via,
                        folder_login=one_line(view.get("login") or "", 160),
                        unknown_model=self.unknown_model, path=program.path if program else None,
                        outside_path=bool(program and program.outside_path))
        if not rows:
            billed = (self.__dict__.get("_account") or {}).get("billed") is True or view.get("login")
            status.usage_note = ("not shown: this login pays per token, the plan's windows say nothing "
                                 "about it" if billed else
                                 self.usage_note or f"not known yet, {self.name} has not reported it")
        account = status.account or {}
        limited = [r for r in rows if (r["status"] in usage.LIMITED or r["percent"] >= 100)
                   and (not r["resets_at"] or r["resets_at"] > time.time())]
        if caps is None or (caps.installed and not self.__dict__.get("_checked")):
            status.state, status.reason = "checking", ""
        elif not caps.installed:
            status.state, status.reason = "not installed", caps.installed.reason
        elif caps.problem:
            status.model = status.effort = ""           # a broken agent shows no model or usage
            status.usage = []
            noanswer = (self._facts.get(status.path) or {}).get("noanswer")
            status.state, status.reason = ("did not answer" if noanswer else "cannot start"), caps.problem
        elif account.get("logged_in") is False:
            status.state = "not logged in"
            status.reason = f"{self.name} is not logged in {DASH} ctrl+t opens its terminal to log in"
        elif account.get("logged_in") is None and account.get("reason"):
            # The check failed: unknown is not ready. A turn may still be tried.
            status.state = "login unknown"
            status.reason = account["reason"]
        elif self.__dict__.get("_auth_failure"):
            # The last turn was refused for its credentials, whatever the login check says.
            status.state = "login failed"
            status.reason = self._auth_failure
        elif limited:
            when = usage.when_text(limited[0]["resets_at"])
            status.state = "limit reached"
            status.reason = f"{limited[0]['window']} limit reached" + (f", resets {when}" if when else "")
        elif not caps.interactive:
            status.state, status.reason = "native only", caps.interactive.reason
        else:
            status.state = "ready"
        return status

    def folder_view(self, folder):
        """What a turn in `folder` uses instead of your own setup, read only after you
        approved the folder's config: {"model": (name, source), "effort": (level, source),
        "login": "how it logs in (file)"}, {} when nothing differs. Blocking (a thread)."""
        return {}

    def effort_levels_for(self, model, caps):
        """Effort levels offered when `model` is chosen (None: the CLI's default model)."""
        return caps.effort_levels

    # -- what the agent's own terminal handles, and project trust -----------
    native_commands = frozenset()      # slash commands that live in the agent's own terminal
    models_from = "--help"              # where the offered model names come from
    prompt_on_stdin = False             # True: turn_argv leaves the prompt out; it goes on stdin
    stdin_stream = False                # True: stdin takes one message per line (stdin_message) and stays
                                        # open while the turn runs, so Turn.steer can add one; closed at Done

    def stdin_message(self, text):
        """One message as the agent reads it on stdin when stdin_stream is on (bytes, one line)."""
        raise NotImplementedError
    probe_timeout = 8                   # seconds a --version / --help may take
    keeps_partial_reply = None          # after an interrupt, does the agent keep the text it had
                                        # streamed? True/False when measured, None when unknown

    def record_size(self, native_id):
        """How many bytes the agent's own session record has now (0 when there is none)."""
        record = self.session_record(native_id)
        try:
            return record.stat().st_size if record else 0
        except OSError:
            return 0

    def kept_message(self, native_id, prompt, offset):
        """Whether the agent wrote `prompt` into its own session record after `offset` bytes:
        it has the message and its next turn knows it. Looked for as the agents store text
        (JSON strings, with or without non-ASCII escaped), by its first line."""
        record = self.session_record(native_id)
        if record is None:
            return False
        try:
            with open(record, "rb") as handle:
                handle.seek(offset)
                data = handle.read(64 << 20)
        except OSError:
            return False
        first = (prompt.strip().splitlines() or [""])[0][:120]
        if not first:
            return False
        needles = {json.dumps(first)[1:-1], json.dumps(first, ensure_ascii=False)[1:-1]}
        return any(needle.encode("utf-8", "surrogateescape") in data for needle in needles)

    def session_progress(self, native_id):
        """How far the agent's own record has got (None: no record). A native visit "sent
        something" when this grew; adapters count what only a message adds."""
        record = self.session_record(native_id)
        if record is None:
            return None
        try:
            return record.stat().st_size
        except OSError:
            return None

    def _count_lines(self, native_id, needle):
        record = self.session_record(native_id)
        if record is None:
            return None
        try:
            with open(record, "rb") as handle:
                return sum(1 for line in handle if needle in line)
        except OSError:
            return None
    turns_via = ""

    def trusted(self, path):
        """Whether the agent's own record approves the config this folder carries: it must
        name exactly every carrying folder (trust.covered_exactly). True, False, or None when
        it cannot be read reliably. Read-only. A parent or git root record never counts."""
        return None

    def project_files(self, path):
        """[trust.Item] the agent config this folder carries: what the agent would load
        because of where it runs, with the details a careful person checks. The default is
        conservative for an agent that does not say: every config container and instruction
        file in the folder and every level above it (trust.levels), all counted as able to
        run commands."""
        import trust
        items = []
        for level in trust.levels(path):
            for name in (*trust.CONTAINERS, ".mcp.json", "CLAUDE.md", "CLAUDE.local.md", "AGENTS.md",
                         "AGENTS.override.md"):
                candidate = level / name
                if candidate.exists() or candidate.is_symlink():
                    items.append(trust.Item(str(candidate), "agent config", [("info", name)], trust.RUNS,
                                            str(level)))
        return items

    AUTH_FAILURE = re.compile(r"invalid api key|invalid_api_key|authentication_error|401 unauthorized|"
                              r"\bunauthorized\b|invalid x-api-key|please run /login|not logged in", re.I)

    def note_turn_result(self, errors, ok):
        """After a turn: an error that says the credentials were refused makes the state
        "login failed" (shown until a turn succeeds); a turn that succeeds clears it."""
        if ok:
            self.__dict__.pop("_auth_failure", None)
            return
        for text in errors:
            if self.AUTH_FAILURE.search(text):
                self._auth_failure = f"the last turn was refused: {one_line(text, 120)}"
                return

    def outside_process(self, native_id):
        """Best effort: "name (pid N)" of a live process XFRAME did not start whose command
        line carries this session id anywhere (another terminal running the agent on it),
        else None. Linux (/proc) only; an agent whose other process does not carry the id
        (e.g. `claude --continue`) can override this."""
        return sessions.outside_process(native_id)

    def will_ask(self, path):
        """Whether the agent's own terminal will ask before loading this folder's config, by
        the agent's own rules. False when unknown: then XFRAME asks first."""
        return False

    def trust_side_effect(self, path):
        """A plain sentence when starting a conversation here makes the agent write a trust
        record of its own (shown by /trust before the user says yes), else None."""
        return None

    session_record_supported = False

    def session_record(self, native_id):
        """The agent's own file for this session, if it exists (read-only), else None."""
        return None

    # -- sessions ------------------------------------------------------------
    def start_session(self, workspace, title):
        """Reserve a new native session id. May block (run it in a thread)."""
        raise NotImplementedError

    def fork_session(self, native_id, checkpoint, workspace, title):
        """Create a session ending at checkpoint. Providers opt in explicitly."""
        raise ProtocolError(f"{self.name} cannot go back in a conversation.")

    def resume_session(self, native_id):
        """Continue an existing native session. Returns the id the CLI resumes by."""
        return native_id

    def fresh(self, native_id, default):
        """Whether the next run must create this session rather than resume it. Agents
        that can tell from their own records say so; others keep the caller's answer."""
        return default

    # -- interactive turns ---------------------------------------------------
    def send_message(self, native_id, fresh, prompt, workspace, lock_fds=(), model=None, effort=None):
        """Start one interactive turn. Iterate stream_events(turn) to run it."""
        return self.turn_type()(self, native_id, fresh, prompt, workspace, lock_fds, model, effort)

    def turn_type(self):
        return Turn

    def stream_events(self, turn):
        """The turn's events as they happen; Exit is always last."""
        return turn.events()

    def interrupt(self, turn):
        """Stop the turn: SIGTERM to the agent's process group, then SIGKILL."""
        turn.interrupt()

    def turn_argv(self, native_id, fresh, prompt, model=None, effort=None):
        raise NotImplementedError

    def parser(self, native_id, workspace):
        """An object with feed(event: dict) -> [events] for this agent's JSON lines."""
        raise NotImplementedError

    def retry(self, parser, code, stderr, fresh):
        """After a failed attempt: the 'fresh' flag to retry once with, or None for no retry."""
        return None

    def refusal(self, code, stderr):
        """A plain message when the CLI refused to run here (not a crash), else None."""
        return None

    def read_usage(self, workspace=None):
        """Usage observations read without a turn, or None when this agent cannot do that."""
        return None

    # -- native terminal -----------------------------------------------------
    def open_native(self, native_id, fresh, model=None, effort=None):
        """The command that runs the agent's own interactive terminal on this session."""
        raise ProtocolError(f"{self.name} has no native terminal.")


# -- running one turn (the same for every agent) --------------------------------

@dataclass
class _Retry:
    fresh: bool = False


class Turn:
    """One interactive turn: start the agent, parse its stream, stop it on request."""

    token_usage = None       # optional callback for a worker's running token total
    launch_options = ()       # this turn's top-level CLI options, including any retry
    token_stop_requested = False
    _token_stop_timer = None
    protocol_finished = False

    def __init__(self, adapter, session_id, fresh, prompt, workspace, lock_fds=(), model=None, effort=None):
        self.adapter = adapter
        self.model = model
        self.effort = effort
        self.session_id = session_id
        self.fresh = fresh
        self.prompt = prompt
        self.workspace = workspace
        self.lock_fds = tuple(lock_fds)
        self.process = None
        self.interrupted = False
        self.sent = False            # the message was handed to the agent (stdin written, or turn/start)
        self.on_sent = None
        self.sent_at_ns = None
        self.steered = []            # messages handed over mid-run (steer) that the agent has not read yet
        self._stdin_open = False     # stdin_stream: open for one more message
        self._echoed = False         # stdin_stream: the agent's own echo of the first message was seen
        self._stop = asyncio.Event()
        self.reports = []            # its keepers' reports (agents/keeper.py)
        self.turn_env = {}

    def process_env(self):
        env = self.adapter.process_env()
        if not self.turn_env:
            return env
        return {**(os.environ if env is None else env), **self.turn_env}

    def notify_delivery(self):
        if self.on_sent is not None:
            self.on_sent()

    def interrupt(self):
        """Stop the whole process group. Safe to call more than once."""
        self.interrupted = True
        self._stop.set()
        self._signal(signal.SIGTERM)

    def interrupt_at_token_limit(self):
        """Give a protocol interrupt half a second, then let the keeper end the process tree."""
        self.token_stop_requested = True
        loop = asyncio.get_running_loop()
        self._token_stop_timer = loop.call_later(.5, self._signal, signal.SIGTERM)
        self.interrupt()

    def _signal(self, number):
        if self.process is not None and self.process.returncode is None:
            kill_group(self.process.pid, number)

    async def steer(self, text):
        """Hand `text` to the agent while this turn runs: it reads it at its next step. False
        when this agent, or this moment, cannot take it (then it goes after the reply)."""
        if not self.adapter.stdin_stream or not self._stdin_open or not self.sent or self.interrupted \
                or self.process is None or self.process.returncode is not None:
            return False
        try:
            self.process.stdin.write(self.adapter.stdin_message(text))
            self.steered.append(text)            # before the drain: its echo may come meanwhile
            await self.process.stdin.drain()
        except (BrokenPipeError, ConnectionResetError, RuntimeError, AttributeError):
            if text in self.steered:
                self.steered.remove(text)
            return False
        return True

    def finish_steering(self):
        """Release any wait for a push answer after this turn ends."""

    def _close_stdin(self):
        self._stdin_open = False
        try:
            self.process.stdin.close()
        except (BrokenPipeError, ConnectionResetError, RuntimeError, AttributeError):
            pass

    def _sorted_echo(self, item):
        """The agent showed a user message again: the first message once (dropped), or a steered
        one (now read). Anything else is dropped."""
        read = self._read_steered(item.text)
        if read is not None:
            return read
        self._echoed = True
        return None

    def _read_steered(self, text):
        if text in self.steered:
            return Steered.from_sent(self.steered.pop(self.steered.index(text)), "read")
        return None

    def _lost(self):
        """The steered messages the agent never read: they go after the reply."""
        lost, self.steered = self.steered, []
        return [Steered.from_sent(text, "lost") for text in lost]

    def argv(self):
        argv = self.adapter.turn_argv(self.session_id, self.fresh, self.prompt, self.model, self.effort)
        return [argv[0], *self.launch_options, *argv[1:]]

    async def receive_control(self, event):
        return False

    async def events(self):
        started = time.monotonic()
        tools = set()
        attempts = 0
        notices = set()
        stream = StreamCleaner()     # deltas are raw: a sequence may be split between two
        try:
            while True:
                attempts += 1
                retry = None
                self.protocol_finished = False
                attempt = self._attempt(started, tools)
                try:
                    async for event in attempt:
                        if isinstance(event, _Retry):
                            retry = event
                            break
                        if isinstance(event, TextDelta):
                            safe = stream.feed(event.text)
                            if safe:
                                yield TextDelta(safe)
                            continue
                        rest = stream.end()
                        if rest:
                            yield TextDelta(rest)
                        if isinstance(event, Exit):
                            # What the agent left running was closed by its keeper: said once.
                            line = closed_line([n for report in self.reports for n in closed_names(report)])
                            if line:
                                yield Notice(line[0].upper() + line[1:] + ".", level="info")
                        if isinstance(event, Notice):
                            # "Reconnecting... 2/5" and the like: one line per kind of message.
                            key = re.sub(r"\d+", "#", event.text)
                            if key in notices:
                                continue
                            notices.add(key)
                        yield event
                finally:
                    await attempt.aclose()
                if retry is None or attempts > 1 or self.interrupted:
                    return
                self.fresh = retry.fresh
        finally:
            if self._token_stop_timer is not None:
                self._token_stop_timer.cancel()
            # The consumer went away (app closed, task cancelled): never leave the agent running.
            if self.process is not None and self.process.returncode is None:
                group = self.process.pid
                self._signal(signal.SIGTERM)
                timer = threading.Timer(6, kill_group, (group, signal.SIGKILL))   # the keeper cleans first
                timer.daemon = True
                timer.start()

    async def _attempt(self, started, tools):
        name = self.adapter.name
        if self.interrupted:            # stopped before the agent existed: it never starts
            yield Exit(None, time.monotonic() - started, interrupted=True)
            return
        parser = self.adapter.parser(self.session_id, self.workspace)
        if self.token_usage is not None and hasattr(parser, "token_usage"):
            parser.token_usage = self.token_usage
        on_stdin = self.adapter.prompt_on_stdin
        try:
            argv, report = kept(self.argv())
            self.reports.append(report)
            if not on_stdin:
                self.sent_at_ns = time.time_ns()
            self.process = await asyncio.create_subprocess_exec(
                *argv,
                cwd=self.workspace, env=self.process_env(),
                stdin=asyncio.subprocess.PIPE if on_stdin else asyncio.subprocess.DEVNULL,
                stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE,
                start_new_session=True, pass_fds=self.lock_fds, limit=LINE_LIMIT,
                preexec_fn=die_with_parent)
        except (OSError, ProtocolError) as exc:
            self.sent_at_ns = None
            yield Error(self.adapter.clean_output(f"Could not start {name}: {exc}"))
            yield Exit(None, time.monotonic() - started)
            return
        if self.interrupted:             # the stop arrived before the process handle was ready
            self._signal(signal.SIGTERM)
        if not on_stdin:
            self.sent = True             # the prompt is in its arguments
            self.notify_delivery()
        stream_in = on_stdin and self.adapter.stdin_stream
        self.steered, self._echoed = [], False
        if on_stdin:
            # The prompt goes on stdin: no size limit from the argument list, and not
            # visible to other users in `ps`. A stdin_stream agent keeps it open for steer().
            self._stdin_open = stream_in
            first = self.adapter.stdin_message(self.prompt) if stream_in else self.prompt
            asyncio.create_task(self._feed_stdin(first, keep_open=stream_in)).add_done_callback(
                lambda task: task.cancelled() or task.exception())
        stderr = bytearray()
        stderr_task = asyncio.create_task(self._drain(self.process.stderr, stderr))
        stop_task = asyncio.create_task(self._stop.wait())
        done = None
        garbage = []
        fatal = None
        buffered = []      # held back only while a session-id retry is still possible
        # A process the agent started in the background (a daemon, `setsid ... &`) can keep
        # the agent's stdout open after the agent itself has exited. Once the agent is gone,
        # what is left is read for a short while, then the turn ends instead of waiting forever.
        # (asyncio's process.wait() also waits for the pipes to close, so the exit is
        # watched through returncode instead.)
        exited = asyncio.create_task(self._exited())
        try:
            while True:
                line_task = asyncio.create_task(self.process.stdout.readline())
                line_task.add_done_callback(lambda task: task.cancelled() or task.exception())
                listening = {line_task} if self.token_stop_requested else {line_task, stop_task}
                waiting = listening | (set() if exited.done() else {exited})
                finished, _ = await asyncio.wait(waiting, return_when=asyncio.FIRST_COMPLETED,
                                                 timeout=2 if exited.done() else None)
                if exited in finished and not finished & listening:
                    finished, _ = await asyncio.wait(listening,
                                                     return_when=asyncio.FIRST_COMPLETED, timeout=2)
                if line_task not in finished:
                    line_task.cancel()
                    if stop_task in finished and self.token_stop_requested:
                        continue    # keep reading while the keeper shuts down the worker
                    break
                try:
                    line = line_task.result()
                except (ValueError, asyncio.LimitOverrunError):
                    garbage.append("(an event line over the size limit)")
                    continue
                if not line:
                    break
                text = line.decode("utf-8", "replace").strip()
                if not text:
                    continue
                try:
                    event = json.loads(text)
                    if not isinstance(event, dict):
                        raise ValueError("not an object")
                except ValueError:
                    garbage.append(self.adapter.clean_output(text)[:300])
                    continue
                event = self.adapter.clean_output(event)
                if event.get("type") == "control_request" and await self.receive_control(event):
                    continue
                try:
                    parsed = parser.feed(event)
                except ProtocolMismatch as exc:
                    fatal = str(exc)
                    self._signal(signal.SIGTERM)
                    break
                except (KeyError, TypeError, AttributeError) as exc:
                    garbage.append(f"{self.adapter.clean_output(text)[:200]} ({exc.__class__.__name__})")
                    continue
                if self.token_usage is not None and parsed and isinstance(parsed[-1], Done):
                    self.protocol_finished = True    # another event from this same line may be yielded first
                for item in parsed:
                    if isinstance(item, Steered):
                        item = self._sorted_echo(item)
                        if item is None:
                            continue
                    if isinstance(item, Tool):
                        tools.add(item.id)
                    if isinstance(item, Done):
                        done = item
                        self.protocol_finished = True
                        if self._stdin_open:
                            # Its answer is complete: stdin closes so it ends as before. A message
                            # steered too late is read now (its echo comes) or never (lost below).
                            self._close_stdin()
                    if getattr(parser, "hold", False):
                        buffered.append(item)
                    else:
                        yield item
        finally:
            stop_task.cancel()
            if not exited.done():
                exited.cancel()
        code = await self._wait()
        self.checkpoint = getattr(parser, "checkpoint", None)
        self.forked_session = getattr(parser, "forked_session", None)
        stderr_task.cancel()
        try:
            await stderr_task
        except asyncio.CancelledError:
            pass
        tail = clean(self.adapter.clean_output(stderr.decode("utf-8", "replace"))).strip()

        if not self.interrupted:
            fresh = self.adapter.retry(parser, code, tail, self.fresh)
            if fresh is not None:
                for item in self._lost():
                    yield item
                yield _Retry(fresh=fresh)
                return
        for item in buffered:
            yield item
        for item in self._lost():
            yield item

        seconds = time.monotonic() - started
        if self.token_stop_requested and done is not None and done.ok:
            self.interrupted = False
            yield Exit(0, seconds, tools=len(tools))
            return
        if self.interrupted:
            yield Exit(code, seconds, interrupted=True, tools=len(tools))
            return
        raw = "\n".join(garbage[-3:])
        cut = "its last output was cut off" if garbage else ""
        refused = self.adapter.refusal(code, tail) if code else None
        if fatal:
            yield Error(fatal)
        elif refused:
            yield Notice(refused)
        elif code and (done is None or done.ok):
            yield Error(f"{name} {exit_words(code)}", detail=last_lines(tail, 6) or cut, raw=raw)
        elif done is None:
            yield Error(f"{name} stopped before finishing the turn",
                        detail=last_lines(tail, 6) or cut, raw=raw)
        elif garbage:
            yield Notice(f"Ignored {len(garbage)} unreadable line{'s' if len(garbage) > 1 else ''} "
                         f"from {name}", level="info")
        yield Exit(code, seconds, tools=len(tools))

    async def _feed_stdin(self, text, keep_open=False):
        try:
            if self.interrupted:         # Esc came first: the message is never handed over
                keep_open = False
                return
            data = text if isinstance(text, bytes) else text.encode("utf-8", "surrogateescape")
            self.sent_at_ns = time.time_ns()
            self.process.stdin.write(data)
            self.sent = True
            await self.process.stdin.drain()
            self.notify_delivery()
        except (BrokenPipeError, ConnectionResetError):
            keep_open = False
        finally:
            if not keep_open:
                self._close_stdin()

    async def _exited(self, limit=None):
        """The exit status once the process has exited (not waiting for its pipes, which a
        leftover background process may hold open), or None after `limit` seconds."""
        deadline = None if limit is None else time.monotonic() + limit
        while self.process.returncode is None:
            if deadline is not None and time.monotonic() >= deadline:
                return None
            await asyncio.sleep(0.05)
        return self.process.returncode

    async def _wait(self):
        code = await self._exited(4.5)   # the keeper: the agent ends, then it closes what the agent left
        if code is None:
            # Still there: SIGTERM, so the keeper stops the agent (SIGKILL after 1.5 s) and still
            # closes what it left. A SIGKILL now would end the keeper too, before it cleans up.
            self._signal(signal.SIGTERM)
            code = await self._exited(5)
        if code is None:
            self._signal(signal.SIGKILL)
            code = await self._exited(3)
        transport = getattr(self.process, "_transport", None)
        if code is not None and transport is not None:
            transport.close()          # let go of pipes a leftover process may still hold
        return code

    async def _drain(self, stream, buffer):
        while True:
            chunk = await stream.read(65536)
            if not chunk:
                return
            buffer.extend(chunk)
            del buffer[:-STDERR_KEEP]


# -- the keeper: what an agent leaves running is closed when it ends (agents/keeper.py) -----------
KEEPER = Path(__file__).with_name("keeper.py")
_kept = {"folder": None, "open": set()}       # report files of keepers whose report was not read yet


STALE_REPORT = 3600       # a report nobody read for an hour: its XFRAME is gone (killed); removed


def report_folder():
    """One private folder per user for the keepers' reports: in the runtime folder (cleared at
    logout), else the temp folder. Never a new folder per process (a process killed by a signal
    cannot clean up). Reports nobody read for an hour are removed here. A folder of that name that
    is not this user's own private folder is not used: then a fresh one is made."""
    import stat
    import tempfile
    base = os.environ.get("XDG_RUNTIME_DIR") or tempfile.gettempdir()
    folder = os.path.join(base, f"xframe-keeper-{os.getuid()}")
    try:
        os.mkdir(folder, 0o700)
        os.chmod(folder, 0o700)
    except FileExistsError:
        pass
    except OSError:
        return private_files.scratch_directory(prefix="xframe-keeper-")
    info = os.lstat(folder)
    if not stat.S_ISDIR(info.st_mode) or info.st_uid != os.getuid() or info.st_mode & 0o077:
        return private_files.scratch_directory(prefix="xframe-keeper-")
    now = time.time()
    for name in os.listdir(folder):
        path = os.path.join(folder, name)
        try:
            if now - os.lstat(path).st_mtime > STALE_REPORT:
                os.remove(path)
        except OSError:
            pass
    return folder


def kept(argv, die=True, native=False):
    """(argv run under a keeper, its report path). The executable is looked up first, so a
    missing one fails here as before (OSError), not inside the keeper."""
    import errno
    import sys
    import uuid
    if shutil.which(argv[0]) is None:
        raise FileNotFoundError(errno.ENOENT, os.strerror(errno.ENOENT), argv[0])
    if _kept["folder"] is None or not os.path.isdir(_kept["folder"]):
        _kept["folder"] = report_folder()
    report = os.path.join(_kept["folder"], uuid.uuid4().hex + ".json")
    _kept["open"].add(report)
    flags = ",".join(f for f, on in (("die", die), ("native", native)) if on) or "-"
    return [sys.executable, "-I", "-S", str(KEEPER), report, flags, "--", *argv], report


def closed_names(report):
    """The names of what a keeper closed (it wrote them before it ended); [] when nothing, or
    when the keeper itself was killed. Called once its keeper has ended; read once."""
    _kept["open"].discard(report)
    try:
        with open(report) as handle:
            names = json.load(handle).get("closed") or []
    except (OSError, ValueError, AttributeError):
        return []
    try:
        os.remove(report)
    except OSError:
        pass
    return [str(n) for n in names]


def closed_line(names):
    if not names:
        return ""
    shown = ", ".join(dict.fromkeys(names))
    return f"closed {len(names)} leftover program{'s' if len(names) != 1 else ''}: {shown}"


def closed_at_exit(wait=4.0):
    """At XFRAME's exit: the keepers still running were told to stop (their agent's turn was
    cancelled, or XFRAME's end reached them); wait a little for their reports. One line, or ""."""
    deadline = time.monotonic() + wait
    names = []
    while _kept["open"] and time.monotonic() < deadline:
        for report in list(_kept["open"]):
            if os.path.exists(report):
                names += closed_names(report)
        if _kept["open"]:
            time.sleep(0.05)
    return closed_line(names)


def die_with_parent():
    """Linux: the agent gets SIGKILL if XFRAME itself is killed (even by SIGKILL).

    It runs in its own session so Esc can stop its whole group; without this an
    XFRAME killed with SIGKILL would leave it running. Its own children are not
    covered by this (they are only stopped by the group kill on interrupt/exit).
    """
    try:
        import ctypes
        ctypes.CDLL(None, use_errno=True).prctl(1, signal.SIGKILL)   # PR_SET_PDEATHSIG
    except (OSError, AttributeError):
        pass


def kill_group(group, number):
    try:
        os.killpg(group, number)
    except (ProcessLookupError, PermissionError):
        pass


DASH = "\u2014"
NOT_CHECKED = "not checked yet"


def first_error_line(output, code=None):
    """The line of an error output that says what went wrong: the last line of a Python
    traceback, otherwise the first non-empty line."""
    lines = [one_line(line, 200) for line in (output or "").splitlines() if line.strip()]
    if any(line.startswith("Traceback") for line in lines):
        lines = lines[-1:]
    if lines:
        return lines[0]
    return f"exit status {code}" if code is not None else "no output"


def exit_words(code):
    if code < 0:
        try:
            return f"was stopped by {signal.Signals(-code).name}"
        except ValueError:
            return f"was stopped by signal {-code}"
    return f"exited with status {code}"


def last_lines(text, count):
    lines = [line for line in text.splitlines() if line.strip()]
    return "\n".join(one_line(line, 300) for line in lines[-count:])
