import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
sys.path.insert(0, str(Path(__file__).resolve().parent))

import json
import os
import threading
import unittest
from unittest.mock import patch

import chat_evidence
import folder_snapshot
import history
from helpers import Sandbox
from test_app import plain_screen, until
from test_send_now import reopened, running_gate
from test_step16 import run, send, settle, to


class LongReply(unittest.TestCase):
    def test_escape_takes_back_other_agents_waiting_message(self):
        # Two messages stay waiting only when the busy agent refuses a send into its reply.
        with Sandbox(FAKE_NO_STEER="1") as box:
            os.environ["FAKE_GATE"] = str(box.dir / "gate")

            async def scenario(pilot, app):
                await running_gate(pilot, app, box, "codex")
                await send(pilot, app, "older waiting message")
                await send(pilot, app, "newest waiting message")
                await to(pilot, app, "claude")
                self.assertIn("esc take back last waiting", plain_screen(app))
                await pilot.press("escape")
                self.assertEqual((app.current, app.composer.text), ("codex", "newest waiting message"))
                self.assertEqual(app.queue, [("codex", "older waiting message")])
                self.assertTrue(app.running)
                self.assertFalse(app.panes["codex"].stopping)

                app.composer.set_value("")
                await pilot.press("escape")
                self.assertEqual(app.composer.text, "older waiting message")
                self.assertIn("esc interrupt", " ".join(app.hints()))
                app.composer.set_value("")
                await pilot.press("escape")
                await settle(pilot, app, 1)

            run(box, scenario)

    def test_local_output_is_above_live_exchange(self):
        with Sandbox() as box:
            gate = box.dir / "gate"
            os.environ["FAKE_GATE"] = str(gate)
            help_end = "A passed check is a hint"
            refused = "A reply is running: /trust waits until it ends."
            prompt = "❯ work on it"

            async def scenario(pilot, app):
                await running_gate(pilot, app, box, "codex")
                await send(pilot, app, "/help")
                await pilot.press("ctrl+end")
                await pilot.pause()
                screen = plain_screen(app)
                self.assertTrue(0 <= screen.find(help_end) < screen.find(prompt), screen)
                await send(pilot, app, "/trust")          # a refusal line is local output too
                await until(pilot, lambda: refused in plain_screen(app))
                await pilot.press("ctrl+end")
                await pilot.pause()
                screen = plain_screen(app)
                self.assertTrue(0 <= screen.find(help_end) < screen.find(refused) < screen.find(prompt), screen)
                self.assertTrue(app.running)
                gate.touch()
                await settle(pilot, app, 1)
                await send(pilot, app, "/usage")
                await pilot.press("ctrl+end")
                return plain_screen(app)

            shown = run(box, scenario, size=(146, 100))
            self.assertTrue(0 <= shown.find(help_end) < shown.find(refused) < shown.find(prompt), shown)
            self.assertGreater(shown.rfind("  usage"), shown.find(prompt), shown)
            # Local output is on the screen only: the saved chat holds no trace of it.
            kinds = {row[0] for row in box.db.execute("SELECT DISTINCT kind FROM turn_events")}
            self.assertNotIn("chat_local", kinds)

    def test_large_evidence_does_not_block_keys_and_offers_remaining_rows(self):
        with Sandbox() as box:
            read_started = threading.Event()
            release = threading.Event()
            screen_thread = threading.get_ident()
            load = history.reply_evidence

            def slow_read(db, turn):
                read_started.set()
                if threading.get_ident() != screen_thread:
                    release.wait(5)
                return load(db, turn)

            async def scenario(pilot, app):
                await send(pilot, app, "large evidence fixture")
                await settle(pilot, app, 1)
                turn = app.ws.turn_id
                files = [{"path": f"evidence-{n:04}.txt", "kind": "added"} for n in range(3200)]
                book = {"files": files, "commands": [], "source": {}, "notes": [], "text": ""}
                with box.db:
                    box.db.execute("DELETE FROM turn_events WHERE turn_id=? AND kind='chat_evidence'", (turn,))
                    box.db.execute("INSERT INTO turn_events(turn_id, seq, stamp, kind, payload) "
                                   "VALUES (?, 999, 0, 'chat_evidence', ?)", (turn, json.dumps(book)))
                with patch.object(history, "reply_evidence", side_effect=slow_read):
                    try:
                        await send(pilot, app, "/evidence")
                        await until(pilot, read_started.is_set)
                        await until(pilot, lambda: "building the evidence list…" in plain_screen(app), timeout=2)
                        await pilot.press("q")
                        self.assertEqual(app.composer.text, "q")
                    finally:
                        release.set()
                    await until(pilot, lambda: "more rows: /evidence all" in plain_screen(app))
                    screen = plain_screen(app)
                    self.assertNotIn("evidence-3199.txt", screen)
                    await send(pilot, app, "/evidence all")
                    await until(pilot, lambda: "evidence-3199.txt" in plain_screen(app))

            run(box, scenario)

    def test_commands_distinguish_unchecked_files_from_no_changes(self):
        with Sandbox() as box:
            async def scenario(pilot, app):
                await to(pilot, app, "codex")
                (box.workspace / "note.txt").unlink()
                with patch.object(folder_snapshot, "snapshot",
                                  return_value={"error": "xframe could not look at the folder in time"}):
                    await send(pilot, app, "[fake:bookcommand]")
                    await settle(pilot, app, 1)
                screen = plain_screen(app)
                self.assertIn("xframe saw: 1 command, 1 failed · files not checked", screen)
                await send(pilot, app, "[fake:bookcommand]")
                await settle(pilot, app, 2)
                lines = [line.partition("xframe saw: ")[2].rstrip() for line in plain_screen(app).splitlines()
                         if "xframe saw: " in line]
                self.assertEqual(lines[-1], "1 command, 1 failed")

            run(box, scenario, size=(146, 65))


if __name__ == "__main__":
    unittest.main()
