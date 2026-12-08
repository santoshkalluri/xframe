"""Generated chat receipts through the normal recorder and saved evidence reader."""
import json
import unittest

from helpers import Sandbox
import chat_evidence
import history
from test_chat_evidence import plain
from ui.app import evidence_sections


class ReplyReceipts(unittest.TestCase):
    def test_each_transport_keeps_only_safe_observations_on_its_own_reply(self):
        for agent, server in (("claude", "on"), ("codex", "on"), ("codex", "off")):
            env = {"FAKE_CODEX_APPSERVER": server, "FAKE_CLAUDE_HOOK_EVENTS": "1"}
            with self.subTest(agent=agent, server=server), Sandbox(**env) as box:
                ws, _ = plain(box, "rec1", agent)
                turn = ws.turn_id
                saved = history.reply_evidence(box.db, turn)
                calls = saved["mcp_calls"]
                self.assertEqual([(row["server"], row["tool"], row["status"]) for row in calls], [
                    ("catalog", "lookup", "ok"), ("catalog", "refresh", "failed")])
                for row in calls:
                    self.assertGreaterEqual(row["seconds"], 0)
                    self.assertTrue(row["arguments"])
                    self.assertNotIn("\n", row["arguments"])
                if agent == "codex" and server == "on":
                    self.assertEqual(calls[0]["seconds"], 1.25)
                hooks = saved["hooks"]
                if server == "on":
                    self.assertEqual([h["event"] for h in hooks], ["PostToolUse", "PreToolUse"])
                    self.assertEqual([h["blocked"] for h in hooks], [False, True])
                else:
                    self.assertIsNone(hooks)  # The fallback stream cannot report hook runs.
                if agent == "claude":
                    self.assertEqual(hooks[-1]["tool"], "Bash")
                self.assertEqual(saved["commands"], [])
                stored = json.dumps(list(history.turn_events(box.db, turn)))
                for secret in ("rec1-private-argument", "rec1-private-result", "rec1-private-hook"):
                    self.assertNotIn(secret, stored)
                summary = evidence_sections(box.db, turn, False)[0][0].plain
                self.assertIn("MCP: 2 calls · 1 failed", summary)
                self.assertNotIn("catalog.lookup", summary)
                expanded = evidence_sections(box.db, turn, True)
                self.assertIn("catalog.lookup", "\n".join(text.plain for text, _, _ in expanded))
                plain(box, "bookquiet", agent, ws)
                self.assertEqual(history.reply_evidence(box.db, ws.turn_id)["mcp_calls"], [])
                self.assertEqual(history.reply_evidence(box.db, turn)["mcp_calls"], calls)

    def test_historical_evidence_distinguishes_unknown_and_empty(self):
        with Sandbox() as box:
            ws, _ = plain(box, "bookquiet")
            turn = ws.turn_id
            with box.db:
                box.db.execute("UPDATE turn_events SET payload=json_remove(payload,'$.mcp_calls','$.hooks') "
                               "WHERE turn_id=? AND kind='chat_evidence'", (turn,))
            details = dict(chat_evidence.details(history.reply_evidence(box.db, turn)))
            self.assertIn("MCP: not recorded", details)
            self.assertIn("hooks: not recorded", details)

    def test_old_book_excludes_a_blocked_shell_from_failed_commands(self):
        with Sandbox() as box:
            ws, _ = plain(box, "hookblock", "claude")
            blocked = [{"id": "toolu_fake_hook", "state": "error", "command": "generated"}]
            with box.db:
                box.db.execute("UPDATE turn_events SET payload=json_remove(payload,'$.hook_blocked') "
                               "WHERE turn_id=? AND kind='tool_end'", (ws.turn_id,))
                box.db.execute("""
                    UPDATE turn_events SET payload=json_set(json_remove(payload,'$.hooks','$.mcp_calls'),
                        '$.commands',json(?),'$.text','xframe saw: 1 command, 1 failed')
                    WHERE turn_id=? AND kind='chat_evidence'
                """, (json.dumps(blocked), ws.turn_id))
            saved = history.reply_evidence(box.db, ws.turn_id)
            self.assertEqual(saved["commands"], [])
            self.assertNotIn("failed", saved["text"])
            self.assertIn("hooks: not recorded", dict(chat_evidence.details(saved)))

    def test_switching_entries_keeps_the_group_with_its_reply(self):
        from test_app import plain_screen, until
        from test_step16 import run, send, settle, to

        with Sandbox(FAKE_CLAUDE_HOOK_EVENTS="1") as box:
            async def scenario(pilot, app):
                await to(pilot, app, "codex")
                await send(pilot, app, "Generated quiet reply [fake:bookquiet]")
                await settle(pilot, app, 1)
                await to(pilot, app, "claude")
                await send(pilot, app, "Generated tool reply [fake:rec1]")
                await settle(pilot, app, 2)
                await send(pilot, app, "/evidence")
                await until(pilot, lambda: "MCP: 2 calls · 1 failed" in plain_screen(app))
                await to(pilot, app, "codex")
                await send(pilot, app, "/evidence mcp")
                await until(pilot, lambda: "MCP: 0 calls · 0 failed" in plain_screen(app))
                await send(pilot, app, "/metrics")
                await until(pilot, lambda: "MCP calls / hooks blocked" in plain_screen(app))
                self.assertEqual(len(box.turn_calls()), 2)

            run(box, scenario, size=(146, 32))
