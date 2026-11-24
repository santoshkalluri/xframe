"""Codex behind the adapter interface. Everything Codex-specific is here.

Everything goes through `codex app-server` (its documented JSON-RPC protocol over stdio;
`codex app-server generate-json-schema` prints it):
  sessions  thread/start + thread/name/set reserve a thread before the first turn;
  turns     thread/resume + turn/start, streamed as item/agentMessage/delta, item/started,
            item/completed, thread/tokenUsage/updated, account/rateLimits/updated and
            turn/completed; Esc sends turn/interrupt;
  facts     account/read (login), model/list (models and their efforts), config/read
            (configured model and effort), account/rateLimits/read (usage).
Fallback when the app server cannot run a turn: codex exec resume --json [-m M]
[-c model_reasoning_effort=E] ID -- PROMPT (no streamed text: one message at the end).
Native terminal: codex resume [-m M] [-c model_reasoning_effort=E] ID.
"""

import json
import os
import re
import selectors
import shlex
import signal
import subprocess
import tempfile
import time
import uuid

import asyncio
from pathlib import Path

from agents.base import (LINE_LIMIT, AgentAdapter, Capabilities, Done, Error, Exit, Model, Notice,
                         ProtocolError, ProtocolMismatch, Text, TextDelta, Tool, Turn, Usage, die_with_parent,
                         first_error_line, model_options, no, short_path, yes)
from textsafe import clean, one_line
import usage
from version import VERSION

_EFFORT_ORDER = ["none", "minimal", "low", "medium", "high", "xhigh", "max", "ultra"]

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


def tool_from_item(item, workspace, completed):
    """A Tool event from an app-server ThreadItem (camelCase fields), or None for other items."""
    kind = item.get("type")
    status = item.get("status")
    if kind == "commandExecution":
        name, summary = "Shell", one_line(unwrap_command(item.get("command")), 400)
        failed = status in ("failed", "declined") or item.get("exitCode") not in (None, 0)
        output = item.get("aggregatedOutput") or ""
    elif kind == "fileChange":
        changes = item.get("changes") or []
        name = "Edit"
        summary = one_line(", ".join(short_path(c.get("path", ""), workspace)
                                     for c in changes if isinstance(c, dict)), 400)
        failed, output = status in ("failed", "declined"), ""
    elif kind == "mcpToolCall":
        name = "MCP"
        summary = one_line(f"{item.get('server', '')}.{item.get('tool', '')}".strip("."), 200)
        error = item.get("error")
        failed = status == "failed" or bool(error)
        output = (error.get("message", "") if isinstance(error, dict) else str(error or ""))
    elif kind == "webSearch":
        name, summary, failed, output = "Search", one_line(item.get("query", ""), 400), False, ""
    else:
        return None
    if not completed and status in (None, "inProgress"):
        state = "running"
    else:
        state = "error" if failed else "ok"
    return Tool(item.get("id", ""), name, summary, state, clean(output))


class AppServerTurn(Turn):
    """A Codex turn over `codex app-server`: streamed text and tool events, real interrupt.

    Falls back to `codex exec resume --json` (one message at the end) when the app
    server cannot start the turn."""
    via = "app-server"

    def interrupt(self):
        """Ask the app server first (turn/interrupt); the process group is killed after."""
        if self.via != "app-server":
            return super().interrupt()
        self.interrupted = True
        self._stop.set()

    async def _attempt(self, started, tools):
        try:
            async for event in self._app_server(started, tools):
                yield event
            self.adapter.turns_via = type(self.adapter).turns_via
        except _Fallback as reason:
            self.via = "exec --json"
            self.adapter.turns_via = f"codex exec --json (last turn: app-server unavailable, {reason})"
            yield Notice(f"Streaming is unavailable ({reason}); this turn runs through codex exec.", "info")
            async for event in super()._attempt(started, tools):
                yield event

    async def _app_server(self, started, tools):
        name = self.adapter.name
        try:
            self.process = await asyncio.create_subprocess_exec(
                self.adapter.executable, "app-server", cwd=self.workspace,
                stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE,
                start_new_session=True, limit=LINE_LIMIT, preexec_fn=die_with_parent)
        except OSError as exc:
            raise _Fallback(f"cannot start the app server: {exc.strerror or exc}")
        stderr = bytearray()
        stderr_task = asyncio.create_task(self._drain(self.process.stderr, stderr))
        rpc = _Rpc(self.process)
        turn_id = None
        done = None
        tokens_in = tokens_out = 0
        unreadable = 0
        replied = set()
        try:
            try:
                await rpc.call("initialize", {"clientInfo": {"name": "xframe", "title": "XFRAME",
                                                             "version": VERSION}})
                rpc.notify("initialized")
                resumed = await rpc.call("thread/resume", {
                    "threadId": self.session_id, "cwd": self.workspace, "approvalPolicy": "never",
                    **({"model": self.model} if self.model else {})})
            except _RpcError as exc:
                raise _Fallback(str(exc))
            # What this turn really uses: your choice when made (turn/start overrides the
            # thread's settings), else what the thread reports.
            model = self.model or resumed.get("model")
            effort = self.effort or resumed.get("reasoningEffort")
            if model:
                yield Model(one_line(model + (f" · {effort}" if effort else ""), 80))
            params = {"threadId": self.session_id, "input": [{"type": "text", "text": self.prompt}],
                      "approvalPolicy": "never"}
            if self.model:
                params["model"] = self.model
            if self.effort:
                params["effort"] = self.effort
            try:
                turn_id = ((await rpc.call("turn/start", params)).get("turn") or {}).get("id")
            except _RpcError as exc:
                yield Error(f"{name} did not start the turn: {exc}")
                yield Exit(None, time.monotonic() - started, tools=len(tools))
                return
            interrupt_sent = False
            while True:
                if self.interrupted and not interrupt_sent and turn_id:
                    interrupt_sent = True
                    rpc.send({"id": "interrupt", "method": "turn/interrupt",
                              "params": {"threadId": self.session_id, "turnId": turn_id}})
                    deadline = time.monotonic() + 1.5
                message = await rpc.next(None if interrupt_sent else self._stop,
                                         None if not interrupt_sent else max(0.05, deadline - time.monotonic()))
                if message is None:
                    if interrupt_sent:
                        break        # no turn/completed in time: the group kill below finishes it
                    continue
                if "_unreadable" in message:
                    unreadable += 1
                    continue
                method = message.get("method")
                params = message.get("params") or {}
                if "id" in message and method:            # a request from the server (approval, input)
                    rpc.send({"id": message["id"], "error": {"code": -32000, "message":
                              "XFRAME cannot answer this in an interactive turn; open the native terminal"}})
                    if method not in replied:
                        replied.add(method)
                        yield Notice(f"{name} asked for approval ({method}); interactive turns cannot "
                                     "answer. ctrl+t opens its terminal, where it can.")
                    continue
                if params.get("turnId") not in (None, turn_id) or params.get("threadId") not in (
                        None, self.session_id):
                    continue
                if method == "item/agentMessage/delta":
                    yield TextDelta(clean(params.get("delta", "")))
                elif method in ("item/started", "item/completed"):
                    item = params.get("item") or {}
                    if item.get("type") == "agentMessage" and method == "item/completed":
                        yield Text(clean(item.get("text", "")))
                    else:
                        tool = tool_from_item(item, self.workspace, method == "item/completed")
                        if tool:
                            tools.add(tool.id)
                            yield tool
                elif method == "thread/tokenUsage/updated":
                    last = (params.get("tokenUsage") or {}).get("last") or {}
                    tokens_in += last.get("inputTokens") or 0
                    tokens_out += last.get("outputTokens") or 0
                elif method == "account/rateLimits/updated":
                    observations = usage_from(params.get("rateLimits"))
                    if observations:
                        yield Usage(observations)
                elif method == "error":
                    error = params.get("error") or {}
                    text = one_line(error.get("message") or "Codex reported an error", 600)
                    yield Notice(text) if params.get("willRetry") else Error(text)
                elif method in ("configWarning", "warning", "deprecationNotice"):
                    text = params.get("message") or params.get("summary") or json.dumps(params)[:300]
                    yield Notice(one_line(text, 600), "config")
                elif method == "turn/completed":
                    turn = params.get("turn") or {}
                    status = turn.get("status")
                    error = turn.get("error") or {}
                    if status == "failed":
                        yield Error(one_line(error.get("message") or "The turn failed.", 600))
                    seconds = turn.get("durationMs")
                    done = Done(ok=status == "completed",
                                seconds=seconds / 1000 if isinstance(seconds, (int, float)) else None,
                                tokens_in=tokens_in or None, tokens_out=tokens_out or None)
                    if status == "interrupted":
                        self.interrupted = True
                    else:
                        yield done
                    break
        finally:
            rpc.close()
            if self.interrupted:
                self._signal(signal.SIGTERM)      # whatever the turn had started goes too
        code = await self._wait()
        stderr_task.cancel()
        try:
            await stderr_task
        except asyncio.CancelledError:
            pass
        seconds = time.monotonic() - started
        if self.interrupted:
            yield Exit(code, seconds, interrupted=True, tools=len(tools))
            return
        if done is None:
            tail = clean(stderr.decode("utf-8", "replace")).strip()
            yield Error(f"{name} stopped before finishing the turn",
                        detail=first_error_line(tail.splitlines()[-1] if tail else "", code))
        elif unreadable:
            yield Notice(f"Ignored {unreadable} unreadable line{'s' if unreadable > 1 else ''} from {name}",
                         level="info")
        yield Exit(0 if done is not None else code, seconds, tools=len(tools))


def _collect(task):
    """Read a background task's outcome so a late error is never reported as unretrieved."""
    if not task.cancelled():
        task.exception()


class _Fallback(Exception):
    pass


class _RpcError(Exception):
    pass


class _Rpc:
    """JSON-RPC lines over an asyncio subprocess's stdin/stdout."""

    def __init__(self, process):
        self.process = process
        self.number = 0
        self.pending = []      # notifications read while waiting for a response

    def send(self, message):
        try:
            self.process.stdin.write(json.dumps(message).encode() + b"\n")
        except (BrokenPipeError, ConnectionResetError, RuntimeError):
            pass

    def notify(self, method, params=None):
        self.send({"method": method, **({"params": params} if params is not None else {})})

    async def _line(self, timeout=None):
        try:
            line = await asyncio.wait_for(self.process.stdout.readline(), timeout)
        except asyncio.TimeoutError:
            return None
        if not line:
            raise _RpcError("the app server closed")
        try:
            message = json.loads(line)
        except ValueError:
            return {"_unreadable": line[:300].decode("utf-8", "replace")}
        return message if isinstance(message, dict) else {"_unreadable": str(message)[:300]}

    async def call(self, method, params, timeout=30):
        self.number += 1
        number = self.number
        self.send({"id": number, "method": method, "params": params})
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            message = await self._line(max(0.05, deadline - time.monotonic()))
            if message is None:
                break
            if message.get("id") == number and "method" not in message:
                if "error" in message:
                    raise _RpcError((message["error"] or {}).get("message", f"{method} failed"))
                return message.get("result") or {}
            if message and "_unreadable" not in message:
                self.pending.append(message)
        raise _RpcError(f"no answer to {method}")

    async def next(self, stop, timeout=None):
        """The next server message, or None when stop is set or the timeout passes."""
        if self.pending:
            return self.pending.pop(0)
        reader = asyncio.ensure_future(self._line(timeout))
        reader.add_done_callback(_collect)
        waiting = {reader}
        stopper = None
        if stop is not None:
            stopper = asyncio.ensure_future(stop.wait())
            waiting.add(stopper)
        done, _ = await asyncio.wait(waiting, return_when=asyncio.FIRST_COMPLETED)
        if stopper is not None:
            stopper.cancel()
        if reader in done:
            try:
                return reader.result()
            except _RpcError:
                return {"method": "turn/completed", "params": {"turn": {"status": "failed",
                        "error": {"message": "the app server closed before the turn finished"}}}}
        reader.cancel()
        return None

    def close(self):
        try:
            self.process.stdin.close()
        except (RuntimeError, OSError):
            pass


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

    def effort_levels_for(self, model, caps):
        """model/list says which efforts each model supports; an unknown name gets them all."""
        info = self.__dict__.get("_server_info") or {}
        wanted = model or info.get("configured_model")
        for entry in info.get("models") or []:
            if entry["id"] == wanted and entry["efforts"]:
                return entry["efforts"]
        return caps.effort_levels

    def report(self, facts):
        info = self.__dict__.get("_server_info") or {}
        models = info.get("models") or []
        # Every effort some model supports; effort_levels_for() narrows it to the chosen model.
        efforts = sorted({e for m in models for e in m["efforts"]},
                         key=lambda e: _EFFORT_ORDER.index(e) if e in _EFFORT_ORDER else len(_EFFORT_ORDER))
        return Capabilities(
            self.id, self.name, yes(), facts.get("version", ""),
            sessions=yes() if facts.get("sessions") else no("its --help lists no resume/app-server"),
            interactive=yes() if facts.get("sessions") else no("its --help lists no app-server"),
            native=yes() if facts.get("sessions") else no("it cannot resume a session by id"),
            model=yes() if models or facts.get("model_flag") else no("it lists no models"),
            effort=(yes() if efforts else no("its app server reported no reasoning efforts (model/list)")),
            usage=yes(),        # read from its app server, without a turn
            interrupt=yes(),
            model_aliases=tuple(m["id"] for m in models),
            effort_levels=tuple(efforts))

    def check(self, workspace=None):
        """Probe, then one app-server conversation: login, models with their efforts, config."""
        facts = self.probe_now()
        if facts.get("error"):
            self._checked = True
            return facts
        info = {}
        try:
            with AppServer(workspace, timeout=15) as server:
                account = server.request("account/read", {})
                info["account"] = account
                models = server.request("model/list", {}) or {}
                info["models"] = [
                    {"id": m.get("id") or m.get("model"), "default": bool(m.get("isDefault")),
                     "efforts": [e.get("reasoningEffort") if isinstance(e, dict) else e
                                 for e in m.get("supportedReasoningEfforts") or []]}
                    for m in models.get("data") or [] if isinstance(m, dict) and (m.get("id") or m.get("model"))]
                config = (server.request("config/read", {"cwd": workspace} if workspace else {}) or {})
                config = config.get("config") or {}
                info["configured_model"] = config.get("model") or ""
                info["configured_effort"] = config.get("model_reasoning_effort") or ""
        except (ProtocolError, OSError, ValueError, subprocess.SubprocessError, KeyError, TypeError):
            pass
        self._server_info = info
        self._account = self._account_from(info.get("account")) if "account" in info else None
        self._checked = True
        return facts

    def account(self, workspace=None):
        """account/read: no account means not logged in. No turn is spent."""
        try:
            with AppServer(workspace, timeout=15) as server:
                return self._account_from(server.request("account/read", {}))
        except (ProtocolError, OSError, ValueError, subprocess.SubprocessError):
            return None

    @staticmethod
    def _account_from(result):
        if not isinstance(result, dict) or "account" not in result:
            return None
        account = result.get("account")
        if not account:
            return {"logged_in": False, "method": "", "plan": "", "billed": None}
        kind = str(account.get("type") or "")
        return {"logged_in": True, "method": kind, "plan": str(account.get("planType") or ""),
                "billed": True if kind.lower() == "apikey" else (False if kind == "chatgpt" else None)}

    def current_model(self, db):
        model, effort, source = super().current_model(db)
        info = self.__dict__.get("_server_info") or {}
        if not model and info.get("configured_model"):
            return info["configured_model"], effort or info.get("configured_effort", ""), \
                "your choice" if effort else "config"
        if model and not effort and info.get("configured_effort"):
            return model, info["configured_effort"], "your choice"
        return model, effort, source

    native_commands = frozenset({"/login", "/logout", "/status", "/approvals", "/permissions", "/mcp",
                                 "/init", "/compact", "/diff", "/mention", "/review", "/undo", "/quit",
                                 "/feedback", "/personality", "/statusline", "/experimental"})
    turns_via = "app-server (streamed)"
    models_from = "model/list"

    def session_progress(self, native_id):
        # Resuming appends settings records even when nothing is sent (seen with the real
        # codex 0.167.0: thread_settings_applied); a turn always adds a turn_context.
        return self._count_lines(native_id, b'"type":"turn_context"')

    def _home(self):
        return Path(os.environ.get("CODEX_HOME") or Path.home() / ".codex")

    def trusted(self, path):
        """Codex records trust as [projects."<folder>"] trust_level = "trusted" in config.toml
        (read only, never written)."""
        import tomllib
        try:
            with open(self._home() / "config.toml", "rb") as handle:
                projects = tomllib.load(handle).get("projects") or {}
        except FileNotFoundError:
            return False
        except (OSError, ValueError):
            return None
        # Codex trusts the folder itself or the root of the git repository it is in, not
        # any parent: a plain folder under a trusted /tmp is refused by `codex exec`.
        folder = Path(path).resolve()
        candidates = [folder]
        for parent in (folder, *folder.parents):
            if (parent / ".git").exists():
                candidates.append(parent)
                break
        for candidate in candidates:
            entry = projects.get(str(candidate))
            if isinstance(entry, dict) and entry.get("trust_level") == "trusted":
                return True
        return False

    def project_files(self, path):
        root = Path(path)
        return [(relative, what) for relative, what in
                (("AGENTS.md", "instructions"), ("AGENTS.override.md", "instructions (override)"),
                 (".codex/config.toml", "project config"), (".codex", "project Codex folder"))
                if (root / relative).exists()]

    session_record_supported = True

    def session_record(self, native_id):
        sessions_dir = self._home() / "sessions"
        try:
            return next(sessions_dir.rglob(f"rollout-*{uuid.UUID(native_id)}.jsonl"), None)
        except (OSError, ValueError):
            return None

    def start_session(self, workspace, title):
        """Reserve and name a thread through the app server, so the id exists before any turn."""
        with AppServer(workspace) as server:
            thread = server.request("thread/start", {"cwd": workspace})["thread"]["id"]
            native_id = str(uuid.UUID(thread))
            server.request("thread/name/set", {"threadId": native_id, "name": title})
            return native_id

    def send_message(self, native_id, fresh, prompt, workspace, lock_fds=(), model=None, effort=None):
        return AppServerTurn(self, native_id, fresh, prompt, workspace, lock_fds, model, effort)

    def turn_argv(self, native_id, fresh, prompt, model=None, effort=None):
        """The exec fallback."""
        argv = [self.executable, "exec", "resume", "--json"]
        if model:
            argv += ["--model", model]
        if effort:
            argv += ["-c", f"model_reasoning_effort={effort}"]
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

    def open_native(self, native_id, fresh, model=None, effort=None):
        argv = [self.executable, "resume"]
        if model:
            argv += ["-m", model]
        if effort:
            argv += ["-c", f"model_reasoning_effort={effort}"]
        return [*argv, native_id]
