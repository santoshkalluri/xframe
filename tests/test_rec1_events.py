"""MCP calls and reported hooks from the generated Claude and Codex transports."""

import asyncio
import json
import unittest

from helpers import Sandbox
from agents import base, claude, codex
from agents.base import Done, Tool


class EvidenceEvents(unittest.TestCase):
    def test_full_mcp_identity_and_private_argument_keys(self):
        server = "generated_" + "long_name_" * 20
        tool = "operation_" + "long_name_" * 20
        arguments = {"rec1-private-key": {"secret": "rec1-private-value"}, "another": ["rec1-private-value"]}
        self.assertEqual(base.mcp_metadata(server, tool, arguments),
                         {"server": server, "tool": tool, "arguments": "1 array, 1 object"})

    def test_generated_transports(self):
        for transport in ("claude", "app-server", "exec"):
            env = {"FAKE_CODEX_APPSERVER": "off"} if transport == "exec" else {"FAKE_CLAUDE_HOOK_EVENTS": "1"}
            with self.subTest(transport=transport), Sandbox(**env) as box:
                agent = claude.Claude() if transport == "claude" else codex.Codex()
                folder = str(box.workspace)
                if transport == "claude":
                    agent.capabilities()
                session = agent.start_session(folder, "Generated MCP check")
                turn = agent.send_message(session, True, "Check catalog [fake:rec1]", folder)

                async def collect():
                    return [event async for event in agent.stream_events(turn)]

                events = asyncio.run(collect())
                self.assertTrue(any(isinstance(event, Done) and event.ok for event in events), events)
                calls = [event for event in events if isinstance(event, Tool) and getattr(event, "mcp", None)]
                finished = [event for event in calls if event.state != "running"]
                self.assertEqual([(e.mcp["server"], e.mcp["tool"], e.state) for e in finished],
                                 [("catalog", "lookup", "ok"), ("catalog", "refresh", "error")])
                self.assertEqual({e.mcp["arguments"] for e in finished}, {"1 string"})
                self.assertNotIn("rec1-private-argument", repr(calls))
                self.assertNotIn("rec1-private-result", repr(calls))
                self.assertEqual(finished[0].duration, 1.25 if transport == "app-server" else None)
                if transport == "app-server":
                    final, = [e for e in events if isinstance(e, Done)]
                    self.assertEqual((final.tokens_in, final.tokens_out), (41000, 180))
                if transport == "claude":
                    call, = box.turn_calls()
                    self.assertIn("--include-hook-events", call["raw_argv"])
                hooks = [event for event in events if isinstance(event, base.Hook) and event.blocked is not None]
                if transport == "exec":
                    self.assertEqual(hooks, [])
                    continue
                self.assertEqual([(e.event, e.blocked) for e in hooks],
                                 [("PostToolUse", False), ("PreToolUse", True)])
                self.assertEqual(hooks[1].tool_id, "rec1-shell" if transport == "claude" else "")
                self.assertEqual(hooks[1].tool, "Bash" if transport == "claude" else "")
                self.assertIn("Write approval required", hooks[1].message)
                self.assertNotIn("rec1-private-hook", repr(hooks))

    def test_claude_duplicate_hook_and_tool_reports(self):
        parser = claude.Parser("thread", "/tmp")
        use = {"type": "assistant", "message": {"content": [{"type": "tool_use", "id": "t", "name": "Bash"}]}}
        result = {"type": "user", "message": {"content": [{"type": "tool_result", "tool_use_id": "t",
                  "is_error": True, "content": "PreToolUse:Bash hook error: Generated reason."}]}}
        report = {"type": "system", "subtype": "hook_response", "hook_id": "h",
                  "hook_name": "PreToolUse:Bash", "hook_event": "PreToolUse", "outcome": "error",
                  "stderr": "Generated reason.", "exit_code": 2}
        started = {**report, "subtype": "hook_started"}
        events = [e for frame in (use, started, started, result, result, report, report, started)
                  for e in parser.feed(frame)]
        self.assertEqual([e for e in events if isinstance(e, base.Hook)],
                         [base.Hook("PreToolUse", "Bash", None, "", id="h"),
                          base.Hook("PreToolUse", "Bash", True, "Generated reason.", tool_id="t"),
                          base.Hook("PreToolUse", "Bash", True, "Generated reason.", id="h", tool_id="t")])

    def test_claude_structured_hook_decision(self):
        parser = claude.Parser("thread", "/tmp")
        frame = {"type": "system", "subtype": "hook_response", "hook_id": "h", "hook_name": "PreToolUse:Bash",
                 "hook_event": "PreToolUse", "outcome": "success", "exit_code": 0,
                 "stdout": '{"hookSpecificOutput":{"hookEventName":"PreToolUse","permissionDecision":"deny",'
                           '"permissionDecisionReason":"Generated reason."},"hidden":"rec1-private-argument"}'}
        self.assertEqual(parser.feed(frame), [base.Hook("PreToolUse", "Bash", True, "Generated reason.", id="h")])

    def test_user_prompt_submit_context_is_described_without_retaining_it(self):
        extra = "rec1-private-prompt-context"
        body = {"hookSpecificOutput": {"hookEventName": "UserPromptSubmit", "additionalContext": extra}}
        for stdout in (extra, json.dumps(body)):
            parser = claude.Parser("thread", "/tmp")
            frame = {"type": "system", "subtype": "hook_response", "hook_id": "h", "hook_name": "UserPromptSubmit",
                     "hook_event": "UserPromptSubmit", "outcome": "success", "exit_code": 0, "stdout": stdout}
            self.assertEqual(parser.feed(frame), [base.Hook("UserPromptSubmit", "", False,
                                                      "Added context to the prompt.", id="h")])
        run = {"id": "h", "eventName": "userPromptSubmit", "status": "completed",
               "entries": [{"kind": "context", "text": extra}]}
        self.assertEqual(codex.hook_from_run(run), base.Hook("UserPromptSubmit", "", False,
                                                       "Added context to the prompt.", id="h"))

    def test_interrupt_leaves_started_hook_outcome_unknown(self):
        parser = claude.Parser("thread", "/tmp")
        frames = [{"type": "system", "subtype": "hook_started", "hook_id": "h", "hook_name": "PreToolUse:Bash",
                   "hook_event": "PreToolUse"}, {"type": "result", "is_error": True, "result": "Interrupted"}]
        self.assertEqual([e for frame in frames for e in parser.feed(frame) if isinstance(e, base.Hook)],
                         [base.Hook("PreToolUse", "Bash", None, "", id="h")])
        cancelled = {**frames[0], "subtype": "hook_response", "outcome": "cancelled", "stderr": "Interrupted"}
        self.assertEqual(parser.feed(cancelled), [base.Hook("PreToolUse", "Bash", None, "Interrupted", id="h")])
        run = {"id": "h", "eventName": "preToolUse", "status": "running"}
        self.assertEqual(codex.hook_from_run(run, started=True), base.Hook("PreToolUse", "", None, "", id="h"))

    def test_malformed_and_unknown_codex_hook_fields(self):
        self.assertIsNone(codex.hook_from_run({"id": "h", "eventName": "stop", "status": "running"}))
        run = {"id": "h", "eventName": "stop", "status": "failed",
               "entries": [{"kind": "context", "text": "private context goes to the model"}]}
        self.assertEqual(codex.hook_from_run(run), base.Hook("Stop", "", False, "", id="h"))

    def test_codex_tool_level_error_can_have_result_content(self):
        # A server-reported MCP tool error still has content. Both Codex wire
        # protocols project the MCP isError bit to the item status.
        call = {"id": "t", "status": "failed", "server": "catalog", "tool": "lookup", "arguments": {},
                "result": {"content": [{"type": "text", "text": "rec1-private-result"}]}, "error": None}
        live = codex.tool_from_item({"type": "mcpToolCall", **call}, "/tmp", True)
        fallback, = codex.Parser("thread", "/tmp").feed({"type": "item.completed",
                                                        "item": {"type": "mcp_tool_call", **call}})
        for event in (live, fallback):
            self.assertEqual((event.state, event.output), ("error", ""))
            self.assertEqual(event.mcp, {"server": "catalog", "tool": "lookup", "arguments": "no arguments"})

    def test_failed_mcp_content_cannot_create_a_hook_receipt(self):
        parser = claude.Parser("session", "/tmp")
        name = "mcp__catalog__lookup"
        parser.feed({"type": "assistant", "message": {"content": [
            {"type": "tool_use", "id": "one", "name": name, "input": {}}]}})
        result = parser.feed({"type": "user", "message": {"content": [
            {"type": "tool_result", "tool_use_id": "one", "is_error": True,
             "content": f"PreToolUse:{name} hook error: private-result-canary"}]}})
        self.assertFalse(any(isinstance(event, base.Hook) for event in result))
        self.assertNotIn("private-result-canary", repr(result))
        self.assertNotIn("private-result-canary", repr(parser.feed({"type": "result"})))
