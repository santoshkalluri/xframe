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
                         TextDelta, Tool, Usage, first_error_line, model_options, no, short_path, yes)
from textsafe import clean, one_line
import redact
import sessions
import trust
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
                return [TextDelta(delta["text"])]    # cleaned as a stream in Turn.events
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
                                           stdin=subprocess.DEVNULL, text=True, timeout=self.probe_timeout)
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
        return argv               # the prompt goes on stdin (`claude -p` reads it there)

    prompt_on_stdin = True
    # Measured (claude 2.1.331, -p stream-json, SIGTERM mid-reply): the session record keeps
    # the user message but none of the streamed reply.
    keeps_partial_reply = False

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
        except subprocess.TimeoutExpired:
            return {"logged_in": None, "reason": "`claude auth status` did not answer in 15 s"}
        except (OSError, subprocess.SubprocessError) as exc:
            return {"logged_in": None, "reason": f"`claude auth status` could not run: {exc}"}
        try:
            data = json.loads(result.stdout)
        except ValueError:
            data = None
        if not isinstance(data, dict) or "loggedIn" not in data:
            # It answered, but not with its login state: that is unknown, not "logged in".
            line = first_error_line(result.stderr or result.stdout, result.returncode)
            return {"logged_in": None, "reason": f"`claude auth status`: {line}"}
        method = str(data.get("authMethod") or "")
        plan = str(data.get("subscriptionType") or "")
        if method == "claude.ai" and plan:
            billed = False                      # a subscription: tokens, not dollars
        elif "api" in method.lower() or "console" in method.lower():
            billed = True
        else:
            billed = None
        return {"logged_in": bool(data.get("loggedIn")), "method": method, "plan": plan, "billed": billed}

    def recorded_trust(self):
        """Folders Claude's own record marks trusted (projects[...].hasTrustDialogAccepted),
        read only. None when the record cannot be read."""
        try:
            projects = json.loads(self._state_file().read_text()).get("projects") or {}
        except FileNotFoundError:
            return set()
        except (OSError, ValueError, AttributeError):
            return None
        return {key for key, entry in projects.items()
                if isinstance(entry, dict) and entry.get("hasTrustDialogAccepted") is True}

    def trusted(self, path):
        """Whether Claude's own record names exactly every folder that carries Claude config
        here (trust.covered_exactly). A record for a parent never counts for XFRAME."""
        recorded = self.recorded_trust()
        if recorded is None:
            return None
        carriers = {item.carrier for item in self.project_files(path)}
        return trust.covered_exactly(carriers, recorded)

    def will_ask(self, path):
        """Whether Claude's own terminal will show its trust dialog here: only when no
        folder it has recorded is this folder or one of its parents (Claude lets a trusted
        parent cover everything below it)."""
        recorded = {trust.real(p) for p in (self.recorded_trust() or set())}
        folder = Path(trust.real(path))
        return not any(str(c) in recorded for c in (folder, *folder.parents))

    def project_files(self, path):
        """What Claude loads because of where it runs. Measured with claude 2.1.331
        (tools/reality_check.py): `.claude/` contents (settings and local settings, skills,
        commands, agents, rules, anything else in there) from the folder up to its git root;
        CLAUDE.md, CLAUDE.local.md and `.mcp.json` from every folder up to /; files pulled in
        with @import. The home folder itself and Claude's config folder are the user's own."""
        folder = trust.real(path)
        config_dir = trust.real(self._config_dir())
        items = {}

        def add(item):
            if not trust.real(item.path).startswith(config_dir + os.sep) and item.path not in items:
                items[item.path] = item

        for level in trust.project_chain(folder):
            container = level / ".claude"
            if not container.exists():
                continue
            for entry in sorted(container.iterdir()):
                name = entry.name
                if name in ("settings.json", "settings.local.json"):
                    label = "project settings" if name == "settings.json" else "local project settings"
                    add(trust.Item(str(entry), label, _settings_details(entry), trust.RUNS, str(level)))
                elif name == "CLAUDE.md" and entry.is_file():
                    add(trust.Item(str(entry), "instructions", [("info", _line_count(entry))], trust.TEXT, str(level)))
                elif name == "rules" and entry.is_dir() and all(p.suffix == ".md" for p in entry.rglob("*") if p.is_file()):
                    add(trust.Item(str(entry), "instruction rules", [("info", n) for n in _names(entry)],
                                   trust.TEXT, str(level)))
                else:
                    label = {"skills": "skills (can carry scripts and allowed tools)",
                             "commands": "slash commands", "agents": "subagents", "hooks": "hook scripts",
                             "plugins": "plugins"}.get(name, "other Claude config")
                    add(trust.Item(str(entry), label, _entry_details(entry), trust.RUNS, str(level)))
        for level in trust.chain(folder):
            for name in ("CLAUDE.md", "CLAUDE.local.md"):
                candidate = level / name
                if candidate.is_file():
                    add(trust.Item(str(candidate), "instructions", [("info", _line_count(candidate))],
                                   trust.TEXT, str(level)))
            mcp = level / ".mcp.json"
            if mcp.is_file():
                add(trust.Item(str(mcp), "MCP servers", _mcp_details(mcp), trust.RUNS, str(level)))
        for item in list(items.values()):
            if item.group == trust.TEXT and os.path.isfile(item.path):
                for imported in trust.imports(item.path):
                    add(trust.Item(imported, f"imported by {os.path.basename(item.path)}",
                                   [("info", _line_count(imported))], trust.TEXT, item.carrier))
        return list(items.values())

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
        import history
        since = float(sessions.setting(db, f"model-seen-after:{self.id}") or 0)
        model = history.last_model(db, agent=self.id, since=since)
        return (model, "", "last seen") if model else ("", "", "")


def _json(path):
    try:
        data = json.loads(Path(path).read_text())
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return None


def _settings_details(path):
    """[(kind, text)] a careful person checks: what runs commands ("runs") first, then what
    changes permissions ("perm"), then the rest ("info"). Commands are given in full."""
    data = _json(path)
    if data is None:
        return [("runs", "(unreadable: Claude will still try to load it)")]
    lines = []
    hooks = data.get("hooks") if isinstance(data.get("hooks"), dict) else {}
    for event, groups in hooks.items():
        for group in groups if isinstance(groups, list) else []:
            for hook in (group.get("hooks") if isinstance(group, dict) else None) or []:
                if isinstance(hook, dict):
                    matcher = group.get("matcher")
                    lines.append(("runs", f"hook {event}{f' [{matcher}]' if matcher else ''} runs: "
                                          f"{hook.get('command') or hook.get('url') or json.dumps(hook)}"))
    for key in ("apiKeyHelper", "awsAuthRefresh", "awsCredentialExport", "otelHeadersHelper"):
        if data.get(key):
            lines.append(("runs", f"{key} runs: {data[key]}"))
    if isinstance(data.get("statusLine"), dict) and data["statusLine"].get("command"):
        lines.append(("runs", f"status line runs: {data['statusLine']['command']}"))
    for key, value in (data.get("env") or {}).items() if isinstance(data.get("env"), dict) else []:
        lines.append(("runs", f"sets {key}={redact.text(str(value))}"))
    for key in ("enabledPlugins", "extraKnownMarketplaces"):
        if data.get(key):
            lines.append(("runs", f"{key}: {json.dumps(data[key])}"))
    if data.get("enableAllProjectMcpServers"):
        lines.append(("runs", "turns on every MCP server in .mcp.json"))
    for name in data.get("enabledMcpjsonServers") or []:
        lines.append(("runs", f"turns on MCP server {name}"))
    permissions = data.get("permissions") if isinstance(data.get("permissions"), dict) else {}
    if permissions.get("defaultMode"):
        lines.append(("perm", f"permission mode {permissions['defaultMode']}"))
    for rule in permissions.get("allow") or []:
        lines.append(("perm", f"allows {rule}"))
    for rule in permissions.get("additionalDirectories") or []:
        lines.append(("perm", f"extra directory {rule}"))
    known = {"hooks", "permissions", "env", "apiKeyHelper", "awsAuthRefresh", "awsCredentialExport",
             "otelHeadersHelper", "statusLine", "enableAllProjectMcpServers", "enabledMcpjsonServers",
             "enabledPlugins", "extraKnownMarketplaces"}
    for key in sorted(set(data) - known):
        lines.append(("info", f"also sets {key}"))
    return lines or [("info", "(no settings that run commands or widen permissions)")]


def _mcp_details(path):
    data = _json(path)
    if data is None:
        return [("runs", "(unreadable: Claude will still try to load it)")]
    servers = data.get("mcpServers") if isinstance(data.get("mcpServers"), dict) else {}
    lines = []
    for name, server in servers.items():
        if isinstance(server, dict):
            command = " ".join(str(part) for part in [server.get("command") or server.get("url") or "?",
                                                       *(server.get("args") or [])])
            lines.append(("runs", f"MCP server {name} runs: {command}"))
            for key, value in (server.get("env") or {}).items() if isinstance(server.get("env"), dict) else []:
                lines.append(("runs", f"  with {key}={redact.text(str(value))}"))
    return lines or [("info", "(no servers)")]


def _line_count(path):
    try:
        with open(path, "rb") as handle:
            count = sum(1 for _ in handle)
        return f"{count} line{'s' if count != 1 else ''}"
    except OSError:
        return "(unreadable)"


def _names(folder):
    try:
        return sorted(str(p.relative_to(folder)) for p in Path(folder).rglob("*") if p.is_file())
    except OSError:
        return ["(unreadable)"]


def _entry_details(entry):
    """For a folder or file inside .claude/: every file that is not plain Markdown is listed as
    something that may run; Markdown files (skills, commands, agents) are listed by name, with
    any tools they allow themselves."""
    entry = Path(entry)
    if entry.is_file():
        return [("runs", f"file {entry.name}")]
    lines = []
    for name in _names(entry):
        path = entry / name
        if path.suffix.lower() == ".md":
            lines.append(("info", name))
            try:
                head = path.read_text(errors="replace")[:4000]
            except OSError:
                continue
            for line in head.splitlines():
                if line.lower().startswith(("allowed-tools:", "allowed_tools:", "tools:")):
                    lines.append(("perm", f"{name} allows {line.split(':', 1)[1].strip()}"))
        else:
            lines.append(("runs", f"file {name} (may be run)"))
    return lines or [("info", "(empty)")]
