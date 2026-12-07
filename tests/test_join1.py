"""Regressions where awareness, terminal output, and saved chat views meet."""

import asyncio
from contextlib import redirect_stdout
import io
import os
import stat
import subprocess
import sys
import time
import unittest
from unittest.mock import patch

from helpers import ROOT, Sandbox
from test_catchup import add_entry, talk
from test_review import line_mode, plain_source

import aware
import chat_evidence
import cli
import history
import linemode
import lookup
import scrollback
import sessions


class JoinedChat(unittest.TestCase):
    def test_streamed_echo_of_steered_message_keeps_its_owner_words(self):
        with Sandbox() as box:
            codex = plain_source(box, "Start the generated chat [fake:bookquiet]")
            claude = add_entry(box, codex, "claude")
            sessions.set_setting(box.db, "aware", "on")
            reply = io.StringIO()

            async def chat():
                pending = asyncio.create_task(linemode.turn(codex, "Start writing [fake:writing]"))
                try:
                    async with asyncio.timeout(10):
                        while not any("Start writing" in call["argv"][-1] for call in box.turn_calls()):
                            await asyncio.sleep(.02)
                    await linemode.turn(claude, "Finish missed work [fake:bookquiet]")
                    sent, reason = await codex.steer("Please use the new work.")
                    self.assertTrue(sent, reason)
                finally:
                    await pending

            with redirect_stdout(reply):
                asyncio.run(chat())
            self.assertIn("xframe's record of this chat for", next(
                call["argv"][-1] for call in box.calls() if call["argv"][0] == "app-server:turn/steer"))
            saved = history.final_answer(box.db, codex.turn_id)["text"]
            transcript = scrollback.render(box.db, [codex.session], 0, colour=False)
            for view in (reply.getvalue(), saved, transcript):
                self.assertIn("[got mid-run: Please use the new work.]", view)
                self.assertNotIn("xframe's record of this chat for", view)

    def test_tool_duration_survives_a_delayed_awareness_save(self):
        with Sandbox() as box:
            codex = plain_source(box, "Start the generated chat [fake:bookquiet]")
            claude = add_entry(box, codex, "claude")
            talk(claude, "Make some work for Codex [fake:bookquiet]")
            sessions.set_setting(box.db, "aware", "on")
            saved = aware.Added.saved

            def slow_save(addition):
                # The tool can finish while xframe is saving the attached record.
                time.sleep(.08)
                return saved(addition)

            with patch.object(aware.Added, "saved", slow_save):
                talk(codex, "Check the generated folder [fake:bookstale]")
            book = history.reply_evidence(box.db, codex.turn_id)
            pwd = book["commands"][0]
            self.assertEqual(pwd["command"], "pwd")
            self.assertTrue(pwd["ended_reported"])
            self.assertLess(pwd["end"], pwd["start"])
            rows = dict(chat_evidence.details(book))["Commands in this reply"]
            self.assertRegex(rows[0][1], r"^\d+\.\d{3} s · pwd$")

    def test_lookup_uses_the_cli_output_cleaner(self):
        text = "\x1b[31mSaved reply\x1b[0m\tvisible\x1b]2;generated-title\x07"
        for words in (("find", "reply"), ("find", "--turn", "1")):
            with self.subTest(words=words), patch.object(sys, "argv", ["xframe", *words]), \
                    patch.object(lookup, "read", return_value=text), redirect_stdout(io.StringIO()) as output:
                cli.main()
                self.assertEqual(output.getvalue(), "Saved reply    visible\n")

    def test_idle_wal_lookups_leave_files_and_modes_unchanged(self):
        for words in (("JoinLookupMarker",), ("--turn",)):
            with self.subTest(words=words), Sandbox() as box:
                self.assertEqual(box.db.execute("PRAGMA journal_mode=WAL").fetchone()[0], "wal")
                source = plain_source(box, "JoinLookupMarker [fake:bookquiet]")
                args = (*words, str(source.turn_id)) if words == ("--turn",) else words
                box.db.close()

                def files():
                    return {path.name: stat.S_IMODE(path.stat().st_mode)
                            for path in box.dir.iterdir()}

                before = files()
                self.assertNotIn(box.db_path.name + "-wal", before)
                self.assertNotIn(box.db_path.name + "-shm", before)
                result = subprocess.run([str(ROOT / "xframe"), "--db", str(box.db_path), "find", *args],
                                        cwd=box.workspace, capture_output=True, text=True, check=True)
                self.assertIn("JoinLookupMarker", result.stdout)
                self.assertEqual(files(), before)

    def test_plain_find_open_keeps_instruction_notice_beside_awareness(self):
        with Sandbox() as box:
            instructions = box.workspace / "AGENTS.md"
            instructions.write_text("First instructions.\n")
            codex = plain_source(box, "Start Codex work [fake:bookquiet]")
            claude = add_entry(box, codex, "claude")
            talk(claude, "Finish Claude work [fake:bookquiet]")
            instructions.write_text("Revised instructions.\n")
            sessions.set_setting(box.db, "aware", "on")
            with patch.dict(os.environ, FAKE_MODE="bookquiet"):
                live = line_mode(box, f"/resume {codex.session}", "JoinNoticeMarker")
            saved = line_mode(box, "/find JoinNoticeMarker", "/find open 1")
            row = "with what Claude Code did since:"
            notice = "changed since Codex's last turn here: AGENTS.md"
            for view, output in (("live", live), ("reopened", saved)):
                with self.subTest(view=view):
                    self.assertEqual(output.count(row), 1, output)
                    self.assertEqual(output.count(notice), 1, output)
                    self.assertNotIn("xframe's record of this chat for", output)
                    if view == "reopened":
                        self.assertLess(output.index(row), output.index(notice))

    def test_config_snapshot_stays_with_the_turn_and_out_of_its_chat_events(self):
        with Sandbox() as box:
            (box.workspace / "AGENTS.md").write_text("Generated instructions.\n")
            source = plain_source(box, "Keep the saved chat readable [fake:bookquiet]")
            raw = [kind for kind, in box.db.execute(
                "SELECT kind FROM turn_events WHERE turn_id=? "
                "AND kind IN ('config_snapshot', 'result', 'exit') ORDER BY seq", (source.turn_id,))]
            self.assertEqual(raw, ["config_snapshot", "result", "exit"])
            kinds = [kind for kind, _ in history.turn_events(box.db, source.turn_id)]
            self.assertNotIn("config_snapshot", kinds)
