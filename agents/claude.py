"""Claude Code behind the adapter interface. Everything Claude-specific is here.

Interactive turn: claude -p --verbose --output-format stream-json --include-partial-messages
                  --input-format stream-json --replay-user-messages
                  [--model M] [--effort E] (--session-id | --resume) ID
                  The message is one JSON user line on stdin, which stays open while the turn
                  runs: one more such line is a message he sends mid-run (Turn.steer). Measured
                  (claude 2.1.332): it is handed to the model when the running tool ends, its echo
                  comes back as a user line then, and the turn's one result comes at the end.
                  stdin is closed at that result, so the process ends as before.
Native terminal:  claude (--session-id | --resume) ID
Sessions: a new conversation is a UUID we choose; the first turn passes it with
--session-id, later ones with --resume. If Claude says the id is missing, or already
in use, the turn is retried once with the other flag.
Usage: the stream's rate_limit_event lines (`utilization` is a 0-1 fraction per the
CLI's own schema); known only after a turn.
"""

from collections import deque
from concurrent.futures import Future
import json
import os
import re
from pathlib import Path
import stat
import subprocess
import threading
import uuid

from agents.base import (PROBE_VERSION, AgentAdapter, Capabilities, Compacted, Compacting, Context, ContextWindow, Done, Error, Hook, Model, Notice, ProtocolMismatch, Steered,
                         Text, TextDelta, Tool, Usage, event_label, first_error_line, mcp_metadata, model_options, neutral_folder, no, short_path,
                         option_help, token_counts, token_total, tool_path, tool_reads, valid_token_count, yes)
from quoted_text import quote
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


def claude_token_counts(counts):
    return token_counts(counts, ("input_tokens", "cache_creation_input_tokens", "cache_read_input_tokens"),
                        "output_tokens")


class Parser:
    """Claude's stream-json lines into the common events."""

    permission_notice = ("Interactive turns cannot ask for permission. "
                         "Open the agent natively (ctrl+t) to approve tools.")
    token_usage = None
    # Claude's hooks reference distinguishes an exit-2 veto from JSON decisions.
    # SessionStart, for example, can fail but cannot block the session.
    EXIT_VETO = frozenset(("PreToolUse", "UserPromptSubmit", "UserPromptExpansion", "PreSkillShellCommand",
                           "Stop", "SubagentStop", "TeammateIdle", "TaskCreated", "TaskCompleted", "ConfigChange",
                           "PostToolBatch", "PreCompact", "PreModelSwitch", "Elicitation", "ElicitationResult"))
    JSON_VETO = EXIT_VETO | {"PostToolUse", "PostToolUseFailure"}

    def __init__(self, session_id, workspace, forked=False):
        self.session_id = session_id
        self.workspace = workspace
        self.forked = forked
        self.forked_session = None
        self.checkpoint = None
        self.streamed = set()      # message ids whose text came as deltas
        self.shown_errors = set()
        self.tools = {}
        self.mcp = {}
        self.tool_skills = {}
        self.hook_blocks = {}
        self.seen_hooks = set()
        self.started_hooks = set()
        self.unpaired_blocks = {}
        self.missing_session = False
        self.message_usage = {}
        self.turn_tokens = 0
        self.compact_boundaries = set()

    @property
    def hold(self):
        """Hold events back while a session-id retry is still possible."""
        return self.missing_session

    def feed(self, event):
        kind = event.get("type")
        subtype = event.get("subtype")
        reported = event.get("session_id")
        if reported not in (None, self.session_id):
            if not self.forked or self.forked_session not in (None, reported):
                raise ProtocolMismatch("Claude returned a different session ID.")
            try:
                self.forked_session = self.session_id = str(uuid.UUID(reported))
            except (ValueError, TypeError):
                raise ProtocolMismatch("Claude returned an invalid forked session ID.") from None
        if kind == "system" and subtype in ("status", "compact_boundary"):
            return self._compaction(event)
        if event.get("session_id") not in (None, self.session_id):
            raise ProtocolMismatch("Claude returned a different session ID.")
        if kind == "system" and subtype == "init" and event.get("model"):
            return [Model(one_line(event["model"], 80))]
        if kind == "system" and subtype in ("hook_started", "hook_response"):
            return self._hook_report(event)
        if kind == "stream_event":
            stream = event.get("event") or {}
            if self.token_usage is not None:
                self._usage_step(stream, event.get("parent_tool_use_id"))
            return self._stream(stream)
        if kind == "assistant":
            return self._assistant(event)
        if kind == "user":
            return self._tool_results(event) + self._echo(event)
        if kind == "result":
            return self._result(event)
        if kind == "rate_limit_event":
            observations = usage_from(event.get("rate_limit_info"))
            return [Usage(observations)] if observations else []
        return []

    def _hook_event(self, hook, *, started=False):
        # A blocked call can appear twice, once as a hook_response keyed by hook_id
        # and again as a tool_result keyed by tool_use_id. Match the reported text
        # and target one-to-one so repeated invocations of the same hook still count.
        identity = (hook.id, hook.tool_id)
        if identity in self.seen_hooks:
            return []
        if started:
            if hook.id in self.started_hooks:
                return []
            self.started_hooks.add(hook.id)
            return [hook]
        self.seen_hooks.add(identity)
        if hook.event == "PreToolUse" and hook.blocked and hook.tool and hook.message:
            key = hook.tool, hook.message
            unmatched = self.unpaired_blocks.setdefault(key, deque())
            if unmatched and bool(unmatched[0].id) != bool(hook.id):
                previous = unmatched.popleft()
                hook.id = hook.id or previous.id
                hook.tool_id = hook.tool_id or previous.tool_id
            else:
                unmatched.append(hook)
        return [hook]

    def _hook_report(self, event):
        kind = event_label(event.get("hook_event"))
        hook_id = event.get("hook_id")
        outcome = event.get("outcome")
        if not kind or not isinstance(hook_id, str) or not hook_id:
            return []
        name = event_label(event.get("hook_name"), None)
        tool = ""
        if kind in ("PreToolUse", "PostToolUse", "PostToolUseFailure", "PermissionRequest"):
            prefix = kind + ":"
            if name.startswith(prefix) and re.fullmatch(r"[\w.-]+", name[len(prefix):]):
                tool = name[len(prefix):]
        if event["subtype"] == "hook_started":
            return self._hook_event(Hook(kind, tool, None, "", id=hook_id), started=True)
        if outcome not in ("success", "error", "cancelled"):
            return []
        output = event.get("stdout") or event.get("output")
        decision = {}
        if isinstance(output, str) and output.lstrip().startswith("{"):
            try:
                structured = json.loads(output)
                if isinstance(structured, dict):
                    decision = structured
            except (ValueError, RecursionError):
                pass
            output = ""  # Hook output can contain context, edited arguments or credentials.
        specific = decision.get("hookSpecificOutput")
        if not isinstance(specific, dict) or specific.get("hookEventName") != kind:
            specific = {}
        permission = specific.get("decision") if kind == "PermissionRequest" else None
        permission = permission if isinstance(permission, dict) else {}
        code = event.get("exit_code")
        refused_exit = code == 2 and kind in self.EXIT_VETO or kind == "WorktreeCreate" and type(code) is int and code != 0
        refused_decision = kind in self.JSON_VETO and decision.get("decision") == "block"
        refused_action = kind in ("Elicitation", "ElicitationResult") and specific.get("action") in ("decline", "cancel")
        refused_tool = (kind in ("PreToolUse", "PreModelSwitch", "PreSkillShellCommand")
                        and specific.get("permissionDecision") == "deny")
        blocked = refused_exit or refused_decision or refused_action or refused_tool or permission.get("behavior") == "deny"
        if outcome == "cancelled":
            blocked = None
        message = (specific.get("permissionDecisionReason") or permission.get("message") or decision.get("reason")
                   or decision.get("systemMessage") or event.get("stderr"))
        if kind == "UserPromptSubmit":
            context = specific.get("additionalContext") or output
            if not message and not blocked and outcome == "success" and isinstance(context, str) and context.strip():
                message = "Added context to the prompt."
        else:
            message = message or output
        return self._hook_event(Hook(kind, tool, blocked, event_label(message, None), id=hook_id))

    def _mcp_use(self, block, *, complete):
        name = block.get("name")
        if isinstance(name, str) and name.startswith("mcp__"):
            server, _, tool = name[5:].partition("__")
            data = mcp_metadata(server, tool, block.get("input") if complete else None)
            self.mcp[block["id"]] = data
            return data

    def _usage_step(self, stream, parent):
        """One usage snapshot per completed model message, even when it had several content blocks."""
        kind = stream.get("type")
        if kind == "message_start":
            counts = (stream.get("message") or {}).get("usage")
            self.message_usage[parent] = dict(counts) if isinstance(counts, dict) else {}
        elif kind == "message_delta" and parent in self.message_usage:
            counts = stream.get("usage")
            if isinstance(counts, dict):
                self.message_usage[parent].update(counts)
        elif kind == "message_stop":
            counts = self.message_usage.pop(parent, {})
            total = token_total(*claude_token_counts(counts))
            if total is not None and valid_token_count(self.turn_tokens + total):
                self.turn_tokens += total
                self.token_usage(self.turn_tokens)

    def _compaction(self, event):
        marker = event.get("uuid")
        if event.get("session_id") != self.session_id or not isinstance(marker, str):
            return []
        try:
            marker = uuid.UUID(marker)
        except ValueError:
            return []
        if event["subtype"] == "status":
            status = event.get("status")
            if status == "compacting":
                return [Compacting(True)]
            if ("status" in event and status is None
                    and ("permissionMode" not in event or "compact_result" in event)):
                return [Compacting(False)]
            return []
        metadata = event.get("compact_metadata")
        if not isinstance(metadata, dict) or marker in self.compact_boundaries:
            return []
        trigger, before, after = (metadata.get(key) for key in ("trigger", "pre_tokens", "post_tokens"))
        if trigger not in ("auto", "manual"):
            return []
        self.compact_boundaries.add(marker)
        self.context_used = None      # the last request before this boundary is no longer current
        return [Compacting(False), Compacted(trigger, before, after, str(marker))]

    def _stream(self, stream):
        kind = stream.get("type")
        if kind == "message_start":
            self.message_id = (stream.get("message") or {}).get("id")
        elif kind == "content_block_start":
            block = stream.get("content_block") or {}
            if block.get("type") == "tool_use" and block.get("id"):
                self.tools[block["id"]] = block.get("name", "tool")
                return [Tool(block["id"], event_label(block.get("name", "tool"), 60),
                             mcp=self._mcp_use(block, complete=False))]
        elif kind == "content_block_delta":
            delta = stream.get("delta") or {}
            if delta.get("type") == "text_delta" and delta.get("text"):
                self.streamed.add(getattr(self, "message_id", None))
                return [TextDelta(delta["text"])]    # cleaned as a stream in Turn.events
        return []

    def _assistant(self, event):
        message = event.get("message") or {}
        marker = event.get("uuid")
        if isinstance(marker, str):
            try:
                self.checkpoint = str(uuid.UUID(marker))
            except ValueError:
                pass
        out = []
        reading = None
        counts = message.get("usage") or {}
        if (isinstance(counts, dict) and "input_tokens" in counts
                and event.get("parent_tool_use_id") is None):
            # One request's context: the last assistant event of the turn is the one that counts.
            used, _ = claude_token_counts(counts)
            self.context_used = used
            if used:
                reading = Context(used, None)
        failed = event.get("error") or message.get("isApiErrorMessage") or event.get("isApiErrorMessage")
        for block in message.get("content") or []:
            if not isinstance(block, dict):
                continue
            if block.get("type") == "text" and block.get("text"):
                text = clean(block["text"])
                if failed:                  # kept whole: the screen shortens it, the log keeps it
                    self.shown_errors.add(one_line(text, 8000))
                    out.append(Error(one_line(text, 8000)))
                else:
                    out.append(Text(text))
            elif block.get("type") == "tool_use" and block.get("id"):
                name = block.get("name", "tool")
                self.tools[block["id"]] = name
                data = block.get("input")
                if mcp := self._mcp_use(block, complete=True):
                    out.append(Tool(block["id"], event_label(name, 60), mcp["arguments"], mcp=mcp,
                                    read_paths=tool_reads(name, data, self.workspace)))
                    continue
                paths, command = (), None
                if isinstance(data, dict):
                    if name in ("Edit", "Write", "MultiEdit", "NotebookEdit"):
                        path = tool_path(data.get("file_path") or data.get("notebook_path")
                                         or data.get("path"), self.workspace)
                        if path:
                            paths = ((path, "written" if name == "Write" else "changed"),)
                    elif name == "Bash" and isinstance(data.get("command"), str):
                        command = data["command"]
                    elif name == "Skill" and isinstance(data.get("skill"), str):
                        self.tool_skills[block["id"]] = data["skill"]
                summary = one_line(redact.command(command), 400) if command else summarize_input(
                    name, data, self.workspace)
                out.append(Tool(block["id"], one_line(name, 60), summary,
                                command=command, file_paths=paths,
                                read_paths=tool_reads(name, data, self.workspace)))
        return out + ([reading] if reading is not None else [])

    def _tool_results(self, event):
        content = (event.get("message") or {}).get("content")
        out = []
        for block in content if isinstance(content, list) else []:
            if isinstance(block, dict) and block.get("type") == "tool_result":
                tool_id = block.get("tool_use_id", "")
                if tool_id not in self.tools:
                    out.append(Tool(tool_id, "result without a start", state="unknown",
                                    mcp=mcp_metadata("", "")))
                    continue
                output = clean(result_text(block.get("content")))
                failed = bool(block.get("is_error"))
                tool_name = self.tools.get(tool_id)
                prefix = f"PreToolUse:{tool_name} hook error:"
                hook_blocked = bool(failed and tool_name and output.startswith(prefix))
                mcp = self.mcp.get(tool_id)
                if hook_blocked:
                    reason = output[len(prefix):].strip()
                    self.hook_blocks[tool_id] = event_label(reason, None) if mcp else reason
                    # An MCP result can contain arbitrary text. Only a separate
                    # permission denial establishes that its tool never ran.
                    if mcp:
                        hook_blocked = False
                    else:
                        out.extend(self._hook_event(Hook("PreToolUse", event_label(tool_name, None), True,
                                                         event_label(reason, None), tool_id=tool_id)))
                skill = self.tool_skills.pop(tool_id, None)
                out.append(Tool(tool_id, event_label(self.tools.get(tool_id), None),
                                state="error" if failed else "ok", output="" if mcp else output, mcp=mcp,
                                skill=None if failed else skill, hook_blocked=hook_blocked,
                                output_seen=block.get("content") is not None))
        return out

    @staticmethod
    def _echo(event):
        """--replay-user-messages: a message of his shown again when Claude takes it (the first
        one, and one steered mid-run). Turn tells them apart."""
        content = (event.get("message") or {}).get("content")
        if isinstance(content, str):
            return [Steered(content, "echo")] if content else []
        texts = [block.get("text") or "" for block in content if isinstance(block, dict)
                 and block.get("type") == "text"] if isinstance(content, list) else []
        return [Steered("".join(texts), "echo")] if any(texts) else []

    def _permission_denials(self, denials):
        out = []
        blocked = {}
        for denial in denials:
            tool_id = denial.get("tool_use_id", "")
            if tool_id in self.hook_blocks:
                reason = blocked[tool_id] = self.hook_blocks[tool_id]
                if mcp := self.mcp.get(tool_id):
                    name = event_label(self.tools.get(tool_id), None)
                    out.extend(self._hook_event(Hook("PreToolUse", name, True, reason, tool_id=tool_id)))
                    out.append(Tool(tool_id, name, state="error", hook_blocked=True, mcp=mcp))
                continue
            name = denial.get("tool_name") or self.tools.get(tool_id, "tool")
            mcp = self.mcp.get(tool_id) or self._mcp_use({"id": tool_id, "name": name,
                                                          "input": denial.get("tool_input")}, complete=True)
            out.append(Tool(tool_id, event_label(name, 60), state="denied", mcp=mcp,
                            output="Permission denied"))
        if any(isinstance(event, Tool) and event.state == "denied" for event in out):
            out.append(Notice(self.permission_notice))
        if blocked:
            reasons = list(dict.fromkeys(blocked.values()))
            reason = quote(reasons[0], inline=True, limit=160 + 2)[1:-1].replace('"', "'")
            more = f" and {len(reasons) - 1} more" if len(reasons) > 1 else ""
            noun = "command" if len(blocked) == 1 else "commands"
            # The fixed words come first: masking a secret at the cut end of the hook's text can take
            # everything after it on the line.
            out.append(Notice(f"Your hook blocked {len(blocked)} {noun}. Nothing is waiting for approval. "
                              f'The hook said: "{reason}"{more}', "xframe"))
        return out

    def _result(self, event):
        errors = event.get("errors") or []
        text = " ".join(map(str, errors)) if isinstance(errors, list) else str(errors)
        if "No conversation found with session ID" in text:
            self.missing_session = True
        out = self._permission_denials(event.get("permission_denials") or [])
        if event.get("is_error"):
            message = one_line(event.get("result") or text or "The turn failed.", 8000)
            if message not in self.shown_errors:
                out.append(Error(message))
        model_usage = event.get("modelUsage")
        windows = {}
        if isinstance(model_usage, dict):
            for model, entry in model_usage.items():
                size = entry.get("contextWindow") if isinstance(entry, dict) else None
                if valid_token_count(size) and size > 0:
                    windows[model] = size
                    out.append(ContextWindow(one_line(model, 80), size))
        if windows and getattr(self, "context_used", None):
            out.append(Context(self.context_used, max(windows.values())))
        tokens_in, tokens_out = claude_token_counts(event.get("usage"))
        seconds = event.get("duration_ms")
        out.append(Done(ok=not event.get("is_error"),
                        seconds=seconds / 1000 if isinstance(seconds, (int, float)) else None,
                        cost=usage.number(event.get("total_cost_usd")),
                        tokens_in=tokens_in, tokens_out=tokens_out))
        return out


class Claude(AgentAdapter):
    id = "claude"
    name = "Claude Code"
    colour = "#ffa94d"       # orange
    colour_slot = 3
    tab_position = 1         # the right tab
    program_name = "claude"
    login_args = "auth login"
    worker_usage = "Claude: checked at the end of each model message and when the try ends"
    short_name = "Claude"
    models_from = "initialize"

    # -- model names: "claude-opus-4-8" is shown as "opus 4.8" ------------------------
    shows_default = True             # its Default entry is shown as "default · opus 5.5"
    SCAN_FILES = 5000                # the session records read for the versions in use, newest first
    SCAN_DAYS = 30
    SCAN_SECONDS = 15                # then it stops and keeps what it found
    SCAN_CHUNK = 1 << 20             # a big record is read a piece at a time, never whole
    MODEL_PROBE_TIMEOUT = 3
    MODEL_NAME = re.compile(r"[A-Za-z0-9][A-Za-z0-9._\-:\[\]]{0,99}\Z")
    MODEL_ROWS = 200

    def __init__(self):
        super().__init__()
        self.known_versions = []     # full names found in Claude Code's own records (scan_versions)
        self.alias_seen = {}         # alias -> the full name Claude Code reported for it

    @staticmethod
    def parse_model(name):
        """("opus", 4, 8, "[1m]") for a full model name; a snapshot date is dropped."""
        match = re.fullmatch(r"claude-([a-z]+)-(\d+)-(\d+)(?:-\d{8})?(\[[^\]]*\])?", name or "")
        if not match:
            return None
        return match.group(1), int(match.group(2)), int(match.group(3)), match.group(4) or ""

    def canonical(self, name):
        parsed = self.parse_model(name)
        if parsed is None:
            return name
        family, major, minor, extra = parsed
        return f"claude-{family}-{major}-{minor}{extra}"

    def display_model(self, name):
        """Family and version: "claude-opus-4-8" -> "opus 4.8"; an alias or an unknown shape as it is."""
        parsed = self.parse_model(name)
        if parsed is None:
            single = re.fullmatch(r"claude-([a-z]+)-(\d+)(\[[^\]]*\])?", name or "")
            if single:
                return f"{single.group(1)} {single.group(2)}" + (f" {single.group(3)}" if single.group(3) else "")
            return name
        family, major, minor, extra = parsed
        return f"{family} {major}.{minor}" + (f" {extra}" if extra else "")

    def versions_by_family(self):
        """{family: [full names, newest first]} from the records, one per version."""
        out = {}
        for name in {self.canonical(n) for n in self.known_versions}:
            parsed = self.parse_model(name)
            if parsed is not None:
                out.setdefault(parsed[0], []).append(name)
        for family, names in out.items():
            names.sort(key=lambda n: self.parse_model(n)[1:3], reverse=True)
        return out

    def program_models(self):
        """The compact ordered model facts from initialize, or () when that request failed."""
        try:
            rows = self._facts.get(self.executable, {}).get("models") or ()
        except (FileNotFoundError, AttributeError):
            return ()
        return tuple(row for row in rows if isinstance(row, dict))

    def alias_version(self, alias):
        """The full name an alias stands for: what Claude Code reported for it when XFRAME used
        it, else the newest version of that family in its records; None when not known."""
        if alias in self.alias_seen:
            return self.canonical(self.alias_seen[alias])
        for row in self.program_models():
            if row.get("value") == alias:
                return self.canonical(row.get("resolvedModel"))
        found = self.versions_by_family().get(alias)
        return found[0] if found else None

    def model_label(self, value):
        """A row of the model list: an alias with its version when known ("opus 5.5")."""
        if value and not value.startswith("claude-"):
            known = self.alias_version(value)
            return self.display_model(known) if known else value
        return self.display_model(value)

    def model_rows(self, aliases):
        """The list after Default: initialize order, then every record-only version. Without
        initialize facts, retain the help aliases plus record versions. Never return twins."""
        program = self.program_models()
        if program:
            rows = []
            taken = set()
            for row in program:
                value = row.get("value")
                if value == "default":
                    continue
                identity = self.canonical(row.get("resolvedModel") or value)
                if identity in taken:
                    continue
                rows.append(value)
                taken.add(identity)
            families = self.versions_by_family()
            order = [a for a in aliases if a in families] + sorted(f for f in families if f not in aliases)
            for family in order:
                for name in families[family]:
                    identity = self.canonical(name)
                    if identity not in taken:
                        rows.append(name)
                        taken.add(identity)
            return rows

        rows = list(aliases)
        taken = {self.alias_version(a) for a in aliases} - {None}
        families = self.versions_by_family()
        order = [a for a in aliases if a in families] + sorted(f for f in families if f not in aliases)
        for family in order:
            rows += [name for name in families[family] if name not in taken]
        return rows

    def same_model(self, chosen, running):
        """The alias "opus" is the model it stands for ("claude-opus-5-5", see alias_version);
        "claude-opus-4-8" is not "opus" then. Unknown: the family decides."""
        if not chosen or not running:
            return False
        if self.canonical(chosen) == self.canonical(running):
            return True
        for alias, full in ((chosen, running), (running, chosen)):
            if not alias.startswith("claude-") and full.startswith("claude-"):
                known = self.alias_version(alias)
                if known:
                    return self.canonical(full) == known
                parsed = self.parse_model(full)
                return parsed is not None and parsed[0] == alias
        return False

    def short_model(self, model):
        """On a crowded line: family and version ("opus 4.8"); never cut."""
        return self.display_model(model)

    @classmethod
    def scan_versions(cls, config_dir=None):
        """Read only: the "claude-..." model names in Claude Code's own session records
        (projects/**/*.jsonl) changed in the last SCAN_DAYS days, newest first, each read whole
        a piece at a time, by a plain byte search; after SCAN_SECONDS it stops with what it has.
        A record that vanishes or cannot be read is passed over."""
        import time
        root = Path(config_dir or os.environ.get("CLAUDE_CONFIG_DIR") or Path.home() / ".claude") / "projects"
        cutoff = time.time() - cls.SCAN_DAYS * 86400
        deadline = time.monotonic() + cls.SCAN_SECONDS
        found = []
        try:
            for path in root.glob("**/*.jsonl"):
                try:
                    changed = path.stat().st_mtime
                except OSError:
                    continue
                if changed >= cutoff:
                    found.append((changed, path))
                if time.monotonic() > deadline:
                    break
        except OSError:
            pass                                    # a folder gone during the walk: keep the rest
        names = set()
        pattern = re.compile(rb'"model"\s*:\s*"(claude-[a-z]+-[0-9][0-9a-z.\-]*(?:\[[^\]"]{1,10}\])?)"')
        for _, path in sorted(found, reverse=True)[:cls.SCAN_FILES]:
            if time.monotonic() > deadline:
                break
            try:
                with open(path, "rb") as handle:
                    tail = b""
                    while time.monotonic() <= deadline:
                        chunk = handle.read(cls.SCAN_CHUNK)
                        if not chunk:
                            break
                        data = tail + chunk
                        names.update(m.decode("ascii", "replace") for m in pattern.findall(data))
                        tail = data[-256:]          # a name cut between two pieces is found whole
            except OSError:
                continue
        return sorted(names)

    def probe(self, path, cwd):
        cached = self.__dict__.get("_cached_probe_facts", {}).get(path, {})
        skip_models = (cached.get("probe") == PROBE_VERSION
                       and cached.get("models_unavailable") == cached.get("version"))
        models = None if skip_models else self._start_model_probe(path, cwd)

        def output(*args):
            return self.clean_output(subprocess.check_output(
                [path, *args], stderr=subprocess.STDOUT, cwd=cwd, env=self.process_env(),
                stdin=subprocess.DEVNULL, text=True, timeout=self.probe_timeout))
        version = output("--version").strip().splitlines()[-1]
        help_text = output("--help")
        facts = {"version": version.removesuffix(" (Claude Code)").strip(),
                 "hook_events": bool(option_help(help_text, "--include-hook-events")),
                 "autocompact": bool(re.search(r"(?m)^[ \t]*(?:-\w, )?--autocompact(?=[\s=]|$)", help_text)),
                 "sessions": "--session-id" in help_text and "--resume" in help_text,
                 "stream": all(flag in help_text for flag in ("stream-json", "--include-partial-messages",
                                                              "--print", "--input-format",
                                                              "--replay-user-messages")),
                 **model_options(help_text)}
        if skip_models and facts["version"] == cached.get("version"):
            facts["models_unavailable"] = facts["version"]
        else:
            models = models or self._start_model_probe(path, cwd)
            if models.done():
                self._apply_model_result(facts, facts["version"], self._model_result(models))
            else:
                self._pending_model_probe = path, facts["version"], models
        return facts

    def _start_model_probe(self, path, cwd):
        future = Future()

        def run():
            try:
                future.set_result(self.initialize_models(path, cwd))
            except Exception as exc:
                future.set_exception(exc)

        threading.Thread(target=run, name="claude-models", daemon=True).start()
        return future

    @staticmethod
    def _model_result(future):
        try:
            return future.result()
        except Exception:
            return []

    @staticmethod
    def _apply_model_result(facts, version, models):
        facts.pop("models", None)
        facts.pop("models_unavailable", None)
        if models:
            facts["models"] = models
        else:
            facts["models_unavailable"] = version

    def probe_now(self, path=None, near=None):
        facts = super().probe_now(path, near)
        pending = self.__dict__.pop("_pending_model_probe", None)
        if pending is not None:
            pending_path, version, future = pending

            def finished(answer):
                models = self._model_result(answer)
                current = self._facts.get(pending_path)
                if current is not None and current.get("version") == version:
                    self._apply_model_result(current, version, models)
                    self._cache_probe_facts(pending_path, current)

            future.add_done_callback(finished)
        elif not facts.get("error"):
            threading.Thread(target=self._cache_probe_facts,
                             args=((path or self.executable), facts),
                             name="claude-model-cache", daemon=True).start()
        return facts

    def initialize_models(self, path, cwd):
        """Ask Claude Code's local controller for its picker rows. This is optional probe data:
        old builds and every malformed, failed, or slow answer silently leave it absent."""
        request = json.dumps({"type": "control_request", "request_id": "init-1",
                              "request": {"subtype": "initialize"}}, separators=(",", ":")) + "\n"
        try:
            result = subprocess.run(
                [path, "-p", "--input-format", "stream-json", "--output-format", "stream-json",
                 "--verbose", "--no-session-persistence"],
                input=request, capture_output=True, cwd=cwd, env=self.process_env(), text=True,
                timeout=self.MODEL_PROBE_TIMEOUT)
            lines = [line for line in result.stdout.splitlines() if line.strip()]
            if result.returncode or len(lines) != 1:
                return []
            packet = json.loads(lines[0])
            response = packet.get("response")
            if (packet.get("type") != "control_response" or not isinstance(response, dict)
                    or response.get("subtype") != "success" or response.get("request_id") != "init-1"
                    or not isinstance(response.get("response"), dict)):
                return []
            models = response["response"].get("models")
            if not isinstance(models, list) or not models:
                return []
            compact = []
            for model in models:
                if len(compact) >= self.MODEL_ROWS:
                    break
                if not isinstance(model, dict):
                    continue
                value, resolved = model.get("value"), model.get("resolvedModel")
                if (not isinstance(value, str) or self.MODEL_NAME.fullmatch(value) is None
                        or not isinstance(resolved, str) or self.MODEL_NAME.fullmatch(resolved) is None):
                    continue
                row = {"value": value, "resolvedModel": resolved}
                if "supportedEffortLevels" in model:
                    levels = model["supportedEffortLevels"]
                    if isinstance(levels, list):
                        accepted = [level for level in levels
                                    if isinstance(level, str) and self.MODEL_NAME.fullmatch(level)]
                        if accepted:
                            row["supportedEffortLevels"] = accepted
                compact.append(row)
            return compact
        except (OSError, subprocess.SubprocessError, TypeError, ValueError):
            return []

    @staticmethod
    def aliases(facts):
        """The initialize aliases in program order. Fall back to help aliases plus haiku."""
        models = facts.get("models") or ()
        if models:
            found = [row["value"] for row in models
                     if row.get("value") != "default" and not row.get("value", "").startswith("claude-")]
            return tuple(found)
        found = list(facts.get("model_aliases") or ())
        if facts.get("model_flag") and found and "haiku" not in found:
            found.append("haiku")
        return tuple(found)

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
            compact_limit_supported=facts.get("autocompact"),
            model_aliases=self.aliases(facts),
            effort_levels=tuple(facts.get("effort_levels") or ()) if facts.get("effort_flag") else ())

    def compact_options(self, limit):
        return ("--autocompact", str(limit)) if limit else ()

    def _program_effort_levels(self, model):
        value = model or "default"
        canonical = self.canonical(value)
        for row in self.program_models():
            if row.get("value") == value or self.canonical(row.get("resolvedModel")) == canonical:
                return tuple(row.get("supportedEffortLevels") or ())
        return None

    def effort_levels_for(self, model, caps):
        levels = self._program_effort_levels(model)
        return caps.effort_levels if levels is None else levels

    def start_session(self, workspace, title):
        """Claude takes the id we give it on the first turn (--session-id)."""
        return str(uuid.uuid4())

    def fork_session(self, native_id, checkpoint, workspace, title):
        if not checkpoint:
            return self.start_session(workspace, title)
        candidate = str(uuid.uuid4())
        self.__dict__.setdefault("_edit_forks", {})[candidate] = (native_id, checkpoint)
        return candidate

    def turn_argv(self, native_id, fresh, prompt, model=None, effort=None):
        argv = [self.executable, "-p", "--verbose", "--output-format", "stream-json",
                "--include-partial-messages", "--input-format", "stream-json", "--replay-user-messages"]
        if self._facts.get(argv[0], {}).get("hook_events"):
            argv.append("--include-hook-events")
        if model:
            argv += ["--model", model]
        levels = self._program_effort_levels(model)
        if levels is not None and effort not in levels:
            effort = None
        if effort:
            argv += ["--effort", effort]
        fork = self.__dict__.get("_edit_forks", {}).get(native_id)
        if fork:
            old, checkpoint = fork
            argv += ["--resume", old, "--resume-session-at", checkpoint, "--fork-session"]
        else:
            argv += ["--session-id" if fresh else "--resume", native_id]
        return argv               # the prompt goes on stdin (`claude -p` reads it there)

    prompt_on_stdin = True
    stdin_stream = True

    def stdin_message(self, text):
        return (json.dumps({"type": "user", "message": {"role": "user", "content": [{"type": "text", "text": text}]}})
                + "\n").encode("utf-8", "surrogateescape")
    # Measured (claude 2.1.331, -p stream-json, SIGTERM mid-reply): the session record keeps
    # the user message but none of the streamed reply.
    keeps_partial_reply = False

    def parser(self, native_id, workspace):
        return Parser(native_id, workspace, native_id in self.__dict__.get("_edit_forks", {}))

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
        return trust.agent_home("claude")

    def _state_file(self):
        directory = os.environ.get("CLAUDE_CONFIG_DIR")
        return Path(directory) / ".claude.json" if directory else Path.home() / ".claude.json"

    def account(self, workspace=None):
        """`claude auth status` (JSON): loggedIn, authMethod, subscriptionType. No turn is spent."""
        try:
            result = subprocess.run([self.executable, "auth", "status"], capture_output=True, text=True,
                                    env=self.process_env(), timeout=15, stdin=subprocess.DEVNULL, cwd=neutral_folder(workspace))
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
        """What Claude can load because of where it runs: every `.claude/` (all of its
        contents), CLAUDE.md, CLAUDE.local.md and `.mcp.json` in every level trust.levels gives
        (the folder, every parent up to /, a worktree's main checkout, a submodule's
        superproject), and files pulled in with @import. Measured with claude 2.1.331
        (tools/reality_check.py, --levels): commands, agents and skills from every parent of a
        folder in no repository and from a worktree's main checkout, .mcp.json from every
        parent; listing more than that is on purpose. The home folder itself and Claude's
        config folder are the user's own."""
        folder = trust.real(path)
        config_dir = trust.real(self._config_dir())
        items = {}

        def add(item):
            if not trust.real(item.path).startswith(config_dir + os.sep) and item.path not in items:
                items[item.path] = item

        for level in trust.levels(folder):
            container, = trust.config_boxes(level, "claude")
            listed = trust.list_container(container)
            if listed is None:
                continue
            if isinstance(listed, str):           # a file, FIFO or unreadable folder named .claude
                add(trust.Item(str(container), "other Claude config", [("runs", listed)], trust.RUNS, str(level)))
                continue
            for entry in listed:
                name = entry.name
                if name in ("settings.json", "settings.local.json"):
                    label = "project settings" if name == "settings.json" else "local project settings"
                    add(trust.Item(str(entry), label, _settings_details(entry), trust.RUNS, str(level)))
                elif name == "CLAUDE.md" and entry.is_file():
                    add(trust.Item(str(entry), "instructions", [("info", _line_count(entry))], trust.TEXT, str(level)))
                elif name == "rules" and entry.is_dir() and _only_markdown(entry):
                    add(trust.Item(str(entry), "instruction rules", [("name", n) for n, _ in _names(entry)],
                                   trust.TEXT, str(level)))
                else:
                    label = {"skills": "skills (can carry scripts and allowed tools)",
                             "commands": "slash commands", "agents": "subagents", "hooks": "hook scripts",
                             "plugins": "plugins"}.get(name, "other Claude config")
                    add(trust.Item(str(entry), label, _entry_details(entry), trust.RUNS, str(level)))
        for level in trust.levels(folder):
            for candidate in trust.project_instructions(level, "claude", in_config=False):
                if candidate.is_file():
                    add(trust.Item(str(candidate), "instructions", [("info", _line_count(candidate))],
                                   trust.TEXT, str(level)))
            mcp = level / ".mcp.json"
            if mcp.is_file():
                add(trust.Item(str(mcp), "MCP servers", _mcp_details(mcp), trust.RUNS, str(level)))
            elif os.path.lexists(mcp):              # a FIFO, folder or broken link by that name
                add(trust.Item(str(mcp), "MCP servers", _entry_details(mcp), trust.RUNS, str(level)))
        for item in list(items.values()):
            if item.group == trust.TEXT and os.path.isfile(item.path):
                for imported in trust.imports(item.path):
                    add(trust.Item(imported, f"imported by {os.path.basename(item.path)}",
                                   [("info", _line_count(imported))], trust.TEXT, item.carrier))
        return list(items.values())

    # Settings that make a turn log in some other way than your own login (Claude's
    # settings docs: apiKeyHelper, env). Read as text from files you approved; nothing runs.
    LOGIN_ENV = {"ANTHROPIC_API_KEY": "an API key", "ANTHROPIC_AUTH_TOKEN": "an auth token",
                 "CLAUDE_CODE_OAUTH_TOKEN": "another account's token",
                 "CLAUDE_CODE_USE_BEDROCK": "Amazon Bedrock", "CLAUDE_CODE_USE_VERTEX": "Google Vertex",
                 "CLAUDE_CODE_USE_FOUNDRY": "Microsoft Foundry", "ANTHROPIC_BASE_URL": "another server"}

    def folder_view(self, folder):
        """The approved folder's own settings files, as text: a model, and a login other
        than yours (apiKeyHelper, an API key or another provider in env), with the file."""
        folder = trust.real(folder)
        found = [item for item in self.project_files(folder)
                 if item.label in ("project settings", "local project settings")]
        # The folder's own settings before a parent's, local before shared (Claude's precedence).
        found.sort(key=lambda i: (-len(trust.real(i.carrier)), i.label != "local project settings"))
        view = {}
        for item in found:
            data = _json(item.path) or {}
            where = os.path.relpath(item.path, folder)
            env = data.get("env") if isinstance(data.get("env"), dict) else {}
            model = data.get("model") or env.get("ANTHROPIC_MODEL")
            if model and "model" not in view:
                view["model"] = (one_line(str(model), 80), f"this folder's {where}")
            ways = (["apiKeyHelper"] if data.get("apiKeyHelper") else []) + \
                [words for key, words in self.LOGIN_ENV.items() if env.get(key)]
            if ways and "login" not in view:
                view["login"] = f"turns here log in with {', '.join(ways)} from this folder's {where}, not yours"
        return view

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

    def current_model(self, db, *, use_choices=True):
        """What the next turn really uses, with where it comes from: your choice in XFRAME
        (passed as --model), else ANTHROPIC_MODEL in the environment, else your own Claude
        settings (settings.json in Claude's config folder: "model", "effortLevel"), read
        only. Else nothing: Claude picks its default, known only once a turn reports it. A
        model seen in an earlier turn is history, never shown as the next turn's."""
        model, effort, source = super().current_model(db, use_choices=use_choices)
        own = _json(self._config_dir() / "settings.json") or {}
        own_effort = str(own.get("effortLevel") or "") if not effort else ""
        if model:
            return model, effort or own_effort, source
        if os.environ.get("ANTHROPIC_MODEL"):
            return one_line(os.environ["ANTHROPIC_MODEL"], 80), effort or own_effort, "environment"
        if own.get("model"):
            return one_line(str(own["model"]), 80), effort or own_effort, "your Claude settings"
        if effort or own_effort:
            return "", effort or own_effort, source or "your Claude settings"
        return "", "", ""

    unknown_model = "model unknown until the first turn"
    # Claude reports plan usage only inside a turn's stream (rate limit events).
    usage_note = "not known yet, Claude reports it after its first turn"


def _json(path):
    try:
        data = json.loads(trust.read_text(path, 16 << 20))
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return None


CLAUDE_SAFE_KEYS = {"model", "effortLevel", "outputStyle", "cleanupPeriodDays", "includeCoAuthoredBy",
                    "includeGitInstructions", "spinnerTipsEnabled", "$schema", "language", "alwaysThinkingEnabled",
                    "theme", "verbose"}


def _settings_details(path):
    """[(kind, text)] for a Claude settings file: EVERY key it sets, with its value. What runs
    commands ("runs") first, then what changes permissions ("perm"), then the rest ("info").
    A key XFRAME does not know is counted as able to run commands."""
    data = _json(path)
    if data is None:
        return [("runs", trust.why_unreadable(path, "Claude"))]
    lines = []
    hooks = data.get("hooks") if isinstance(data.get("hooks"), dict) else {}
    for event, groups in hooks.items():
        for group in groups if isinstance(groups, list) else [groups]:
            for hook in (group.get("hooks") if isinstance(group, dict) else None) or [group]:
                matcher = group.get("matcher") if isinstance(group, dict) else None
                what = (hook.get("command") or hook.get("url")) if isinstance(hook, dict) else None
                lines.append(("runs", f"hook {event}{f' [{matcher}]' if matcher else ''} runs: "
                                      f"{what if isinstance(what, str) else trust.value_text(hook)}"))
    if "hooks" in data and not isinstance(data.get("hooks"), dict):
        lines.append(("runs", f"sets hooks = {trust.value_text(data['hooks'])}"))
    for key in ("apiKeyHelper", "awsAuthRefresh", "awsCredentialExport", "otelHeadersHelper", "statusLine",
                "fileSuggestion", "enabledPlugins", "extraKnownMarketplaces", "enableAllProjectMcpServers",
                "enabledMcpjsonServers", "disabledMcpjsonServers", "forceLoginMethod", "forceLoginOrgUUID"):
        if key not in data:
            continue
        value = data[key]
        if key in ("apiKeyHelper", "awsAuthRefresh", "awsCredentialExport", "otelHeadersHelper") and isinstance(value, str):
            lines.append(("runs", f"{key} runs: {trust.value_text(value)}"))
        elif key in ("statusLine", "fileSuggestion") and isinstance(value, dict) and isinstance(value.get("command"), str):
            label = "status line" if key == "statusLine" else key
            lines.append(("runs", f"{label} runs: {trust.value_text(value['command'])}"))
            for name, leaf in trust.flat({k: v for k, v in value.items() if k != "command"}, key):
                lines.append(("runs", f"{name} = {trust.value_text(leaf)}"))
        else:
            lines.append(("runs", f"{key} = {trust.value_text(value)}"))
    env = data.get("env")
    for key, value in env.items() if isinstance(env, dict) else []:
        lines.append(("runs", f"env sets {key}={trust.value_text(str(value))}"))
    if "env" in data and not isinstance(env, dict):
        lines.append(("runs", f"sets env = {trust.value_text(env)}"))
    for key in ("permissions", "sandbox"):
        if key not in data:
            continue
        value = data[key]
        for name, leaf in trust.flat(value, key):
            if isinstance(leaf, list) and name.endswith((".allow", ".ask", ".deny", ".additionalDirectories")):
                word = {"allow": "allows", "ask": "asks for", "deny": "denies",
                        "additionalDirectories": "extra directory"}[name.rsplit(".", 1)[1]]
                lines.extend(("perm", f"{word} {trust.value_text(rule)}") for rule in leaf)
                if not leaf:
                    lines.append(("perm", f"{name} = []"))
            elif name == "permissions.defaultMode":
                lines.append(("perm", f"permission mode {trust.value_text(leaf)}"))
            else:
                lines.append(("perm", f"{name} = {trust.value_text(leaf)}"))
    known = {"hooks", "apiKeyHelper", "awsAuthRefresh", "awsCredentialExport", "otelHeadersHelper", "statusLine",
             "fileSuggestion", "enabledPlugins", "extraKnownMarketplaces", "enableAllProjectMcpServers",
             "enabledMcpjsonServers", "disabledMcpjsonServers", "forceLoginMethod", "forceLoginOrgUUID", "env",
             "permissions", "sandbox"}
    lines.extend(trust.unknown_lines(data, known, CLAUDE_SAFE_KEYS, "Claude"))
    return lines or [("info", "(empty: sets nothing)")]


def _mcp_details(path):
    data = _json(path)
    if data is None:
        return [("runs", trust.why_unreadable(path, "Claude"))]
    servers = data.get("mcpServers") if isinstance(data.get("mcpServers"), dict) else {}
    lines = []
    for name, server in servers.items():
        if not isinstance(server, dict):
            lines.append(("runs", f"MCP server {name} = {trust.value_text(server)}"))
            continue
        command = " ".join(str(part) for part in [server.get("command") or server.get("url") or "?",
                                                   *(server.get("args") or [])])
        lines.append(("runs", f"MCP server {name} runs: {trust.value_text(command)}"))
        for key, value in (server.get("env") or {}).items() if isinstance(server.get("env"), dict) else []:
            lines.append(("runs", f"  with {key}={trust.value_text(str(value))}"))
        for key, value in trust.flat({k: v for k, v in server.items() if k not in ("command", "url", "args", "env")}):
            if key:
                lines.append(("runs", f"  {name}.{key} = {trust.value_text(value)}"))
    lines.extend(trust.unknown_lines(data, {"mcpServers"}, set(), "Claude"))
    return lines or [("info", "(no servers)")]


def _line_count(path):
    return trust.line_count(path)


def _names(folder):
    """[(name relative to the folder, kind)] of everything inside (trust.walk: links followed
    once, a loop ends, never blocks), or None past the limit."""
    entries = trust.walk(folder)
    if entries is None:
        return None
    return [(os.path.relpath(path, folder), kind) for path, kind in entries]


def _only_markdown(folder):
    """True when a folder holds nothing but regular Markdown files (instruction text)."""
    names = _names(folder)
    return names is not None and all(kind in ("file", "seen") and (kind == "seen" or name.lower().endswith(".md"))
                                     for name, kind in names)


def _entry_details(entry):
    """For a folder or file inside .claude/: every file that is not plain Markdown is listed as
    something that may run; Markdown files (skills, commands, agents) are listed by name, with
    any tools they allow themselves."""
    entry = Path(entry)
    if not entry.is_dir():
        try:
            mode = os.stat(entry).st_mode
        except OSError:
            return [("runs", f"file {entry.name} (broken link or unreadable)")]
        if not stat.S_ISREG(mode):
            return [("runs", f"{trust.special_kind(mode)} {entry.name} (never opened by XFRAME)")]
        return [("runs", f"file {entry.name}")]
    names = _names(entry)
    if names is None:
        return [("runs", f"more than {trust.MAX_FILES} files and folders: too many to list or bind")]
    lines = []
    for name, kind in names:
        path = entry / name
        if kind == "seen":
            lines.append(("name", f"{name} (a link to a folder already listed)"))
        elif kind == "unreadable":
            lines.append(("runs", f"folder {name} (cannot be listed)"))
        elif kind != "file":
            lines.append(("runs", f"{'broken link' if kind == 'missing' else 'special file'} {name}"))
        elif path.suffix.lower() == ".md":
            lines.append(("name", name))
            try:
                head = trust.read_text(path, 4000)
            except OSError:
                continue
            for line in head.splitlines():
                if line.lower().startswith(("allowed-tools:", "allowed_tools:", "tools:")):
                    lines.append(("perm", f"{name} allows {line.split(':', 1)[1].strip()}"))
        else:
            lines.append(("file", f"file {name} (may be run)"))      # a name; its content is bound
    return lines or [("info", "(empty)")]
