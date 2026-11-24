"""Claude Code behind the adapter interface. Everything Claude-specific is here.

Interactive turn: claude -p --verbose --output-format stream-json --include-partial-messages
                  [--model M] [--effort E] (--session-id | --resume) ID -- PROMPT
Native terminal:  claude (--session-id | --resume) ID
Sessions: a new conversation is a UUID we choose; the first turn passes it with
--session-id, later ones with --resume. If Claude says the id is missing, or already
in use, the turn is retried once with the other flag.
Usage: the stream's rate_limit_event lines (`utilization` is a 0-1 fraction per the
CLI's own schema); known only after a turn.
"""

import json
import os
from pathlib import Path
import subprocess
import uuid

from agents.base import (AgentAdapter, Capabilities, Done, Error, Model, Notice, ProtocolMismatch, Text,
                         TextDelta, Tool, Usage, model_options, no, short_path, yes)
from textsafe import clean, one_line
import usage


def summarize_input(name, data, workspace):
    """A one-line summary of a Claude tool call's input."""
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


def usage_from(info):
    """Usage observations from one rate_limit_info object. Missing or odd fields are skipped."""
    out = []
    if not isinstance(info, dict):
        return out
    windows = info.get("unifiedWindows")
    if isinstance(windows, dict):
        for key, data in windows.items():
            if not isinstance(data, dict):
                continue
            fraction = usage.number(data.get("utilization"))
            if fraction is None:
                continue
            out.append({"window": usage.window_name(key), "percent": round(fraction * 100, 1),
                        "resets_at": usage.number(data.get("resetsAt")),
                        "status": str(data.get("status") or "") or None, "plan": None})
    if not out and usage.number(info.get("utilization")) is not None and info.get("rateLimitType"):
        out.append({"window": usage.window_name(info["rateLimitType"]),
                    "percent": round(usage.number(info["utilization"]) * 100, 1),
                    "resets_at": usage.number(info.get("resetsAt")), "status": str(info.get("status") or "") or None,
                    "plan": None})
    # A rejection names its window even when no utilization is attached.
    if info.get("status") in usage.LIMITED and info.get("rateLimitType"):
        name = usage.window_name(info["rateLimitType"])
        if not any(o["window"] == name for o in out):
            out.append({"window": name, "percent": 100.0, "resets_at": usage.number(info.get("resetsAt")),
                        "status": "rejected", "plan": None})
        for item in out:
            if item["window"] == name:
                item["status"] = "rejected"
    return out


class Parser:
    """Claude's stream-json lines into the common events."""

    def __init__(self, session_id, workspace):
        self.session_id = session_id
        self.workspace = workspace
        self.streamed = set()      # message ids whose text came as deltas
        self.shown_errors = set()
        self.tools = {}
        self.missing_session = False

    @property
    def hold(self):
        """Hold events back while a session-id retry is still possible."""
        return self.missing_session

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
            observations = usage_from(event.get("rate_limit_info"))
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
        counts = event.get("usage") or {}
        tokens_in = sum(counts.get(key) or 0 for key in
                        ("input_tokens", "cache_creation_input_tokens", "cache_read_input_tokens"))
        seconds = event.get("duration_ms")
        out.append(Done(ok=not event.get("is_error"),
                        seconds=seconds / 1000 if isinstance(seconds, (int, float)) else None,
                        cost=event.get("total_cost_usd") or None,
                        tokens_in=tokens_in or None,
                        tokens_out=counts.get("output_tokens") or None))
        return out


class Claude(AgentAdapter):
    id = "claude"
    name = "Claude Code"
    executable = "claude"

    def probe(self, path):
        def output(*args):
            return subprocess.check_output([path, *args], stderr=subprocess.STDOUT,
                                           stdin=subprocess.DEVNULL, text=True, timeout=8)
        version = output("--version").strip().splitlines()[-1]
        help_text = output("--help")
        return {"version": version.removesuffix(" (Claude Code)").strip(),
                "sessions": "--session-id" in help_text and "--resume" in help_text,
                "stream": all(flag in help_text for flag in ("stream-json", "--include-partial-messages",
                                                             "--print")),
                **model_options(help_text)}

    def report(self, facts):
        return Capabilities(
            self.id, self.name, yes(), facts.get("version", ""),
            sessions=yes() if facts.get("sessions") else no("its --help lists no --session-id/--resume"),
            interactive=yes() if facts.get("stream") else no("its --help lists no stream-json print mode"),
            native=yes() if facts.get("sessions") else no("it cannot resume a session by id"),
            model=yes() if facts.get("model_flag") else no("its --help lists no --model option"),
            effort=(yes() if facts.get("effort_flag") and facts.get("effort_levels")
                    else no("its --help lists no --effort levels")),
            usage=yes(),        # reported in the stream of each turn
            interrupt=yes(),
            model_aliases=tuple(facts.get("model_aliases") or ()),
            effort_levels=tuple(facts.get("effort_levels") or ()) if facts.get("effort_flag") else ())

    def start_session(self, workspace, title):
        """Claude takes the id we give it on the first turn (--session-id)."""
        return str(uuid.uuid4())

    def turn_argv(self, native_id, fresh, prompt, model=None, effort=None):
        argv = [self.executable, "-p", "--verbose", "--output-format", "stream-json",
                "--include-partial-messages"]
        if model:
            argv += ["--model", model]
        if effort:
            argv += ["--effort", effort]
        argv += ["--session-id" if fresh else "--resume", native_id]
        return [*argv, "--", prompt]

    def parser(self, native_id, workspace):
        return Parser(native_id, workspace)

    def retry(self, parser, code, stderr, fresh):
        """The saved id may not exist yet (first turn stopped early), or may already exist
        (a native run started it): switch the flag once."""
        if parser.missing_session and not fresh:
            return True
        if fresh and code and "is already in use" in stderr:
            return False
        return None

    def open_native(self, native_id, fresh, model=None, effort=None):
        argv = [self.executable]
        if model:
            argv += ["--model", model]
        if effort:
            argv += ["--effort", effort]
        return [*argv, "--session-id" if fresh else "--resume", native_id]

    def fresh(self, native_id, default):
        """Whether to start the conversation (--session-id) or resume it (--resume).

        Claude creates its session file only once a message is sent, so a native visit
        that sent nothing leaves no conversation behind. Its file decides; if it cannot
        be found the caller's own knowledge stands (and the turn retry still covers it).
        """
        record = self.session_record(native_id)
        if record is not None:
            return False
        return True if self._config_dir().is_dir() else default

    # -- the CLI's own records, read-only ------------------------------------
    native_commands = frozenset({
        "/login", "/logout", "/config", "/mcp", "/permissions", "/status", "/cost", "/memory",
        "/compact", "/doctor", "/hooks", "/ide", "/init", "/review", "/terminal-setup", "/vim",
        "/bug", "/add-dir", "/privacy-settings", "/release-notes", "/upgrade", "/output-style",
        "/statusline", "/context", "/export", "/rewind", "/plugin", "/bashes", "/todos", "/usage"})
    turns_via = "claude -p stream-json"

    def _config_dir(self):
        return Path(os.environ.get("CLAUDE_CONFIG_DIR") or Path.home() / ".claude")

    def _state_file(self):
        directory = os.environ.get("CLAUDE_CONFIG_DIR")
        return Path(directory) / ".claude.json" if directory else Path.home() / ".claude.json"

    def account(self, workspace=None):
        """`claude auth status` (JSON): loggedIn, authMethod, subscriptionType. No turn is spent."""
        try:
            result = subprocess.run([self.executable, "auth", "status"], capture_output=True, text=True,
                                    timeout=15, stdin=subprocess.DEVNULL)
            data = json.loads(result.stdout)
        except (OSError, subprocess.SubprocessError, ValueError):
            return None
        if not isinstance(data, dict) or "loggedIn" not in data:
            return None
        method = str(data.get("authMethod") or "")
        plan = str(data.get("subscriptionType") or "")
        if method == "claude.ai" and plan:
            billed = False                      # a subscription: tokens, not dollars
        elif "api" in method.lower() or "console" in method.lower():
            billed = True
        else:
            billed = None
        return {"logged_in": bool(data.get("loggedIn")), "method": method, "plan": plan, "billed": billed}

    def trusted(self, path):
        """Claude Code records an accepted trust dialog as projects[<folder>].hasTrustDialogAccepted
        in its .claude.json; a trusted folder covers the folders below it."""
        try:
            projects = json.loads(self._state_file().read_text()).get("projects") or {}
        except FileNotFoundError:
            return False
        except (OSError, ValueError, AttributeError):
            return None
        folder = Path(path).resolve()
        for candidate in (folder, *folder.parents):
            entry = projects.get(str(candidate))
            if isinstance(entry, dict) and entry.get("hasTrustDialogAccepted") is True:
                return True
        return False

    def project_files(self, path):
        root = Path(path)
        found = []
        for relative, what in ((".claude/settings.json", "project settings"),
                               (".claude/settings.local.json", "local project settings"),
                               (".mcp.json", "MCP servers"), ("CLAUDE.md", "instructions"),
                               ("CLAUDE.local.md", "local instructions"), (".claude/agents", "subagents"),
                               (".claude/commands", "slash commands"), (".claude/skills", "skills")):
            if (root / relative).exists():
                detail = what
                if relative.endswith("settings.json") or relative.endswith("settings.local.json"):
                    hooks = _hook_names(root / relative)
                    if hooks:
                        detail += " with hooks: " + ", ".join(hooks)
                found.append((relative, detail))
        return found

    session_record_supported = True

    def session_record(self, native_id):
        projects = self._config_dir() / "projects"
        try:
            return next(projects.glob(f"*/{uuid.UUID(native_id)}.jsonl"), None)
        except (OSError, ValueError):
            return None

    def session_progress(self, native_id):
        # A message adds a "user" line; opening and leaving adds none.
        return self._count_lines(native_id, b'"type":"user"')

    def current_model(self, db):
        model, effort, source = super().current_model(db)
        if model or effort:
            return model, effort, source
        try:
            row = db.execute("SELECT model FROM turns WHERE agent=? AND model IS NOT NULL "
                             "ORDER BY id DESC LIMIT 1", (self.id,)).fetchone()
        except Exception:
            row = None
        return (row[0], "", "last seen") if row else ("", "", "")


def _hook_names(path):
    try:
        hooks = json.loads(Path(path).read_text()).get("hooks") or {}
        return sorted(hooks) if isinstance(hooks, dict) else []
    except (OSError, ValueError, AttributeError):
        return ["(unreadable)"]
