"""Compaction across the CLI streams, transcript, saved chat and previous reader."""
import asyncio
import io
import os
from contextlib import redirect_stdout
import subprocess
import sys
import unittest

from helpers import ROOT, Sandbox
from test_app import plain_screen, until
from test_step16 import run, send, settle, to

import history
import linemode
import scrollback
from workspace import Workspace


AUTO = "Chat compacted here by Claude Code (automatic) · 370,246 → about 157,321 tokens"
MANUAL = "Chat compacted here by Claude Code (manual) · 370,246 tokens before compaction"
CODEX = "Chat compacted here by Codex"
ACTIVE = "compacting the chat…"
WARNING = "This chat is close to where Claude Code compacts it (about 370k)."
BASE = "9d536923298ab5af5e116fa6182b09776232a1b0"


def saved(box, kind=None):
    return [data.get("text", "") for turn, in box.db.execute("SELECT id FROM turns ORDER BY id")
            for event, data in history.turn_events(box.db, turn) if kind is None or event == kind]


def plain_turn(ws, mode):
    output = io.StringIO()
    with redirect_stdout(output):
        prompt = "/compact" if mode == "compactmanual" else f"Read this [fake:{mode}]"
        asyncio.run(linemode.turn(ws, prompt))
    return output.getvalue()


def claude(box):
    ws = Workspace(box.db, box.workspace)
    ws.set_agent("claude")
    return ws


class CompactionTests(unittest.TestCase):
    def test_claude_notices_in_plain_terminal_and_saved_in_order(self):
        with Sandbox() as box:
            ws = claude(box)
            self.assertIn(AUTO, plain_turn(ws, "compactauto"))
            self.assertIn(MANUAL, plain_turn(ws, "compactmanual"))
            rows, _ = history.load(box.db, ws.session)
            for (_, logged), line in zip(rows, (AUTO, MANUAL)):
                texts = [data["text"] for kind, data in logged if kind in ("notice", "text")]
                self.assertLess(texts.index("Before compaction."), texts.index(line))
                self.assertLess(texts.index(line), texts.index("Reply after the reading."))
            self.assertIn(AUTO, scrollback.render(box.db, [ws.session], 0, False))

    def test_compacting_status_and_reopened_chat(self):
        for agent, notice in (("claude", AUTO), ("codex", CODEX)):
            with self.subTest(agent=agent), Sandbox() as box:
                gate = box.dir / "compaction-gate"
                os.environ["FAKE_COMPACT_GATE"] = str(gate)

                async def live(pilot, app):
                    await to(pilot, app, agent)
                    await send(pilot, app, "Compact a generated chat [fake:compactauto]")
                    try:
                        await until(pilot, lambda: ACTIVE in plain_screen(app), timeout=4)
                        self.assertNotIn(notice, plain_screen(app))
                    finally:
                        gate.touch()
                    await settle(pilot, app, 1)
                    self.assertIn(notice, plain_screen(app))
                    self.assertNotIn(ACTIVE, plain_screen(app))
                    return app.thread.id

                conversation = run(box, live)

                async def reopened(pilot, app):
                    from textual.selection import Selection
                    from textual.widgets import Static
                    from ui.items import Line

                    await app.resume_conversation(conversation)
                    await until(pilot, lambda: notice in plain_screen(app), timeout=4)
                    widget = next(line for line in app.query(Line) if line.text.plain == notice)
                    app.screen.selections = {widget.query_one(".main", Static): Selection(None, None)}
                    self.assertEqual(app.selected_text().strip(), notice)

                run(box, reopened)

    def test_codex_end_alone_has_no_trigger_or_numbers(self):
        with Sandbox() as box:
            ws = Workspace(box.db, box.workspace)
            ws.set_agent("codex")
            output = plain_turn(ws, "compactend")
            self.assertIn(CODEX, [line.strip() for line in output.splitlines()])
            self.assertIn(CODEX, saved(box, "notice"))
            self.assertNotIn(ACTIVE, output)

    def test_codex_boundary_id_is_remembered_when_resuming_a_chat(self):
        with Sandbox() as box:
            ws = Workspace(box.db, box.workspace)
            ws.set_agent("codex")
            self.assertIn(CODEX, plain_turn(ws, "compactend"))
            native_id = ws.session
            ws = Workspace(box.db, box.workspace)
            ws.set_agent("codex")
            ws.resume(native_id)
            self.assertNotIn(CODEX, plain_turn(ws, "compactend"))
            other = Workspace(box.db, box.workspace)
            other.set_agent("codex")
            self.assertIn(CODEX, plain_turn(other, "compactend"))
            self.assertEqual(saved(box, "notice").count(CODEX), 2)

    def test_claude_labels_its_manual_slash_command(self):
        with Sandbox() as box:
            async def scenario(pilot, app):
                await to(pilot, app, "claude")
                await send(pilot, app, "Start the chat [fake:low]")
                await settle(pilot, app, 1)
                await send(pilot, app, "//compact")
                await settle(pilot, app, 2)
                self.assertIn(MANUAL, plain_screen(app))

            run(box, scenario)

    def test_footer_uses_latest_automatic_point_for_this_agent_and_model(self):
        with Sandbox() as box:
            async def scenario(pilot, app):
                await to(pilot, app, "claude")
                app.ws.set_model("claude-opus-5-5")
                await send(pilot, app, "Start without a reading [fake:low]")
                await settle(pilot, app, 1)
                self.assertIn("278k / 1M", plain_screen(app))
                first_chat = app.thread.id
                await send(pilot, app, "Learn a point [fake:compactauto]")
                await settle(pilot, app, 2)
                os.environ["FAKE_PRE_COMPACT"] = "400000"
                await send(pilot, app, "Learn the latest point [fake:compactauto]")
                await settle(pilot, app, 3)
                os.environ["FAKE_PRE_COMPACT"] = "500000"
                await send(pilot, app, "//compact")
                await settle(pilot, app, 4)
                await app.new_conversation()
                await to(pilot, app, "claude")
                app.ws.set_model("claude-opus-5-5")
                await send(pilot, app, "Use the learned point here [fake:low]")
                await settle(pilot, app, 5)
                for width in (146, 120, 90, 60):
                    await pilot.resize_terminal(width, 32)
                    await pilot.pause(0.2)
                    expected = "278k · compacts ~400k" if width == 60 else "278k · compacts near 400k"
                    self.assertIn(expected, plain_screen(app))
                await pilot.resize_terminal(90, 32)
                app.ws.set_model("claude-sonnet-5-5")
                await send(pilot, app, "A different model [fake:low]")
                await settle(pilot, app, 6)
                self.assertIn("278k / 1M", plain_screen(app))
                await to(pilot, app, "codex")
                app.ws.set_model("claude-opus-5-5")  # the same name must not borrow Claude's point
                await send(pilot, app, "Codex has no measured point [fake:compactend]")
                await settle(pilot, app, 7)
                self.assertIn("157k / 258k", plain_screen(app))
                await app.resume_conversation(first_chat)
                app.transcript.scroll_home(animate=False)
                await until(pilot, lambda: "278k / 1M" in plain_screen(app), timeout=4)

            run(box, scenario)

    def test_warning_once_until_compaction_then_refill_even_after_restart(self):
        with Sandbox() as box:
            plain_turn(claude(box), "compactauto")  # learn in a different chat
            ws = claude(box)
            self.assertNotIn(WARNING, plain_turn(ws, "low"))
            self.assertIn(WARNING, plain_turn(ws, "fill"))
            native_id = ws.session
            ws = claude(box)
            ws.resume(native_id)
            self.assertNotIn(WARNING, plain_turn(ws, "near"))
            self.assertNotIn(WARNING, plain_turn(ws, "fill"))
            self.assertNotIn(WARNING, plain_turn(ws, "compactmanual"))
            self.assertIn(WARNING, plain_turn(ws, "fill"))

    def test_malformed_messages_are_ignored_and_the_next_valid_one_works(self):
        for agent, line in (("claude", AUTO), ("codex", CODEX)):
            with self.subTest(agent=agent), Sandbox() as box:
                ws = Workspace(box.db, box.workspace)
                ws.set_agent(agent)
                output = plain_turn(ws, "compactbad")
                if agent == "claude":
                    self.assertEqual(saved(box, "notice"), ["Chat compacted here by Claude Code (automatic)"])
                else:
                    self.assertNotIn("Chat compacted", output)
                self.assertNotIn(ACTIVE, output)
                self.assertIn("Reply after the reading.", output)
                self.assertEqual(box.db.execute("SELECT outcome FROM turns").fetchone()[0], "completed")
                self.assertIn(line, plain_turn(ws, "compactauto"))

    def test_counts_use_the_largest_reported_window_for_the_exact_model(self):
        with Sandbox(FAKE_CONTEXT_WINDOW="500000") as box:
            ws = claude(box)
            self.assertIn(AUTO, plain_turn(ws, "compactauto"))
            os.environ["FAKE_CONTEXT_WINDOW"] = "1000000"
            os.environ["FAKE_PRE_COMPACT"] = "500001"
            bare = "Chat compacted here by Claude Code (automatic)"
            self.assertIn(bare, [line.strip() for line in plain_turn(ws, "compactauto").splitlines()])
            os.environ["FAKE_CONTEXT_WINDOW"] = "500000"
            os.environ["FAKE_PRE_COMPACT"] = "1000000"
            self.assertIn("1,000,000 → about 157,321 tokens", plain_turn(ws, "compactauto"))
            os.environ["FAKE_PRE_COMPACT"] = "1000001"
            self.assertIn(bare, [line.strip() for line in plain_turn(ws, "compactauto").splitlines()])
            os.environ["FAKE_PRE_COMPACT"] = "800000"
            os.environ["FAKE_POST_COMPACT"] = "0"
            self.assertIn("800,000 tokens before compaction", plain_turn(ws, "compactauto"))
            self.assertEqual(history.compaction_point(box.db, "claude", "claude-haiku-5-5"), 1000000)
            os.environ["FAKE_CONTEXT_WINDOW"] = "2000000"
            os.environ["FAKE_PRE_COMPACT"] = "1500000"
            os.environ["FAKE_POST_COMPACT"] = "150000"
            other = claude(box)
            other.set_model("claude-sonnet-5-5")
            self.assertIn("1,500,000 → about 150,000 tokens", plain_turn(other, "compactauto"))

    def test_starting_commit_opens_and_renders_database_written_by_this_app(self):
        with Sandbox() as box:
            ws = claude(box)
            plain_turn(ws, "compactauto")
            self.assertIn(AUTO, saved(box, "notice"))
            old = box.dir / "previous"
            old.mkdir()
            archive = subprocess.check_output(["git", "archive", BASE], cwd=ROOT)
            subprocess.run(["tar", "-xf", "-"], input=archive, cwd=old, check=True)
            child = subprocess.run([sys.executable, "-c", """
import sys
from pathlib import Path
from cli import open_workspace_db
from history import load
from ui.app import render_turn
from ui.items import Line
from ui.theme import Glyphs

db, error = open_workspace_db(Path(sys.argv[1]))
assert db is not None, error
turns, _ = load(db, sys.argv[2])
for row, events in turns:
    for widget in render_turn(Glyphs(True), row, events):
        if isinstance(widget, Line):
            print(widget.text.plain)
db.close()
""", str(box.db_path), ws.session], cwd=old, capture_output=True, text=True)
            self.assertEqual(child.returncode, 0, child.stderr)
            self.assertIn(AUTO, child.stdout)
            self.assertIn("context 157k / 1M", child.stdout)
