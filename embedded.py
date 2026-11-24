"""Run one embedded turn and yield parsed events. No printing here.

Claude: claude -p --verbose --output-format stream-json --include-partial-messages
        (--session-id | --resume) ID -- PROMPT
Codex:  codex exec resume --json ID -- PROMPT

Each line of stdout is one JSON event. The parsers turn those into the small
event types below; the UI decides how they look.
"""

import asyncio
import json
import os
import re
import shlex
import signal
import threading
import time
from dataclasses import dataclass, field
from pathlib import Path

from sessions import NAMES
from textsafe import clean, one_line
import usage

LINE_LIMIT = 64 * 1024 * 1024
STDERR_KEEP = 16 * 1024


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
    state: str = "running"   # running, ok, error, denied
    output: str = ""


@dataclass
class Notice:
    text: str
    level: str = "warn"      # warn, info, config (an agent's own configuration warning)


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


@dataclass
class Done:
    """The agent reported the end of the turn."""
    ok: bool
    seconds: float | None = None
    cost: float | None = None
    tokens_in: int | None = None
    tokens_out: int | None = None


@dataclass
class Exit:
    """The process is gone. Always the last event of a turn."""
    code: int | None
    seconds: float
    interrupted: bool = False
    tools: int = 0


def short_path(value, workspace):
    try:
        path = Path(value)
        if path.is_absolute() and workspace and path.is_relative_to(workspace):
            return str(path.relative_to(workspace)) or "."
    except (TypeError, ValueError):
        pass
    return str(value)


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


def summarize_input(name, data, workspace):
    if not isinstance(data, dict):
        return one_line(data, 400)
    for key in ("file_path", "notebook_path", "path"):
        if isinstance(data.get(key), str):
            target = short_path(data[key], workspace)
            if name in ("Grep", "Glob") and data.get("pattern"):
                return one_line(f"{data['pattern']}  in {target}", 400)
            return one_line(target, 400)
    for key in ("command", "pattern", "url", "query", "description", "prompt", "skill"):
        if isinstance(data.get(key), str):
            return one_line(data[key], 400)
    if name == "TodoWrite" and isinstance(data.get("todos"), list):
        return f"{len(data['todos'])} items"
    for value in data.values():
        if isinstance(value, str) and value.strip():
            return one_line(value, 400)
    return ""


def result_text(content):
    if isinstance(content, list):
        return "\n".join(block.get("text", "") for block in content
                         if isinstance(block, dict) and block.get("type") == "text")
    return "" if content is None else str(content)


class ProtocolMismatch(RuntimeError):
    """The agent answered for a different session. The turn must stop."""


class ClaudeParser:
    def __init__(self, session_id, workspace):
        self.session_id = session_id
        self.workspace = workspace
        self.streamed = set()      # message ids whose text came as deltas
        self.shown_errors = set()
        self.tools = {}
        self.missing_session = False

    def feed(self, event):
        if event.get("session_id") not in (None, self.session_id):
            raise ProtocolMismatch("Claude returned a different session ID.")
        kind = event.get("type")
        if kind == "system" and event.get("subtype") == "init" and event.get("model"):
            return [Model(one_line(event["model"], 80))]
        if kind == "stream_event":
            return self._stream(event.get("event") or {})
        if kind == "assistant":
            return self._assistant(event)
        if kind == "user":
            return self._tool_results(event)
        if kind == "result":
            return self._result(event)
        if kind == "rate_limit_event":
            observations = usage.from_claude(event.get("rate_limit_info"))
            return [Usage(observations)] if observations else []
        return []

    def _stream(self, stream):
        kind = stream.get("type")
        if kind == "message_start":
            self.message_id = (stream.get("message") or {}).get("id")
        elif kind == "content_block_start":
            block = stream.get("content_block") or {}
            if block.get("type") == "tool_use" and block.get("id"):
                self.tools[block["id"]] = block.get("name", "tool")
                return [Tool(block["id"], one_line(block.get("name", "tool"), 60))]
        elif kind == "content_block_delta":
            delta = stream.get("delta") or {}
            if delta.get("type") == "text_delta" and delta.get("text"):
                self.streamed.add(getattr(self, "message_id", None))
                return [TextDelta(clean(delta["text"]))]
        return []

    def _assistant(self, event):
        message = event.get("message") or {}
        out = []
        failed = event.get("error") or message.get("isApiErrorMessage") or event.get("isApiErrorMessage")
        for block in message.get("content") or []:
            if not isinstance(block, dict):
                continue
            if block.get("type") == "text" and block.get("text"):
                text = clean(block["text"])
                if failed:
                    self.shown_errors.add(one_line(text, 600))
                    out.append(Error(one_line(text, 600)))
                else:
                    out.append(Text(text))
            elif block.get("type") == "tool_use" and block.get("id"):
                name = block.get("name", "tool")
                self.tools[block["id"]] = name
                out.append(Tool(block["id"], one_line(name, 60),
                                summarize_input(name, block.get("input"), self.workspace)))
        return out

    def _tool_results(self, event):
        content = (event.get("message") or {}).get("content")
        out = []
        for block in content if isinstance(content, list) else []:
            if isinstance(block, dict) and block.get("type") == "tool_result":
                tool_id = block.get("tool_use_id", "")
                out.append(Tool(tool_id, self.tools.get(tool_id, ""),
                                state="error" if block.get("is_error") else "ok",
                                output=clean(result_text(block.get("content")))))
        return out

    def _result(self, event):
        out = []
        errors = event.get("errors") or []
        text = " ".join(map(str, errors)) if isinstance(errors, list) else str(errors)
        if "No conversation found with session ID" in text:
            self.missing_session = True
        for denial in event.get("permission_denials") or []:
            tool_id = denial.get("tool_use_id", "")
            name = denial.get("tool_name") or self.tools.get(tool_id, "tool")
            out.append(Tool(tool_id, one_line(name, 60), state="denied",
                            output="Permission denied"))
        if event.get("permission_denials"):
            out.append(Notice("Interactive turns cannot ask for permission. "
                              "Open the agent natively (ctrl+t) to approve tools."))
        if event.get("is_error"):
            message = one_line(event.get("result") or text or "The turn failed.", 600)
            if message not in self.shown_errors:
                out.append(Error(message))
        usage = event.get("usage") or {}
        tokens_in = sum(usage.get(key) or 0 for key in
                        ("input_tokens", "cache_creation_input_tokens", "cache_read_input_tokens"))
        seconds = event.get("duration_ms")
        out.append(Done(ok=not event.get("is_error"),
                        seconds=seconds / 1000 if isinstance(seconds, (int, float)) else None,
                        cost=event.get("total_cost_usd") or None,
                        tokens_in=tokens_in or None,
                        tokens_out=usage.get("output_tokens") or None))
        return out


class CodexParser:
    TOOL_TYPES = {"command_execution": "Shell", "file_change": "Edit",
                  "mcp_tool_call": "MCP", "web_search": "Search", "todo_list": "Plan"}

    def __init__(self, session_id, workspace):
        self.session_id = session_id
        self.workspace = workspace
        self.missing_session = False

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
            usage = event.get("usage") or {}
            return [Done(ok=True, tokens_in=usage.get("input_tokens") or None,
                         tokens_out=usage.get("output_tokens") or None)]
        if kind in ("item.started", "item.updated", "item.completed"):
            return self._item(event.get("item") or {}, kind == "item.completed")
        return []

    def _item(self, item, completed):
        kind = item.get("type")
        if kind == "agent_message":
            return [Text(clean(item.get("text", "")))] if completed else []
        if kind == "error":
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


def build_argv(agent, session_id, fresh, prompt, model=None, effort=None):
    """Model and effort are passed only when the user set them (flags checked against --help)."""
    if agent == "claude":
        argv = ["claude", "-p", "--verbose", "--output-format", "stream-json", "--include-partial-messages"]
        if model:
            argv += ["--model", model]
        if effort:
            argv += ["--effort", effort]
        argv += ["--session-id" if fresh else "--resume", session_id]
    else:
        argv = ["codex", "exec", "resume", "--json"]
        if model:
            argv += ["--model", model]
        argv.append(session_id)
    return [*argv, "--", prompt]


UNTRUSTED = ("Codex will not run here: this folder is not trusted and is not a git repository. "
             "ctrl+t opens Codex's own terminal, where you can trust it.")


class Turn:
    """One embedded turn: start the agent, parse its stream, stop it on request."""

    def __init__(self, agent, session_id, fresh, prompt, workspace, lock_fds=(), model=None, effort=None):
        self.agent = agent
        self.model = model
        self.effort = effort
        self.session_id = session_id
        self.fresh = fresh
        self.prompt = prompt
        self.workspace = workspace
        self.lock_fds = tuple(lock_fds)
        self.process = None
        self.interrupted = False
        self._stop = asyncio.Event()

    def interrupt(self):
        """Stop the whole process group. Safe to call more than once."""
        self.interrupted = True
        self._stop.set()
        self._signal(signal.SIGTERM)

    def _signal(self, number):
        if self.process is not None and self.process.returncode is None:
            try:
                os.killpg(self.process.pid, number)
            except (ProcessLookupError, PermissionError):
                pass

    async def events(self):
        started = time.monotonic()
        tools = set()
        attempts = 0
        try:
            while True:
                attempts += 1
                retry = None
                attempt = self._attempt(started, tools)
                try:
                    async for event in attempt:
                        if isinstance(event, _Retry):
                            retry = event
                            break
                        yield event
                finally:
                    await attempt.aclose()
                if retry is None or attempts > 1 or self.interrupted:
                    return
                self.fresh = retry.fresh
        finally:
            # The consumer went away (app closed, task cancelled): never leave the agent running.
            if self.process is not None and self.process.returncode is None:
                group = self.process.pid
                self._signal(signal.SIGTERM)
                timer = threading.Timer(2, _kill_group, (group,))
                timer.daemon = True
                timer.start()

    async def _attempt(self, started, tools):
        name = NAMES[self.agent]
        parser = (ClaudeParser if self.agent == "claude" else CodexParser)(self.session_id, self.workspace)
        try:
            self.process = await asyncio.create_subprocess_exec(
                *build_argv(self.agent, self.session_id, self.fresh, self.prompt, self.model, self.effort),
                cwd=self.workspace, stdin=asyncio.subprocess.DEVNULL,
                stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE,
                start_new_session=True, pass_fds=self.lock_fds, limit=LINE_LIMIT,
                preexec_fn=die_with_parent)
        except OSError as exc:
            yield Error(f"Could not start {name}: {exc}")
            yield Exit(None, time.monotonic() - started)
            return
        stderr = bytearray()
        stderr_task = asyncio.create_task(self._drain(self.process.stderr, stderr))
        stop_task = asyncio.create_task(self._stop.wait())
        done = None
        garbage = []
        notices = set()
        fatal = None
        buffered = []      # held back only while a session-id retry is still possible
        try:
            while True:
                line_task = asyncio.create_task(self.process.stdout.readline())
                finished, _ = await asyncio.wait({line_task, stop_task},
                                                 return_when=asyncio.FIRST_COMPLETED)
                if line_task not in finished:
                    line_task.cancel()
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
                    garbage.append(text[:300])
                    continue
                try:
                    parsed = parser.feed(event)
                except ProtocolMismatch as exc:
                    fatal = str(exc)
                    self._signal(signal.SIGTERM)
                    break
                except (KeyError, TypeError, AttributeError) as exc:
                    garbage.append(f"{text[:200]} ({exc.__class__.__name__})")
                    continue
                for item in parsed:
                    if isinstance(item, Notice):
                        if item.text in notices:
                            continue
                        notices.add(item.text)
                    if isinstance(item, Tool):
                        tools.add(item.id)
                    if isinstance(item, Done):
                        done = item
                    if parser.missing_session and not self.fresh:
                        buffered.append(item)
                    else:
                        yield item
        finally:
            stop_task.cancel()
        code = await self._wait()
        stderr_task.cancel()
        try:
            await stderr_task
        except asyncio.CancelledError:
            pass
        tail = clean(stderr.decode("utf-8", "replace")).strip()

        if not self.interrupted and self.agent == "claude":
            # The saved id may not exist yet (first turn stopped early), or may
            # already exist (native run started it). Switch once and retry.
            if parser.missing_session and not self.fresh:
                yield _Retry(fresh=True)
                return
            if self.fresh and code and "is already in use" in tail:
                yield _Retry(fresh=False)
                return
        for item in buffered:
            yield item

        seconds = time.monotonic() - started
        if self.interrupted:
            yield Exit(code, seconds, interrupted=True, tools=len(tools))
            return
        unreadable = "\n".join(one_line(g, 300) for g in garbage[-3:])
        if fatal:
            yield Error(fatal)
        elif code and self.agent == "codex" and "Not inside a trusted directory" in tail:
            yield Notice(UNTRUSTED)
        elif code and (done is None or done.ok):
            yield Error(f"{name} {_exit_words(code)}", detail=_last_lines(tail, 6) or unreadable)
        elif done is None:
            yield Error(f"{name} stopped before finishing the turn",
                        detail=_last_lines(tail, 6) or unreadable)
        elif garbage:
            yield Notice(f"Ignored {len(garbage)} unreadable line{'s' if len(garbage) > 1 else ''} "
                         f"from {name}", level="info")
        yield Exit(code, seconds, tools=len(tools))

    async def _wait(self):
        try:
            return await asyncio.wait_for(self.process.wait(), 1.5)
        except asyncio.TimeoutError:
            self._signal(signal.SIGKILL)
            try:
                return await asyncio.wait_for(self.process.wait(), 3)
            except asyncio.TimeoutError:
                return None

    async def _drain(self, stream, buffer):
        while True:
            chunk = await stream.read(65536)
            if not chunk:
                return
            buffer.extend(chunk)
            del buffer[:-STDERR_KEEP]


@dataclass
class _Retry:
    fresh: bool = field(default=False)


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


def _kill_group(group):
    try:
        os.killpg(group, signal.SIGKILL)
    except (ProcessLookupError, PermissionError):
        pass


def _exit_words(code):
    if code < 0:
        try:
            return f"was stopped by {signal.Signals(-code).name}"
        except ValueError:
            return f"was stopped by signal {-code}"
    return f"exited with status {code}"


def _last_lines(text, count):
    lines = [line for line in text.splitlines() if line.strip()]
    return "\n".join(one_line(line, 300) for line in lines[-count:])
