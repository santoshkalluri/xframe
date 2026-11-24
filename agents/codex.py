"""Codex behind the adapter interface. Everything Codex-specific is here.

Interactive turn: codex exec resume --json [--model M] ID -- PROMPT
Native terminal:  codex resume ID
Sessions: a new conversation is a thread reserved (and named) through
`codex app-server` over stdio, so the id exists before the first turn.
Usage: the app server's documented `account/rateLimits/read`, read without a turn.
Its help lists no effort option, so effort choice is reported as unsupported.
"""

import json
import os
import re
import selectors
import shlex
import subprocess
import tempfile
import time
import uuid

from agents.base import (AgentAdapter, Capabilities, Done, Error, Notice, ProtocolError, ProtocolMismatch,
                         Text, Tool, model_options, no, short_path, yes)
from textsafe import clean, one_line
import usage
from version import VERSION

UNTRUSTED = ("Codex will not run here: this folder is not trusted and is not a git repository. "
             "ctrl+t opens Codex's own terminal, where you can trust it.")


def unwrap_command(command):
    """codex shows commands as /bin/bash -lc '...'. Show what was really run."""
    if isinstance(command, list):
        command = shlex.join(command)
    match = re.match(r"^\S*/(?:ba|z|da)?sh\s+-l?c\s+(.*)$", command or "", re.S)
    if match:
        try:
            parts = shlex.split(match.group(1))
            if len(parts) == 1:
                return parts[0]
        except ValueError:
            pass
    return command or ""


def usage_from(snapshot):
    """Observations from an app-server RateLimitSnapshot (primary and secondary windows)."""
    out = []
    if not isinstance(snapshot, dict):
        return out
    reached = snapshot.get("rateLimitReachedType")
    for slot in ("primary", "secondary"):
        data = snapshot.get(slot)
        if not isinstance(data, dict):
            continue
        percent = usage.number(data.get("usedPercent"))
        if percent is None:
            continue
        out.append({"window": usage.window_name(minutes=data.get("windowDurationMins")) if data.get(
                    "windowDurationMins") else slot, "percent": percent,
                    "resets_at": usage.number(data.get("resetsAt")),
                    "status": "limited" if reached or percent >= 100 else "allowed",
                    "plan": snapshot.get("planType") if isinstance(snapshot.get("planType"), str) else None})
    return out


class AppServer:
    """A short stdio conversation with `codex app-server` (JSON-RPC lines)."""

    def __init__(self, workspace=None, timeout=20):
        self.workspace = workspace
        self.timeout = timeout

    def __enter__(self):
        self.errors = tempfile.TemporaryFile()
        self.process = subprocess.Popen(["codex", "app-server"], cwd=self.workspace or None,
                                        stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                        stderr=self.errors, bufsize=0)
        self.ready = selectors.DefaultSelector()
        self.ready.register(self.process.stdout, selectors.EVENT_READ)
        self.pending = bytearray()
        self.number = 0
        self.request("initialize", {"clientInfo": {"name": "xframe", "title": "XFRAME", "version": VERSION}})
        self.send({"method": "initialized"})
        return self

    def send(self, message):
        self.process.stdin.write(json.dumps(message).encode() + b"\n")

    def request(self, method, params):
        self.number += 1
        number = self.number
        self.send({"id": number, "method": method, "params": params})
        deadline = time.monotonic() + self.timeout
        while time.monotonic() < deadline:
            while b"\n" not in self.pending:
                if not self.ready.select(max(0, deadline - time.monotonic())):
                    raise ProtocolError(f"Codex timed out during {method}")
                chunk = os.read(self.process.stdout.fileno(), 65536)
                if not chunk:
                    self.errors.seek(0)
                    detail = self.errors.read()[-800:].decode(errors="replace").strip()
                    raise ProtocolError(f"Codex closed during {method}. {detail}")
                self.pending.extend(chunk)
            line, _, rest = self.pending.partition(b"\n")
            self.pending[:] = rest
            try:
                message = json.loads(line)
            except ValueError:
                continue
            if isinstance(message, dict) and message.get("id") == number:
                if "error" in message:
                    raise ProtocolError((message["error"] or {}).get("message", "Codex request failed"))
                return message.get("result")
        raise ProtocolError(f"Codex timed out during {method}")

    def __exit__(self, *exc):
        self.process.stdin.close()
        try:
            self.process.wait(timeout=4)
        except subprocess.TimeoutExpired:
            self.process.terminate()
            try:
                self.process.wait(timeout=2)
            except subprocess.TimeoutExpired:
                self.process.kill()
        self.ready.close()
        self.errors.close()
        self.process.stdout.close()


class Parser:
    """Codex's exec --json lines into the common events."""
    TOOL_TYPES = {"command_execution": "Shell", "file_change": "Edit",
                  "mcp_tool_call": "MCP", "web_search": "Search", "todo_list": "Plan"}
    hold = False

    def __init__(self, session_id, workspace):
        self.session_id = session_id
        self.workspace = workspace

    def feed(self, event):
        kind = event.get("type")
        if kind == "thread.started":
            if event.get("thread_id") != self.session_id:
                raise ProtocolMismatch("Codex returned a different thread ID.")
            return []
        if kind == "error":
            return [Notice(one_line(event.get("message") or "Codex reported an error", 600))]
        if kind == "turn.failed":
            error = event.get("error") or {}
            message = error.get("message") if isinstance(error, dict) else error
            return [Error(one_line(message or "The turn failed.", 600)), Done(ok=False)]
        if kind == "turn.completed":
            counts = event.get("usage") or {}
            return [Done(ok=True, tokens_in=counts.get("input_tokens") or None,
                         tokens_out=counts.get("output_tokens") or None)]
        if kind in ("item.started", "item.updated", "item.completed"):
            return self._item(event.get("item") or {}, kind == "item.completed")
        return []

    def _item(self, item, completed):
        kind = item.get("type")
        if kind == "agent_message":
            return [Text(clean(item.get("text", "")))] if completed else []
        if kind == "error":   # Codex reports its own configuration warnings as error items
            return [Notice(one_line(item.get("message", ""), 600), "config")] if completed else []
        if kind not in self.TOOL_TYPES:
            return []
        status = item.get("status")
        if kind == "command_execution":
            summary = one_line(unwrap_command(item.get("command")), 400)
            code = item.get("exit_code")
            failed = status == "failed" or (code not in (None, 0))
        elif kind == "file_change":
            changes = item.get("changes") or []
            summary = one_line(", ".join(short_path(c.get("path", ""), self.workspace)
                                         for c in changes if isinstance(c, dict)), 400)
            failed = status == "failed"
        elif kind == "mcp_tool_call":
            summary = one_line(f"{item.get('server', '')}.{item.get('tool', '')}".strip("."), 200)
            failed = status == "failed" or bool(item.get("error"))
        elif kind == "web_search":
            summary = one_line(item.get("query", ""), 400)
            failed = status == "failed"
        else:
            items = item.get("items") or []
            summary = f"{len(items)} steps"
            failed = False
        if not completed and status in (None, "in_progress"):
            state = "running"
        else:
            state = "error" if failed else "ok"
        output = item.get("aggregated_output") or ""
        if kind == "mcp_tool_call" and item.get("error"):
            error = item["error"]
            output = error.get("message", "") if isinstance(error, dict) else str(error)
        return [Tool(item.get("id", ""), self.TOOL_TYPES[kind], summary, state, clean(output))]


class Codex(AgentAdapter):
    id = "codex"
    name = "Codex"
    executable = "codex"

    def probe(self, path):
        def output(*args):
            return subprocess.check_output([path, *args], stderr=subprocess.STDOUT,
                                           stdin=subprocess.DEVNULL, text=True, timeout=8)
        version = output("--version").strip().splitlines()[-1]
        help_text = output("--help")
        sessions = "resume" in help_text and "app-server" in help_text
        try:
            turn_help = output("exec", "resume", "--help")
        except subprocess.SubprocessError:
            turn_help = ""
        return {"version": version.removeprefix("codex-cli ").strip(), "sessions": sessions,
                "stream": sessions and "--json" in turn_help, **model_options(turn_help)}

    def report(self, facts):
        return Capabilities(
            self.id, self.name, yes(), facts.get("version", ""),
            sessions=yes() if facts.get("sessions") else no("its --help lists no resume/app-server"),
            interactive=yes() if facts.get("stream") else no("`codex exec resume --help` lists no --json"),
            native=yes() if facts.get("sessions") else no("it cannot resume a session by id"),
            model=yes() if facts.get("model_flag") else no("`codex exec resume --help` lists no --model"),
            effort=no("`codex exec resume --help` lists no effort option"),
            usage=yes(),        # read from its app server, without a turn
            interrupt=yes(),
            model_aliases=tuple(facts.get("model_aliases") or ()))

    def start_session(self, workspace, title):
        """Reserve and name a thread through the app server, so the id exists before any turn."""
        with AppServer(workspace) as server:
            thread = server.request("thread/start", {"cwd": workspace})["thread"]["id"]
            native_id = str(uuid.UUID(thread))
            server.request("thread/name/set", {"threadId": native_id, "name": title})
            return native_id

    def turn_argv(self, native_id, fresh, prompt, model=None, effort=None):
        argv = [self.executable, "exec", "resume", "--json"]
        if model:
            argv += ["--model", model]
        return [*argv, native_id, "--", prompt]

    def parser(self, native_id, workspace):
        return Parser(native_id, workspace)

    def refusal(self, code, stderr):
        return UNTRUSTED if "Not inside a trusted directory" in stderr else None

    def read_usage(self, workspace=None):
        """account/rateLimits/read. Returns observations, or [] when the app server says nothing usable."""
        try:
            with AppServer(workspace, timeout=15) as server:
                result = server.request("account/rateLimits/read", None)
        except (ProtocolError, OSError, ValueError, subprocess.SubprocessError):
            return []
        return usage_from(result.get("rateLimits")) if isinstance(result, dict) else []

    def open_native(self, native_id, fresh):
        return [self.executable, "resume", native_id]
