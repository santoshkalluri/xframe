"""Product regressions, exercised with generated fixtures and stand-in agents."""

import asyncio
from contextlib import redirect_stdout
import io
import json
import os
from pathlib import Path
import sqlite3
import stat
import subprocess
import sys
import unittest
import time

from helpers import ROOT, Sandbox
from test_app import plain_screen, until
from test_escapes_pty import Pty
from test_review import fixture, line_mode, plain_partner, plain_source
from test_start_entries import generated_profiles
from agents import profiles
from test_step16 import run, send, settle, to

import history
import linemode
import redact
import scrollback
import sessions
import tasks
from ui.terminal import Run
from workspace import Workspace

KEY = "sk-" + "Generated" * 4
NOTICE = "changed since Codex's last turn here: "
STALE = " · files changed since this review"
CONTROLS = ("\x1b[31m", "\x1b]52;c;VEVTVA==\x07", "\x1b]8;;example.test\x1b\\",
            "\x1b]2;sec1-title\x07", "\x1b[4A")


def command(box, *args, db=None):
    return subprocess.run(
        [sys.executable, str(ROOT / "cli.py"), "--db", str(db or box.db_path), *args],
        cwd=box.workspace, capture_output=True, check=True)


class Sec1(unittest.TestCase):
    def test_stream_sent_row_tool_and_old_session(self):
        with Sandbox() as box:
            async def scenario(pilot, app):
                await to(pilot, app, "codex")
                await send(pilot, app, f"owner {KEY} [fake:secstream]")
                await until(pilot, lambda: "Stream before" in plain_screen(app))
                live = plain_screen(app)
                await settle(pilot, app, 1)
                finished = plain_screen(app)
                turn = app.pane.ws.turn_id
                row = box.db.execute("SELECT id FROM turn_events WHERE turn_id=? AND kind='text'", (turn,)).fetchone()
                box.db.execute("UPDATE turn_events SET payload=? WHERE id=?",
                               (json.dumps({"text": "Old reply " + KEY}), row[0]))
                box.db.commit()
                await send(pilot, app, "/new")
                await send(pilot, app, "/sessions")
                await until(pilot, lambda: app.chooser.is_open)
                await pilot.press("enter")
                await until(pilot, lambda: "Old reply" in plain_screen(app))
                return live, finished, plain_screen(app)
            live, finished, reopened = run(box, scenario, size=(146, 32))
            self.assertNotIn(KEY[:11], live)
            self.assertIn("Stream before [redacted: api key] stream after.", finished)
            self.assertIn("owner [redacted: api key]", finished)
            self.assertIn("Tool output [redacted: api key]", finished)
            self.assertIn("Old reply [redacted: api key]", reopened)

    def test_provider_masks_its_exact_key_across_deltas(self):
        secret = "generated-profile-value-13579"
        self.addCleanup(profiles.unload)
        with Sandbox(RELAY_TEST_KEY=secret) as box:
            key = generated_profiles(box, enable=True)["openai-api"]
            ws = Workspace(box.db, box.workspace)
            ws.set_agent(key)
            plain = io.StringIO()
            with redirect_stdout(plain):
                asyncio.run(linemode.turn(ws, "Reply from the provider [fake:secprovider]"))
            expected = "Stream before [redacted: provider key] stream after."
            self.assertIn(expected, plain.getvalue())
            self.assertNotIn(secret, plain.getvalue())
            self.assertIn(expected, history.final_answer(box.db, ws.turn_id)["text"])

    def test_shell_and_plain_mask_split_stream(self):
        with Sandbox() as box:
            ws = Workspace(box.db, box.workspace)
            ws.set_agent("codex")
            plain = io.StringIO()
            with redirect_stdout(plain):
                asyncio.run(linemode.turn(ws, "Reply [fake:secstream]"))
            self.assertIn("Stream before [redacted: api key] stream after.", plain.getvalue())
            self.assertNotIn(KEY, plain.getvalue())

            class Output:
                parts = []

                def add(self, value):
                    self.parts.append(value)

                def finish_output(self):
                    pass

            output = Output()
            asyncio.run(Run(f"printf %s {KEY[:11]}; sleep .15; printf '%s\\n' {KEY[11:]}",
                            box.workspace, output).go())
            self.assertEqual("".join(output.parts), redact.terminal(KEY) + "\n")

    def test_private_benchmark_and_masked_task(self):
        with Sandbox() as box:
            made = box.dir / "new" / "nested" / "bench.sqlite"
            old = os.umask(0)
            try:
                command(box, "start", db=made)
                with sqlite3.connect(made) as db:
                    db.execute("BEGIN IMMEDIATE")
                    db.execute("UPDATE runs SET agent='changed'")
                    journal = Path(str(made) + "-journal")
                    self.assertEqual(stat.S_IMODE(journal.stat().st_mode), 0o600)
            finally:
                os.umask(old)
            self.assertEqual(stat.S_IMODE(made.stat().st_mode), 0o600)
            for folder in (made.parent, made.parent.parent):
                self.assertEqual(stat.S_IMODE(folder.stat().st_mode), 0o700)
            tasks.initialize(box.db)
            task = tasks.create(box.db, "Objective " + KEY, box.workspace, "codex")
            tasks.add_note(box.db, task, "Note " + KEY)
            self.assertIn("[redacted: api key]", tasks.get(box.db, task)["objective"])
            self.assertIn("[redacted: api key]", tasks.events(box.db, task)[-1]["message"])

    def test_voice_diagnostic_is_private_and_masked(self):
        with Sandbox() as box:
            async def scenario(pilot, app):
                app.voice_stale_at = time.monotonic()
                old = os.umask(0)
                try:
                    await app.handle_voice_stale(["Voice diagnostic", KEY])
                finally:
                    os.umask(old)
                path, = Path(os.environ["XFRAME_STATE_DIR"]).glob("voice-stale-*.txt")
                self.assertEqual(stat.S_IMODE(path.stat().st_mode), 0o600)
                self.assertIn("[redacted: api key]", path.read_text())
                self.assertNotIn(KEY, path.read_text())
            run(box, scenario)

    def test_clean_benchmark_labels_error_and_filename(self):
        controls = "".join(CONTROLS)
        with Sandbox() as box:
            db = box.dir / ("bench-" + controls + ".sqlite")
            self.assertIn(b"bench-.sqlite", command(box, "list", db=db).stdout)
            command(box, "start", "--agent", "LABEL" + controls, db=db)
            listed = command(box, "list", db=db).stdout
            self.assertIn(b"LABEL", listed)
            self.assertNotIn(b"\x1b", listed)
            shown = command(box, "show", listed.splitlines()[1].split()[0].decode(), db=db).stdout
            self.assertIn(b"LABEL", shown)
            self.assertNotIn(b"\x1b", shown)
            invalid = subprocess.run(
                [sys.executable, str(ROOT / "cli.py"), "--db", str(db), "BAD" + controls],
                cwd=box.workspace, capture_output=True)
            self.assertIn(b"BAD", invalid.stderr)
            self.assertNotIn(b"\x1b", invalid.stderr)

            sessions.initialize(box.db)
            history.initialize(box.db)
            with box.db:
                box.db.execute(
                    "INSERT INTO agent_sessions(native_id,agent,workspace,title,updated,conversation) "
                    "VALUES ('old-title','codex',?, ?, ?, 'old-title')",
                    (str(box.workspace), "TITLE" + controls, time.time()))
            listed_chats = line_mode(box, "/sessions")
            self.assertIn("TITLE", listed_chats)
            self.assertNotIn("\x1b", listed_chats)

    def test_paste_waits_for_enter_in_both_terminal_modes(self):
        for bracketed in (True, False):
            with self.subTest(bracketed=bracketed), Sandbox() as box:
                env = {**os.environ, "TERM": "xterm-256color", "XFRAME_PLAIN": "1"}
                term = Pty([sys.executable, str(ROOT / "cli.py"), "--db", str(box.db_path)], box.workspace, env)
                try:
                    self.assertTrue(term.wait_for("> "))
                    before = bytes(term.data)
                    payload = "paste first\n\x1b[31mpaste second\n paste third"
                    staged = "\x1b[200~" + payload + "\x1b[201~" if bracketed else payload
                    term.type(staged, enter=False)
                    if bracketed:
                        self.assertFalse(box.turn_calls(), "paste submitted a message")
                    else:
                        self.assertTrue(term.wait_for("paste third"))
                        self.assertEqual([call["argv"][-1] for call in box.turn_calls()],
                                         ["paste first", "paste second"])
                    self.assertIn(b"\x1b[?2004h", before)
                    term.type("")
                    self.assertTrue(term.wait_for("paste third"))
                    self.assertTrue(term.wait_for("s)"))
                    term.type("/exit")
                finally:
                    term.close()
                prompts = [json.loads(row[0])["text"] for row in box.db.execute(
                    "SELECT payload FROM turn_events WHERE kind='user'")]
                expected = (["paste first\npaste second\n paste third"] if bracketed else
                            ["paste first", "paste second", " paste third"])
                self.assertEqual(prompts, expected)

    def test_review_records_files_and_displays_later_changes(self):
        with Sandbox(FAKE_REVIEW_FIRST="verdict: accepted") as box:
            fixture(box)
            ws = plain_source(box, "Update the generated notes [fake:book]")
            reviewer = plain_partner(box, ws)
            before = line_mode(box, f"/resume {ws.session}", "/review claude")
            self.assertIn("reviewed by Claude Code: accepted", before)
            self.assertNotIn(STALE, before)
            book = history.reply_evidence(box.db, ws.turn_id)
            changed = next(row for row in book["files"] if row["hash"])
            (box.workspace / changed["path"]).write_text("Edited after review.\n")
            self.assertIn(STALE, line_mode(box, f"/resume {ws.session}", "/evidence 1"))
            self.assertIn(STALE, line_mode(box, f"/resume {reviewer}", "/catchup show"))
            self.assertIn(STALE, scrollback.render(box.db, [ws.session, reviewer], 0, False))
            (box.workspace / changed["path"]).unlink()
            self.assertIn(STALE, scrollback.render(box.db, [ws.session, reviewer], 0, False))

    def test_instruction_changes_across_turns_in_one_chat(self):
        with Sandbox() as box:
            config = box.workspace / ".codex"
            config.mkdir()
            target = box.dir / "fixture-instructions"
            target.write_text("Before\n")
            (box.workspace / "AGENTS.md").symlink_to(target)
            (config / "config.toml").write_text('model = "first"\n')
            ws = Workspace(box.db, box.workspace)
            ws.set_agent("codex")

            def reply(message):
                output = io.StringIO()
                with redirect_stdout(output):
                    asyncio.run(linemode.turn(ws, message))
                return output.getvalue()

            self.assertNotIn(NOTICE, reply("First message here"))
            target.write_text("After\n")
            (config / "config.toml").write_text('model = "second"\n')
            second = reply("Second message here")
            self.assertIn(NOTICE, second)
            header = next(line for line in second.splitlines() if NOTICE in line)
            self.assertIn("AGENTS.md", header)
            self.assertIn(".codex/config.toml", header)
            self.assertNotIn(NOTICE, reply("Third message here"))
