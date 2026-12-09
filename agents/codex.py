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

import private_files
import json
import os
import re
import selectors
import shlex
import signal
import subprocess
import time
import uuid

import asyncio
from decimal import Decimal
from pathlib import Path

from agents.base import (LINE_LIMIT, AgentAdapter, Capabilities, Compacted, Compacting, Done, Error, Exit, Hook, Model, Notice,
                         ProtocolError, ProtocolMismatch, Text, TextDelta, Tool, Turn, Usage, Context, die_with_parent,
                         closed_names, event_label, first_error_line, kept, mcp_metadata, model_options, neutral_folder, no, short_path,
                         token_counts, token_total, tool_path, tool_reads, valid_token_count, yes)
from textsafe import clean, one_line
import redact
import trust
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


def file_paths(changes, workspace):
    """Codex reports apply_patch as a file-change item, with a path and kind per change."""
    kinds = {"add": "new", "update": "changed", "modify": "changed", "delete": "removed"}
    paths = []
    for change in changes:
        if not isinstance(change, dict) or not (path := tool_path(change.get("path"), workspace)):
            continue
        kind = change.get("kind")
        if isinstance(kind, dict):
            if moved := tool_path(kind.get("movePath") or kind.get("move_path"), workspace):
                paths.extend(((path, "removed"), (moved, "new")))
                continue
            kind = kind.get("type")
        paths.append((path, kinds.get(kind, "written") if isinstance(kind, str) else "written"))
    return tuple(paths)


def credits_from(credits):
    """The plan credits line's value, or an empty string when the server reports none."""
    if not isinstance(credits, dict):
        return ""
    if credits.get("unlimited") is True:
        return "unlimited"
    raw = credits.get("balance")
    if credits.get("hasCredits") is not True or not isinstance(raw, str):
        return ""
    raw = raw.strip()
    if not re.fullmatch(r"[0-9]+(?:\.[0-9]+)?", raw):
        return ""
    whole, _, fractional = format(Decimal(raw), ",f").partition(".")
    fractional = fractional.rstrip("0")
    return f"{whole}.{fractional}" if fractional else whole


def usage_from(snapshot, *, complete=False, include_credits=True):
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
    if (include_credits and snapshot.get("limitId") in (None, "codex")
            and ("credits" in snapshot or (complete and out))):
        return usage.Observations(out, credits_from(snapshot.get("credits")))
    return out


class AppServer:
    """A short stdio conversation with `codex app-server` (JSON-RPC lines). It always runs in
    the neutral folder (never in or below `near`, the folder in use): what it reads about a
    folder comes only from a request that names that folder (config/read, thread/start).
    Measured with codex 0.167.0: config/read and thread/start follow their `cwd` parameter,
    not the process's own folder."""

    def __init__(self, near=None, timeout=20, adapter=None):
        self.adapter = adapter
        self.near = near
        self.timeout = timeout

    def __enter__(self):
        self.errors = private_files.temporary_file()
        self.process = self.ready = self.report = None
        try:
            import agents
            command = (self.adapter or agents.get("codex")).server_command()
            argv, self.report = kept(command, die=False)   # it may start on any thread
            self.process = subprocess.Popen(argv, cwd=neutral_folder(self.near),
                                            env=self.adapter.process_env() if self.adapter else None,
                                            stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                            stderr=self.errors, bufsize=0)
            self.ready = selectors.DefaultSelector()
            self.ready.register(self.process.stdout, selectors.EVENT_READ)
            self.pending = bytearray()
            self.number = 0
            self.request("initialize", {"clientInfo": {"name": "xframe", "title": "XFRAME", "version": VERSION}})
            self.send({"method": "initialized"})
        except BaseException:
            self.__exit__()                  # a start that failed leaves no process and no open file
            raise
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
                    detail = self.errors.read().decode(errors="replace").strip()
                    if self.adapter:
                        detail = self.adapter.clean_output(detail)
                    detail = detail[-800:]
                    raise ProtocolError(f"Codex closed during {method}. {detail}")
                self.pending.extend(chunk)
            line, _, rest = self.pending.partition(b"\n")
            self.pending[:] = rest
            try:
                message = json.loads(line)
            except ValueError:
                continue
            if isinstance(message, dict) and message.get("id") == number:
                if self.adapter:
                    message = self.adapter.clean_output(message)
                if "error" in message:
                    raise ProtocolError((message["error"] or {}).get("message", "Codex request failed"))
                return message.get("result")
        raise ProtocolError(f"Codex timed out during {method}")

    def __exit__(self, *exc):
        process = self.process
        if process is not None:
            try:
                process.stdin.close()
            except OSError:
                pass
            try:
                process.wait(timeout=4)
            except subprocess.TimeoutExpired:
                process.terminate()
                try:
                    process.wait(timeout=2)
                except subprocess.TimeoutExpired:
                    process.kill()
                    process.wait()
            process.stdout.close()
            if self.report:
                closed_names(self.report)    # what it left was closed; nobody waits on a line here
        if self.ready is not None:
            self.ready.close()
        self.errors.close()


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
            tokens_in, tokens_out = token_counts(event.get("usage"), ("input_tokens",), "output_tokens")
            return [Done(ok=True, tokens_in=tokens_in, tokens_out=tokens_out)]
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
        code, command, cwd, paths, reads = None, None, None, (), ()
        mcp = None
        if kind == "command_execution":
            command = unwrap_command(item.get("command"))
            summary = one_line(redact.command(command), 400)
            cwd = tool_path(item.get("cwd"), self.workspace)
            code = item.get("exit_code")
            failed = status == "failed" or (code not in (None, 0))
        elif kind == "file_change":
            changes = item.get("changes") or []
            paths = file_paths(changes, self.workspace)
            summary = one_line(", ".join(short_path(c.get("path", ""), self.workspace)
                                         for c in changes if isinstance(c, dict)), 400)
            failed = status == "failed"
        elif kind == "mcp_tool_call":
            mcp = mcp_metadata(item.get("server"), item.get("tool"), item.get("arguments"))
            summary = ".".join(part for part in (mcp["server"], mcp["tool"]) if part)
            failed = status == "failed" or bool(item.get("error"))
            reads = tool_reads(item.get("tool"), item.get("arguments"), self.workspace)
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
        output = "" if mcp else item.get("aggregated_output") or ""
        return [Tool(item.get("id", ""), self.TOOL_TYPES[kind], summary, state, clean(output),
                     exit_code=code if type(code) is int else None, cwd=cwd, command=command,
                     file_paths=paths, read_paths=reads, mcp=mcp,
                     output_seen=isinstance(item.get("aggregated_output"), str))]


def _seconds(milliseconds):
    return milliseconds / 1000 if type(milliseconds) is int and 0 <= milliseconds < 10**16 else None


def tool_from_item(item, workspace, completed):
    """A Tool event from an app-server ThreadItem (camelCase fields), or None for other items."""
    kind = item.get("type")
    status = item.get("status")
    timing = {}
    mcp = None
    command, cwd, paths, reads = None, None, (), ()
    if kind == "commandExecution":
        command = unwrap_command(item.get("command"))
        name, summary = "Shell", one_line(redact.command(command), 400)
        cwd = tool_path(item.get("cwd"), workspace)
        failed = status in ("failed", "declined") or item.get("exitCode") not in (None, 0)
        output = item.get("aggregatedOutput") or ""
        code = item.get("exitCode")
        timing = {"exit_code": code if type(code) is int else None,
                  "started": _seconds(item.get("startedAtMs")), "ended": _seconds(item.get("completedAtMs")),
                  "duration": _seconds(item.get("durationMs"))}
    elif kind == "fileChange":
        changes = item.get("changes") or []
        paths = file_paths(changes, workspace)
        name = "Edit"
        summary = one_line(", ".join(short_path(c.get("path", ""), workspace)
                                     for c in changes if isinstance(c, dict)), 400)
        failed, output = status in ("failed", "declined"), ""
    elif kind == "mcpToolCall":
        name = "MCP"
        mcp = mcp_metadata(item.get("server"), item.get("tool"), item.get("arguments"))
        summary = ".".join(part for part in (mcp["server"], mcp["tool"]) if part)
        error = item.get("error")
        failed = status == "failed" or bool(error)
        reads = tool_reads(item.get("tool"), item.get("arguments"), workspace)
        output = ""
        timing = {"duration": _seconds(item.get("durationMs")), "started": _seconds(item.get("startedAtMs")),
                  "ended": _seconds(item.get("completedAtMs"))}
    elif kind == "webSearch":
        name, summary, failed, output = "Search", one_line(item.get("query", ""), 400), False, ""
    else:
        return None
    if not completed and status in (None, "inProgress"):
        state = "running"
    elif status == "declined":
        state = "denied"            # not approved (by the user's policy or by XFRAME declining)
    else:
        state = "error" if failed else "ok"
    return Tool(item.get("id", ""), name, summary, state, clean(output),
                cwd=cwd, command=command, file_paths=paths, read_paths=reads, mcp=mcp,
                output_seen=isinstance(item.get("aggregatedOutput"), str), **timing)


def hook_from_run(run, *, started=False):
    """An app-server hook run has its own id but no tool id or name."""
    if not isinstance(run, dict):
        return None
    hook_id, event, status = run.get("id"), event_label(run.get("eventName")), run.get("status")
    if not isinstance(hook_id, str) or not hook_id or not event:
        return None
    label = event[0].upper() + event[1:]
    if started:
        return Hook(label, "", None, event_label(run.get("statusMessage"), None), id=hook_id) if status == "running" else None
    if status not in ("completed", "blocked", "failed", "stopped"):
        return None
    entries = run.get("entries")
    message = event_label(run.get("statusMessage"), None)
    for entry in entries if isinstance(entries, list) else ():
        if not isinstance(entry, dict) or not isinstance(entry.get("text"), str) or not entry["text"].strip():
            continue
        if entry.get("kind") in ("error", "warning", "feedback", "stop"):
            message = event_label(entry["text"], None)
            break
        if not message and entry.get("kind") == "context" and event == "userPromptSubmit" and status == "completed":
            message = "Added context to the prompt."
    return Hook(label, "", status in ("blocked", "stopped"), message, id=hook_id)


class AppServerTurn(Turn):
    """A Codex turn over `codex app-server`: streamed text and tool events, real interrupt.

    Falls back to `codex exec resume --json` (one message at the end) when the app
    server cannot start the turn."""
    via = "app-server"
    reports_plan_credits = True

    _rpc = None            # the running app server's line, once its turn has started
    _turn_id = None

    def turn_options(self):
        return {}

    def observe_item(self, method, params):
        pass

    async def answer_server_request(self, method, params):
        return _answer_request(self.adapter.name, method, params)

    def can_fallback(self):
        return True

    async def steer(self, text):
        """turn/steer on the running turn (measured, codex 0.167.0: answered with its turn id, then
        the text comes back as a userMessage item: the moment Codex has it). False with
        self.steer_refusal when it is refused, or not on the app server (codex exec)."""
        self.steer_refusal = ""
        rpc, turn_id = self._rpc, self._turn_id
        if self.via != "app-server" or rpc is None or not turn_id or self.interrupted:
            return False
        self._steers = getattr(self, "_steers", 0) + 1
        number = f"steer-{self._steers}"
        answer = asyncio.get_running_loop().create_future()
        self._steer_answers = {**getattr(self, "_steer_answers", {}), number: answer}
        self.steered.append(text)                # before the answer: its userMessage may come first
        rpc.send({"id": number, "method": "turn/steer", "params": {
            "threadId": self.session_id, "expectedTurnId": turn_id, "input": [{"type": "text", "text": text}]}})
        try:
            reply = await asyncio.wait_for(answer, 10)
        except asyncio.TimeoutError:
            reply = {"error": {"message": "no answer to turn/steer"}}
        finally:
            self._steer_answers.pop(number, None)
        if "error" in reply:
            self.steer_refusal = one_line((reply["error"] or {}).get("message") or "turn/steer failed", 200)
            if text in self.steered:
                self.steered.remove(text)
            return False
        return True

    def finish_steering(self):
        for answer in getattr(self, "_steer_answers", {}).values():
            if not answer.done():
                answer.set_result({"error": {"message": "turn ended before answering turn/steer"}})

    def interrupt(self):
        """Ask the app server first (turn/interrupt); the process group is killed after."""
        if self.via != "app-server":
            return super().interrupt()
        self.interrupted = True
        self._stop.set()

    async def _attempt(self, started, tools):
        if self.interrupted:            # stopped before the app server existed: nothing starts
            yield Exit(None, time.monotonic() - started, interrupted=True)
            return
        try:
            async for event in self._app_server(started, tools):
                yield event
            self.adapter.turns_via = type(self.adapter).turns_via
        except _Fallback as reason:
            if not self.can_fallback():
                yield Error(f"{self.adapter.name} could not start an approval-capable turn: {reason}")
                yield Exit(None, time.monotonic() - started, tools=len(tools))
                return
            self.via = "exec --json"
            self.adapter.turns_via = f"codex exec --json (last turn: app-server unavailable, {reason})"
            yield Notice("Codex is using its fallback mode for this try.", "info")
            async for event in super()._attempt(started, tools):
                yield event

    async def _app_server(self, started, tools):
        name = self.adapter.name
        try:
            binary, *args = self.adapter.server_command()
            argv, report = kept([binary, *self.launch_options, *args])
            self.reports.append(report)
            self.process = await asyncio.create_subprocess_exec(
                *argv, cwd=self.workspace, env=self.adapter.process_env(),
                stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE,
                start_new_session=True, limit=LINE_LIMIT, preexec_fn=die_with_parent)
        except (OSError, ProtocolError) as exc:
            raise _Fallback(self.adapter.clean_output(f"cannot start the app server: {exc}")) from None
        stderr = bytearray()
        stderr_task = asyncio.create_task(self._drain(self.process.stderr, stderr))
        rpc = _Rpc(self.process, self.adapter)
        turn_id = None
        done = None
        tokens_in = tokens_out = None
        thread_start = None
        unreadable = 0
        replied = set()
        open_text = {}                       # agentMessage id: its text so far, until it completes
        compacting = set()
        compacted = set()
        started_hooks = set()
        completed_hooks = set()
        try:
            try:
                # The stop flag is checked before every step: Esc before turn/start means
                # Codex never gets the message.
                if self.interrupted:
                    raise _Stopped()
                await rpc.call("initialize", {"clientInfo": {"name": "xframe", "title": "XFRAME",
                                                             "version": VERSION}})
                rpc.notify("initialized")
                if self.interrupted:
                    raise _Stopped()
                # No approval policy or sandbox is sent: the user's own Codex config applies.
                # excludeTurns: the turn does not need the history sent back (and the app
                # server warns that full-history hydration is deprecated).
                resumed = await rpc.call("thread/resume", {
                    "threadId": self.session_id, "cwd": self.workspace, "excludeTurns": True,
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
                      **self.turn_options()}
            if self.model:
                params["model"] = self.model
            if self.effort:
                params["effort"] = self.effort
            if self.interrupted:
                raise _Stopped()
            try:
                self.sent_at_ns = time.time_ns()
                self.sent = True             # an interrupt now checks the agent’s own record
                turn_id = ((await rpc.call("turn/start", params)).get("turn") or {}).get("id")
                self.checkpoint = turn_id
                self.notify_delivery()
                self._rpc, self._turn_id = rpc, turn_id      # steer() may add a message now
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
                # The keeper has its own fixed stop timer for a token stop. Read what is
                # reported until it ends the process, regardless of how busy the stream is.
                timeout = None
                if interrupt_sent and not self.token_stop_requested:
                    timeout = deadline - time.monotonic()
                    if timeout <= 0:
                        break        # even a busy stream cannot extend this wait
                message = await rpc.next(None if interrupt_sent else self._stop, timeout)
                if message is None:
                    if interrupt_sent:
                        break        # no turn/completed in time: the group kill below finishes it
                    continue
                if "_unreadable" in message:
                    unreadable += 1
                    continue
                method = message.get("method")
                params = message.get("params") or {}
                if not isinstance(params, dict):
                    continue
                waiting = getattr(self, "_steer_answers", {}).get(message.get("id")) if not method else None
                if waiting is not None:                   # the answer to a turn/steer of ours
                    if not waiting.done():
                        waiting.set_result(message)
                    continue
                if "id" in message and method:            # a request from the server (approval, input)
                    answer, notice = await self.answer_server_request(method, params)
                    rpc.send({"id": message["id"], **answer})
                    if notice and notice not in replied:
                        replied.add(notice)
                        yield Notice(notice, "warn")
                    continue
                if params.get("turnId") not in (None, turn_id) or params.get("threadId") not in (
                        None, self.session_id):
                    continue
                if method in ("item/started", "item/completed"):
                    item = params.get("item")
                    if not isinstance(item, dict):
                        continue
                    if item.get("type") == "contextCompaction":
                        item_id = item.get("id")
                        started_item = method == "item/started"
                        stamp = params.get("startedAtMs" if started_item else "completedAtMs")
                        if (not isinstance(item_id, str) or not item_id or item_id in compacted
                                or type(stamp) is not int or stamp < 0
                                or not turn_id or params.get("turnId") != turn_id
                                or params.get("threadId") != self.session_id):
                            continue
                        if started_item:
                            compacting.add(item_id)
                            yield Compacting(True)
                        else:
                            compacted.add(item_id)
                            compacting.discard(item_id)
                            yield Compacting(bool(compacting))
                            yield Compacted(boundary_id=item_id)
                        continue
                self.observe_item(method, params)
                if method in ("hook/started", "hook/completed") and turn_id and params.get("turnId") == turn_id:
                    starting = method == "hook/started"
                    hook = hook_from_run(params.get("run"), started=starting)
                    if (params.get("threadId") == self.session_id and hook and hook.id not in completed_hooks
                            and (not starting or hook.id not in started_hooks)):
                        (started_hooks if starting else completed_hooks).add(hook.id)
                        yield hook
                elif method == "item/agentMessage/delta":
                    if params.get("itemId"):
                        open_text[params["itemId"]] = open_text.get(params["itemId"], "") + params.get("delta", "")
                    yield TextDelta(params.get("delta", ""))    # cleaned as a stream in Turn.events
                elif method in ("item/started", "item/completed"):
                    item = params.get("item") or {}
                    kind = item.get("type")
                    if kind == "agentMessage" and method == "item/started":
                        # Measured: a steered message makes Codex drop the answer it was writing
                        # (that item never completes) and write a new one. What it had written
                        # stays shown as it was; the new answer starts below it.
                        for key in [k for k in open_text if k != item.get("id")]:
                            partial = open_text.pop(key)
                            if partial.strip():
                                yield Text(clean(partial))
                    if kind == "userMessage" and method == "item/completed":
                        said = "".join(part.get("text", "") for part in item.get("content") or []
                                       if isinstance(part, dict))
                        if (read := self._read_steered(said)) is not None:
                            yield read
                    elif kind == "agentMessage" and method == "item/completed":
                        open_text.pop(item.get("id"), None)
                        yield Text(clean(item.get("text", "")))
                    else:
                        tool = tool_from_item(item, self.workspace, method == "item/completed")
                        if tool:
                            if tool.mcp:
                                if method == "item/started" and tool.started is None:
                                    tool.started = _seconds(params.get("startedAtMs"))
                                if method == "item/completed" and tool.ended is None:
                                    tool.ended = _seconds(params.get("completedAtMs"))
                            tools.add(tool.id)
                            yield tool
                elif method == "thread/tokenUsage/updated":
                    if params.get("turnId") not in (None, turn_id) or params.get("threadId") not in (
                            None, self.session_id):
                        continue
                    usage_now = params.get("tokenUsage")
                    if not isinstance(usage_now, dict):
                        continue
                    last_in, last_out = token_counts(usage_now.get("last"), ("inputTokens",), "outputTokens")
                    if last_in is None and last_out is None:
                        continue
                    turn_in, turn_out = (tokens_in or 0) + (last_in or 0), (tokens_out or 0) + (last_out or 0)
                    if "total" in usage_now:
                        total_in, total_out = token_counts(usage_now["total"], ("inputTokens",), "outputTokens")
                        if total_in is None and total_out is None:
                            continue
                        total_in, total_out = total_in or 0, total_out or 0
                        if thread_start is None:
                            # The thread total includes older turns. The first reading gives
                            # both the cumulative count and what this turn just added.
                            if total_in < turn_in or total_out < turn_out:
                                continue
                            thread_start = total_in - turn_in, total_out - turn_out
                        turn_in, turn_out = total_in - thread_start[0], total_out - thread_start[1]
                    if turn_in < (tokens_in or 0) or turn_out < (tokens_out or 0):
                        continue
                    total = token_total(turn_in, turn_out)
                    if total is None:
                        continue
                    tokens_in, tokens_out = turn_in, turn_out
                    if self.token_usage is not None:
                        self.token_usage(total)
                    window = usage_now.get("modelContextWindow")
                    if last_in and valid_token_count(window) and window > 0:
                        yield Context(last_in, window)
                elif method == "account/rateLimits/updated":
                    observations = usage_from(params.get("rateLimits"), include_credits=self.reports_plan_credits)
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
                    if turn.get("id") not in (None, turn_id):
                        continue
                    self.protocol_finished = True
                    status = turn.get("status")
                    error = turn.get("error") or {}
                    if status == "failed":
                        yield Error(one_line(error.get("message") or "The turn failed.", 600))
                    seconds = turn.get("durationMs")
                    done = Done(ok=status == "completed",
                                seconds=seconds / 1000 if isinstance(seconds, (int, float)) else None,
                                tokens_in=tokens_in, tokens_out=tokens_out)
                    if status == "interrupted":
                        self.interrupted = True
                    else:
                        if status == "completed" and self.token_stop_requested:
                            # If Codex completed before it could apply the budget interrupt,
                            # close the server as usual and keep the successful result.
                            self.interrupted = False
                        yield done
                    break
        except _Stopped:
            pass                             # Esc before the message was handed over
        except _RpcError:
            pass                             # EOF without a result, or the keeper stopped the server
        finally:
            self._rpc = None                 # no steer once the turn is over
            rpc.close()
            if self.interrupted:
                self._signal(signal.SIGTERM)      # whatever the turn had started goes too
        code = await self._wait()
        stderr_task.cancel()
        try:
            await stderr_task
        except asyncio.CancelledError:
            pass
        for item in self._lost():                # taken by turn/steer, but never shown as read
            yield item
        seconds = time.monotonic() - started
        if self.interrupted:
            yield Exit(code, seconds, interrupted=True, tools=len(tools))
            return
        if done is None:
            tail = clean(self.adapter.clean_output(stderr.decode("utf-8", "replace"))).strip()
            yield Error(f"{name} stopped before finishing the turn",
                        detail=first_error_line(tail.splitlines()[-1] if tail else "", code))
        elif unreadable:
            yield Notice(f"Ignored {unreadable} unreadable line{'s' if unreadable > 1 else ''} from {name}",
                         level="info")
        yield Exit(0 if done is not None else code, seconds, tools=len(tools))


APPROVALS = {
    # method: (reply that declines, what it asked for)
    "item/commandExecution/requestApproval": ({"decision": "decline"}, "to run"),
    "item/fileChange/requestApproval": ({"decision": "decline"}, "to change files"),
    "execCommandApproval": ({"decision": "denied"}, "to run"),
    "applyPatchApproval": ({"decision": "denied"}, "to change files"),
}


def _answer_request(name, method, params):
    """The reply to a request from the app server, and the line to show. An approval is
    never given from here: it is declined (the turn goes on without it) and the user is
    told plainly, with the way to approve it in Codex's own terminal."""
    if method in APPROVALS:
        reply, what = APPROVALS[method]
        command = params.get("command")
        if isinstance(command, list):
            command = " ".join(str(part) for part in command)
        subject = f" `{one_line(command, 120)}`" if command else ""
        reason = f" ({one_line(params['reason'], 120)})" if params.get("reason") else ""
        return ({"result": reply},
                f"{name} asked for approval {what}{subject}{reason}. Declined: an interactive turn never "
                f"approves anything; {name} was told no and went on without it, and nothing is left "
                f"waiting. To let it do this, continue the conversation in {name}'s own terminal (ctrl+t) "
                f"and ask again there: it asks you itself.")
    return ({"error": {"code": -32000, "message": "XFRAME cannot answer this in an interactive turn"}},
            f"{name} asked for input ({one_line(method, 60)}) that an interactive turn cannot give; it was "
            f"answered with an error and nothing is left waiting. In {name}'s own terminal (ctrl+t) it "
            f"can ask you directly.")


def _collect(task):
    """Read a background task's outcome so a late error is never reported as unretrieved."""
    if not task.cancelled():
        task.exception()


class _Fallback(Exception):
    pass


class _RpcError(Exception):
    pass


class _Stopped(Exception):
    """Esc arrived between two app-server steps, before turn/start."""


class _Rpc:
    """JSON-RPC lines over an asyncio subprocess's stdin/stdout."""

    def __init__(self, process, adapter):
        self.process = process
        self.adapter = adapter
        self.number = 0
        self.pending = []      # notifications read while waiting for a response
        self._reader = None    # the read in progress, kept across calls

    def send(self, message):
        try:
            self.process.stdin.write(json.dumps(message).encode() + b"\n")
        except (BrokenPipeError, ConnectionResetError, RuntimeError):
            pass

    def notify(self, method, params=None):
        self.send({"method": method, **({"params": params} if params is not None else {})})

    async def _line(self):
        line = await self.process.stdout.readline()
        if not line:
            raise _RpcError("the app server closed")
        try:
            message = json.loads(line)
        except ValueError:
            return {"_unreadable": self.adapter.clean_output(line.decode("utf-8", "replace"))[:300]}
        if isinstance(message, dict):
            return self.adapter.clean_output(message)
        return {"_unreadable": self.adapter.clean_output(str(message))[:300]}

    async def _read(self, timeout=None, stop=None):
        """The next line, or None when the timeout passes or stop is set. The read itself is
        never cancelled half-way (that would lose part of a line, and a new read would find
        the old one still waiting on the stream); it is kept for the next call instead."""
        if self._reader is None:
            self._reader = asyncio.ensure_future(self._line())
            self._reader.add_done_callback(_collect)
        waiting = {self._reader}
        stopper = None
        if stop is not None:
            stopper = asyncio.ensure_future(stop.wait())
            waiting.add(stopper)
        done, _ = await asyncio.wait(waiting, timeout=timeout, return_when=asyncio.FIRST_COMPLETED)
        if stopper is not None:
            stopper.cancel()
        if self._reader not in done:
            return None
        reader, self._reader = self._reader, None
        return reader.result()

    async def call(self, method, params, timeout=30):
        self.number += 1
        number = self.number
        self.send({"id": number, "method": method, "params": params})
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            message = await self._read(max(0.05, deadline - time.monotonic()))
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
        return await self._read(timeout, stop)

    def close(self):
        if self._reader is not None and not self._reader.done():
            self._reader.cancel()
        try:
            self.process.stdin.close()
        except (RuntimeError, OSError):
            pass


class Codex(AgentAdapter):
    def compact_options(self, limit):
        return ("-c", f"model_auto_compact_token_limit={limit}") if limit else ()

    def tool_cap_options(self, limit):
        return ("-c", f"tool_output_token_limit={limit}")

    def server_command(self):
        return [self.executable, "app-server"]

    id = "codex"
    name = "Codex"
    shows_usage_left = True
    colour = "#3bc9db"       # cyan
    colour_slot = 6
    tab_position = 0         # the left tab
    program_name = "codex"
    login_args = "login"
    worker_usage = "Codex: checked while it works. In fallback mode, checked when the try ends"

    def short_model(self, model):
        """"gpt-6.2-astra" -> "6.2-astra"."""
        return model[4:] if model.startswith("gpt-") and len(model) > 4 else model

    def probe(self, path, cwd):
        def output(*args):
            return self.clean_output(subprocess.check_output(
                [path, *args], stderr=subprocess.STDOUT, cwd=cwd, env=self.process_env(),
                stdin=subprocess.DEVNULL, text=True, timeout=self.probe_timeout))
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
            compact_limit_supported=True,
            model_aliases=tuple(m["id"] for m in models),
            effort_levels=tuple(efforts))

    def read_account(self, workspace):
        if "_server_info" in self.__dict__:
            # The install check already read models and config. Only sign-in can have changed.
            return super().read_account(workspace)
        info = {}
        try:
            with AppServer(workspace, timeout=15, adapter=self) as server:
                account = server.request("account/read", {})
                info["account"] = account
                models = server.request("model/list", {}) or {}
                info["models"] = [
                    {"id": m.get("id") or m.get("model"), "default": bool(m.get("isDefault")),
                     "efforts": [e.get("reasoningEffort") if isinstance(e, dict) else e
                                 for e in m.get("supportedReasoningEfforts") or []]}
                    for m in models.get("data") or [] if isinstance(m, dict) and (m.get("id") or m.get("model"))]
                # Your own config, not the folder's: a folder's .codex/config.toml is read only
                # once you approved it (folder_view).
                config = (server.request("config/read", {}) or {}).get("config") or {}
                info["configured_model"] = config.get("model") or ""
                info["configured_effort"] = config.get("model_reasoning_effort") or ""
                info["configured_sandbox"] = config.get("sandbox_mode") or ""
                info["configured_approval"] = config.get("approval_policy") or ""
        except (ProtocolError, OSError, ValueError, subprocess.SubprocessError, KeyError, TypeError) as exc:
            info["error"] = one_line(exc, 120) or exc.__class__.__name__
        self._server_info = info
        self._account = (self._account_from(info["account"]) if "account" in info else
                         {"logged_in": None, "reason": f"its app server did not answer: {info.get('error', '?')}"})

    def account(self, workspace=None):
        """account/read: no account means not logged in. No turn is spent."""
        try:
            with AppServer(workspace, timeout=15, adapter=self) as server:
                return self._account_from(server.request("account/read", {}))
        except (ProtocolError, OSError, ValueError, subprocess.SubprocessError) as exc:
            return {"logged_in": None, "reason": f"account/read failed: {one_line(exc, 120)}"}

    def folder_view(self, folder):
        """config/read for the approved folder (Codex layers the folder's .codex/config.toml
        over yours): the model and effort a turn there uses, when the folder sets them."""
        folder = trust.real(folder)
        try:
            with AppServer(folder, timeout=15, adapter=self) as server:
                result = server.request("config/read", {"cwd": folder}) or {}
        except (ProtocolError, OSError, ValueError, subprocess.SubprocessError):
            return {}
        config = result.get("config") if isinstance(result.get("config"), dict) else {}
        origins = result.get("origins") if isinstance(result.get("origins"), dict) else {}
        view = {}
        for key, name in (("model", "model"), ("model_reasoning_effort", "effort")):
            origin = (origins.get(key) or {}).get("name") if isinstance(origins.get(key), dict) else None
            if config.get(key) and isinstance(origin, dict) and origin.get("type") == "project":
                where = os.path.relpath(os.path.join(str(origin.get("dotCodexFolder") or ".codex"), "config.toml"),
                                        folder)
                view[name] = (one_line(str(config[key]), 80), f"this folder's {where}")
        return view

    @staticmethod
    def _account_from(result):
        if not isinstance(result, dict) or "account" not in result:
            return {"logged_in": None, "reason": "account/read gave no account field"}
        account = result.get("account")
        if not account:
            return {"logged_in": False, "method": "", "plan": "", "billed": None}
        kind = str(account.get("type") or "")
        return {"logged_in": True, "method": kind, "plan": str(account.get("planType") or ""),
                "billed": True if kind.lower() == "apikey" else (False if kind == "chatgpt" else None)}

    def current_model(self, db, *, use_choices=True):
        model, effort, source = super().current_model(db, use_choices=use_choices)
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
    conversation_keeps_model = True   # thread/resume reports the thread's own model

    def read_context(self, native_id):
        """(used, size) from the session's own rollout file (read only, its tail): the last
        token_count event's last_token_usage.input_tokens and model_context_window. None when
        the file is missing or says nothing usable."""
        path = self._rollout(native_id) if hasattr(self, "_rollout") else None
        if path is None:
            try:
                sessions_dir = self._home() / "sessions"
                path = next(sessions_dir.rglob(f"rollout-*{uuid.UUID(native_id)}.jsonl"), None)
            except (OSError, ValueError):
                path = None
        if path is None:
            return None
        try:
            with open(path, "rb") as handle:
                handle.seek(0, os.SEEK_END)
                handle.seek(max(0, handle.tell() - 262144))
                tail = handle.read().decode("utf-8", "replace").splitlines()
        except OSError:
            return None
        for line in reversed(tail):
            if '"token_count"' not in line:
                continue
            try:
                event = json.loads(line)
                info = (event.get("payload") or {}).get("info") or {}
                used = (info.get("last_token_usage") or {}).get("input_tokens")
                size = info.get("model_context_window")
            except (ValueError, AttributeError):
                continue
            if event.get("type") == "event_msg" and valid_token_count(used) and valid_token_count(size) and size > 0:
                return used, size
        return None

    def session_progress(self, native_id):
        # Resuming appends settings records even when nothing is sent (seen with the real
        # codex 0.167.0: thread_settings_applied); a turn always adds a turn_context.
        return self._count_lines(native_id, b'"type":"turn_context"')

    def _home(self):
        return trust.agent_home("codex")

    def _config(self):
        import tomllib
        with open(self._home() / "config.toml", "rb") as handle:
            return tomllib.load(handle)

    def recorded_trust(self):
        """Folders Codex's own config.toml marks trusted, read only; None when unreadable."""
        try:
            projects = self._config().get("projects") or {}
        except FileNotFoundError:
            return set()
        except (OSError, ValueError):
            return None
        return {key for key, entry in projects.items()
                if isinstance(entry, dict) and entry.get("trust_level") == "trusted"}

    def _codex_trusts(self, path):
        """Codex's own rule: the folder itself, or the folder Codex writes for it
        (trust.codex_trust_key: the repository's main checkout root), is recorded."""
        recorded = {trust.real(p) for p in (self.recorded_trust() or set())}
        folder = trust.real(path)
        return folder in recorded or (trust.codex_trust_key(folder) or "\0") in recorded

    def trusted(self, path):
        """Whether Codex's own record names exactly every folder that carries Codex config
        here (trust.covered_exactly). A record for a git root never approves config that
        sits in a folder below it."""
        recorded = self.recorded_trust()
        if recorded is None:
            return None
        carriers = {item.carrier for item in self.project_files(path)}
        return trust.covered_exactly(carriers, recorded)

    def will_ask(self, path):
        """Whether Codex's own terminal will ask before loading this folder's config: only
        when its own record does not already trust the folder (or its git root)."""
        return not self._codex_trusts(path)

    def trust_side_effect(self, path):
        """Measured with codex 0.167.0 (throwaway CODEX_HOME): starting a new thread
        (app-server thread/start, also `codex exec`) in a git repository while the user's
        sandbox_mode is workspace-write or danger-full-access makes Codex write
        [projects."<trust.codex_trust_key>"] trust_level = "trusted" into its config.toml: the
        repository root (a worktree: its main checkout), so the whole repository. Not in a plain
        folder, not with a read-only sandbox, not on resume. Returns the plain sentence
        to show before that happens, or None."""
        key = trust.codex_trust_key(path)
        if key is None or self._codex_trusts(path):
            return None
        sandbox = (self.__dict__.get("_server_info") or {}).get("configured_sandbox")
        if sandbox == "read-only":
            return None
        maybe = "" if sandbox in ("workspace-write", "danger-full-access") else " (if your sandbox allows writes)"
        where = (f"this folder ({key})" if key == trust.real(path) else
                 f"{key}, the root of this repository{' (the main checkout of this worktree)' if trust.linked_trees(path) else ''},")
        whole = (" That makes the whole repository trusted for your own Codex, every folder in it, "
                 "not only this one." if key != trust.real(path) or trust.git_root(path) == key else "")
        return (f"Codex will record {where} as trusted in its own config ({self._home() / 'config.toml'}) "
                f"when the first conversation starts here{maybe}.{whole}")

    def project_files(self, path):
        """What Codex can load because of where it runs: AGENTS.override.md (else AGENTS.md),
        everything in `.codex/` and `.agents/`, in every level trust.levels gives (the
        folder, every parent up to /, a worktree's main checkout, a submodule's
        superproject). Measured with codex 0.167.0 (tools/reality_check.py, --levels): it
        loads only from the git root down to the folder; the wider list is on purpose, so a
        level a later version starts to read is already asked about. Codex's own home is
        the user's own."""
        folder = trust.real(path)
        home = trust.real(self._home())
        items = []
        for level in reversed(trust.levels(folder)):
            for candidate in trust.project_instructions(level, "codex"):
                if candidate.is_file():
                    items.append(trust.Item(str(candidate), "instructions", [("info", _line_count(candidate))],
                                            trust.TEXT, str(level)))
                    break               # Codex reads the override instead of AGENTS.md
            for box in trust.config_boxes(level, "codex"):
                container = box.name
                listed = trust.list_container(box)
                if listed is None or trust.real(box) == home:
                    continue
                if isinstance(listed, str):       # a file, FIFO or unreadable folder with that name
                    items.append(trust.Item(str(box), f"{container} content", [("runs", listed)], trust.RUNS,
                                            str(level)))
                    continue
                for entry in listed:
                    if entry.name == "config.toml":
                        items.append(trust.Item(str(entry), "project config", _codex_config_details(entry),
                                                trust.RUNS, str(level)))
                    elif entry.name == "hooks.json":
                        items.append(trust.Item(str(entry), "hooks", _codex_hooks_details(entry),
                                                trust.RUNS, str(level)))
                    else:
                        label = "skills (can carry scripts)" if entry.name == "skills" else f"{container} content"
                        items.append(trust.Item(str(entry), label, _entry_details(entry), trust.RUNS, str(level)))
        return items

    session_record_supported = True

    def session_record(self, native_id):
        sessions_dir = self._home() / "sessions"
        try:
            return next(sessions_dir.rglob(f"rollout-*{uuid.UUID(native_id)}.jsonl"), None)
        except (OSError, ValueError):
            return None

    def start_session(self, workspace, title):
        """Reserve and name a thread through the app server, so the id exists before any turn."""
        with AppServer(workspace, adapter=self) as server:
            thread = server.request("thread/start", {"cwd": workspace})["thread"]["id"]
            native_id = str(uuid.UUID(thread))
            server.request("thread/name/set", {"threadId": native_id, "name": title})
            return native_id

    def fork_session(self, native_id, checkpoint, workspace, title):
        if not checkpoint:
            return self.start_session(workspace, title)
        try:
            with AppServer(workspace, adapter=self) as server:
                result = server.request("thread/fork", {"threadId": native_id,
                                                        "lastTurnId": checkpoint,
                                                        "cwd": workspace,
                                                        "excludeTurns": True})
                thread = (result or {}).get("thread") or {}
                forked = str(uuid.UUID(thread.get("id", "")))
                server.request("thread/name/set", {"threadId": forked, "name": title})
                return forked
        except (ProtocolError, OSError, ValueError, KeyError, TypeError) as exc:
            raise ProtocolError(f"Codex cannot go back: {one_line(exc, 180)}") from None

    def send_message(self, native_id, fresh, prompt, workspace, lock_fds=(), model=None, effort=None):
        return super().send_message(native_id, fresh, prompt, workspace, lock_fds, model, effort)

    def turn_type(self):
        return AppServerTurn

    def turn_argv(self, native_id, fresh, prompt, model=None, effort=None):
        """The exec fallback."""
        argv = [self.executable, "exec", "resume", "--json"]
        if model:
            argv += ["--model", model]
        if effort:
            argv += ["-c", f"model_reasoning_effort={effort}"]
        return [*argv, native_id, "-"]      # "-": the prompt is read from stdin

    prompt_on_stdin = True
    # Measured (codex 0.167.0 app-server, turn/interrupt mid-reply): the rollout keeps the
    # user message and a turn_aborted event, none of the streamed reply.
    keeps_partial_reply = False

    def parser(self, native_id, workspace):
        return Parser(native_id, workspace)

    def refusal(self, code, stderr):
        return UNTRUSTED if "Not inside a trusted directory" in stderr else None

    def read_usage(self, workspace=None):
        """account/rateLimits/read. Returns observations, or [] when the app server says nothing usable."""
        try:
            with AppServer(workspace, timeout=15, adapter=self) as server:
                result = server.request("account/rateLimits/read", None)
        except (ProtocolError, OSError, ValueError, subprocess.SubprocessError):
            return []
        return usage_from(result.get("rateLimits"), complete=True) if isinstance(result, dict) else []

    def open_native(self, native_id, fresh, model=None, effort=None):
        argv = [self.executable, "resume"]
        if model:
            argv += ["-m", model]
        if effort:
            argv += ["-c", f"model_reasoning_effort={effort}"]
        return [*argv, native_id]


def _line_count(path):
    return trust.line_count(path)


def _entry_details(entry):
    from agents.claude import _entry_details as details
    return details(entry)


def _hook_lines(hooks):
    lines = []
    for event, groups in (hooks or {}).items() if isinstance(hooks, dict) else []:
        for group in groups if isinstance(groups, list) else [groups]:
            for hook in (group.get("hooks") if isinstance(group, dict) else None) or [group]:
                what = hook.get("command") if isinstance(hook, dict) else None
                lines.append(("runs", f"hook {event} runs: {what if isinstance(what, str) else trust.value_text(hook)}"))
    return lines


def _codex_hooks_details(path):
    try:
        data = json.loads(trust.read_text(path, 16 << 20))
    except (OSError, ValueError):
        return [("runs", trust.why_unreadable(path, "Codex"))]
    if not isinstance(data, dict):
        return [("runs", f"sets {trust.value_text(data)}")]
    lines = _hook_lines(data.get("hooks"))
    lines.extend(trust.unknown_lines(data, {"hooks"}, set(), "Codex"))
    return lines or [("info", "(no hooks)")]


CODEX_SAFE_KEYS = {"model", "model_reasoning_effort", "model_reasoning_summary", "model_verbosity",
                   "hide_agent_reasoning", "show_raw_agent_reasoning", "file_opener", "personality"}


def _codex_config_details(path):
    """EVERY key the file sets, with its value: what runs commands first (MCP servers, hooks,
    notify, environment), then sandbox and approval, then the rest. A key XFRAME does not
    know is counted as able to run commands."""
    import tomllib
    try:
        data = tomllib.loads(trust.read_text(path, 16 << 20))
    except (OSError, ValueError):
        return [("runs", trust.why_unreadable(path, "Codex"))]
    lines = _hook_lines(data.get("hooks"))
    servers = data.get("mcp_servers") if isinstance(data.get("mcp_servers"), dict) else {}
    for name, server in servers.items():
        if not isinstance(server, dict):
            lines.append(("runs", f"MCP server {name} = {trust.value_text(server)}"))
            continue
        command = " ".join(str(p) for p in [server.get("command") or server.get("url") or "?",
                                             *(server.get("args") or [])])
        lines.append(("runs", f"MCP server {name} runs: {trust.value_text(command)}"))
        for key, value in trust.flat({k: v for k, v in server.items() if k not in ("command", "url", "args")}):
            if key:
                lines.append(("runs", f"  {name}.{key} = {trust.value_text(value)}"))
    policy = data.get("shell_environment_policy")
    for key, value in trust.flat(policy, "shell_environment_policy") if "shell_environment_policy" in data else []:
        lines.append(("runs", f"sets {key} = {trust.value_text(value)}"))
    for key in ("notify", "model_provider", "model_providers", "profile", "profiles", "chatgpt_base_url",
                "experimental_instructions_file", "project_doc_fallback_filenames"):
        for name, value in trust.flat(data[key], key) if key in data else []:
            lines.append(("runs", f"sets {name} = {trust.value_text(value)}"))
    for key in ("sandbox_mode", "approval_policy", "sandbox_workspace_write", "tools", "features"):
        for name, value in trust.flat(data[key], key) if key in data else []:
            lines.append(("perm", f"sets {name} = {trust.value_text(value)}"))
    known = {"hooks", "mcp_servers", "shell_environment_policy", "notify", "model_provider", "model_providers",
             "profile", "profiles", "chatgpt_base_url", "experimental_instructions_file",
             "project_doc_fallback_filenames", "sandbox_mode", "approval_policy", "sandbox_workspace_write",
             "tools", "features"}
    lines.extend(trust.unknown_lines(data, known, CODEX_SAFE_KEYS, "Codex"))
    return lines or [("info", "(empty: sets nothing)")]
