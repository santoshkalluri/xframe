"""A Claude hook block stays an error through the result and saved chat."""

import unittest

from helpers import Sandbox
from agents.base import Notice, Tool
from agents.claude import Parser
import history
import skills
from test_know1 import ADD, install
from test_review import line_mode
from test_step16 import run, send, settle, to
from test_step20 import said
from ui.items import ToolRow


REASON = ("Blocked web shell action; use mcp__mitmproxy__send_request; "
          "override with MCP_WEB_FALLBACK=1 and state why.")
OUTPUT = "PreToolUse:Bash hook error: " + REASON
HOOK = f'Your hook blocked 1 command. Nothing is waiting for approval. The hook said: "{REASON}"'
PERMISSION = ("Interactive turns cannot ask for permission. "
              "Open the agent natively (ctrl+t) to approve tools.")


async def reply(pilot, app, mode):
    await to(pilot, app, "claude")
    finished = app.turns_finished
    await send(pilot, app, f"Check the command. [fake:{mode}]")
    await settle(pilot, app, finished + 1)


class HookDenials(unittest.TestCase):
    def assert_hook_row(self, app):
        row, = [row for row in app.query(ToolRow) if row.tool_id == "toolu_fake_hook"]
        self.assertEqual((row.tool_name, row.state, row.output), ("Bash", "error", OUTPUT))

    def test_tool_row_keeps_the_hook_error(self):
        with Sandbox() as box:
            async def scenario(pilot, app):
                await reply(pilot, app, "hookblock")
                self.assert_hook_row(app)

            run(box, scenario)

    def test_hook_notice_is_once_per_turn_even_when_it_repeats(self):
        with Sandbox() as box:
            async def scenario(pilot, app):
                for count in (1, 2):
                    await reply(pilot, app, "hookblock")
                    self.assertEqual(said(app).count(HOOK), count)
                    self.assertNotIn(PERMISSION, said(app))

            run(box, scenario, size=(146, 50))

    def test_hook_and_plain_denial_show_both_notices(self):
        with Sandbox() as box:
            async def scenario(pilot, app):
                await reply(pilot, app, "hookanddenied")
                self.assert_hook_row(app)
                denied, = [row for row in app.query(ToolRow) if row.tool_id == "toolu_fake_denied"]
                self.assertEqual(denied.state, "denied")
                self.assertEqual(said(app).count(HOOK), 1)
                self.assertEqual(said(app).count(PERMISSION), 1)

            run(box, scenario)

    def test_reopened_chat_keeps_the_row_and_notice(self):
        with Sandbox() as box:
            async def write(pilot, app):
                await reply(pilot, app, "hookblock")
                return app.thread.id

            conversation = run(box, write)

            async def reopen(pilot, app):
                await app.resume_conversation(conversation)
                await pilot.pause(0.2)
                self.assert_hook_row(app)
                self.assertEqual(said(app).count(HOOK), 1)
                self.assertNotIn(PERMISSION, said(app))

            run(box, reopen)

    def test_plain_denial_keeps_its_notice_in_plain_mode(self):
        with Sandbox() as box:
            plain = line_mode(box, "/claude", "Check the permission. [fake:denied]")
            self.assertIn("warning: " + PERMISSION, [line.strip() for line in plain.splitlines()])
            self.assertNotIn("Your hook blocked", plain)
            blocked = line_mode(box, "/claude", "Check the hook. [fake:hookblock]")
            self.assertIn(HOOK, [line.strip() for line in blocked.splitlines()])
            self.assertNotIn(PERMISSION, blocked)

    def test_blocked_bash_does_not_count_as_a_knowledge_run(self):
        with Sandbox(awareness=True, FAKE_HOOK_COMMAND="rag checked") as box:
            run_log = install(box)

            async def scenario(pilot, app):
                await send(pilot, app, ADD)
                await reply(pilot, app, "hookblock")
                self.assert_hook_row(app)
                turn_id, = box.db.execute("SELECT id FROM turns").fetchone()
                owner, = [data for kind, data in history.turn_events(box.db, turn_id) if kind == "user"]
                self.assertEqual(owner["knowledge"]["runs"], {})
                self.assertFalse(run_log.exists())

            run(box, scenario)

    def test_blocked_skill_is_not_used_and_multiple_reasons_are_summarized(self):
        with Sandbox() as box:
            parser = Parser("test", box.workspace)
            accesses = skills.Accesses(box.workspace, ())
            denials = []
            reason = "Stop for a reason.\nAPI_KEY=owner1-test-token " + "a" * 200
            for tool_id, name, text in (("one", "Skill", reason), ("two", "Read", reason),
                                        ("three", "Bash", "Other reason")):
                data = {"skill": "motion"} if name == "Skill" else {}
                began = {"type": "tool_use", "id": tool_id, "name": name, "input": data}
                ended = {"type": "tool_result", "tool_use_id": tool_id, "is_error": True,
                         "content": f"PreToolUse:{name} hook error: {text}"}
                denials.append({"tool_name": name, "tool_use_id": tool_id, "tool_input": data})
                for kind, block in (("assistant", began), ("user", ended)):
                    for event in parser.feed({"type": kind, "message": {"content": [block]}}):
                        if isinstance(event, Tool):
                            accesses.tool(event)
            result = parser.feed({"type": "result", "permission_denials": denials})
            notice, = [event.text for event in result if isinstance(event, Notice)]
            self.assertTrue(notice.startswith('Your hook blocked 3 commands. Nothing is waiting for approval. '
                                              'The hook said: "Stop for a reason. '), notice)
            self.assertTrue(notice.endswith('" and 1 more'), notice)
            shown = notice.split('"')[1]
            self.assertEqual(len(shown), 160)
            self.assertNotIn("\n", shown)
            self.assertNotIn("owner1-test-token", shown)
            self.assertEqual(accesses.names(), ())


class MaskedEnd(unittest.TestCase):
    def test_a_secret_at_the_cut_end_keeps_the_fixed_words(self):
        import redact
        parser = Parser("test", "/tmp")
        text = "MASK-START " + "a" * 137 + " API_KEY=generated_cold_boundary_secret_52GA6 " + "b" * 400
        began = {"type": "tool_use", "id": "one", "name": "Bash", "input": {"command": "true"}}
        ended = {"type": "tool_result", "tool_use_id": "one", "is_error": True,
                 "content": f"PreToolUse:Bash hook error: {text}"}
        for kind, block in (("assistant", began), ("user", ended)):
            parser.feed({"type": kind, "message": {"content": [block]}})
        result = parser.feed({"type": "result", "permission_denials": [
            {"tool_name": "Bash", "tool_use_id": "one", "tool_input": {}}]})
        notice, = [event.text for event in result if isinstance(event, Notice)]
        shown = redact.terminal(notice)                  # what the screen and the saved chat get
        self.assertIn("Your hook blocked 1 command. Nothing is waiting for approval.", shown)
        self.assertNotIn("generated_cold_boundary_secret", shown)
