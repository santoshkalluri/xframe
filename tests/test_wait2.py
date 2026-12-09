"""Hard-close recovery through the terminal. Only generated chats and stand-ins."""
import os
import signal
import unittest

from helpers import Sandbox
from test_route1 import terminal, received


class WaitingRecovery(unittest.TestCase):
    def test_wait_and_draft_survive_kill(self):
        with Sandbox() as box:
            os.environ["FAKE_GATE"] = str(box.dir / "gate")
            with terminal(box) as app:
                app.send("route one opening [fake:gate]")
                received(app, "route one opening")
                app.send("remember indigo")
                app.wait_screen("waiting  ")
                app.type("unfinished draft")
                app.wait_screen("unfinished draft")
                app.stop(signal.SIGKILL)
                app.start(ready="when xframe closed")
                screen = app.wait_screen("when xframe closed")
                self.assertIn("remember indigo", screen)
                self.assertIn("unfinished draft", screen)
                self.assertEqual(len(box.turn_calls()), 1)

    def test_live_owner_then_takeover(self):
        from pathlib import Path
        from test_route1 import Terminal
        import redact

        words = "keep token=generated_wait2_example_secret"
        with Sandbox() as box:
            os.environ["FAKE_GATE"] = str(box.dir / "gate")
            with terminal(box) as owner:
                owner.send("route one opening [fake:gate]")
                received(owner, "route one opening")
                owner.send(words)
                owner.wait_screen("waiting  ")
                other = Terminal(box, Path(box.dir) / "second.sock", False)
                try:
                    other.start(ready="waiting in another window")
                    other.keys("Enter")
                    self.assertEqual(len(box.turn_calls()), 1)
                    owner.stop(signal.SIGKILL)
                    other.open_chat()
                    screen = other.wait_screen("when xframe closed")
                    self.assertNotIn(words, screen)
                    self.assertIn(redact.terminal(words), screen)
                    other.keys("Enter")
                    received(other, words)
                    other.wait(lambda: not box.db.execute("SELECT 1 FROM waiting_messages").fetchone(),
                               "receipt in history")
                    self.assertEqual([c["argv"][-1] for c in box.turn_calls()].count(words), 1)
                finally:
                    other.close()

    def test_plain_lines_and_partial_input_after_kill(self):
        with Sandbox() as box:
            os.environ["FAKE_GATE"] = str(box.dir / "gate")
            with terminal(box, plain=True) as app:
                app.send("route one opening [fake:gate]")
                received(app, "route one opening")
                app.send("first plain")
                app.send("second plain")
                app.type("unfinished plain")
                app.wait(lambda: any("unfinished plain" in row[0] for row in box.db.execute(
                    "SELECT value FROM settings WHERE key LIKE 'draft:chat:%'")), "partial input on disk")
                app.stop(signal.SIGKILL)
                app.start(ready="when xframe closed")
                screen = app.wait_screen("unfinished plain")
                self.assertIn("first plain", screen)
                self.assertIn("second plain", screen)
                self.assertEqual(len(box.turn_calls()), 1)
                app.keys("Enter")
                received(app, "first plain")
                self.assertFalse(any(call["argv"][-1] == "second plain" for call in box.turn_calls()))

    def test_receipt_rollback_and_ordered_attachment_takeover(self):
        import history
        import saved_find
        import sessions
        import waiting
        from workspace import Workspace

        with Sandbox() as box:
            ws = Workspace(box.db, box.workspace)
            ws.session = sessions.create_session(box.db, "claude", box.workspace, "generated")
            ws.thread.id = ws.session
            target = [ws.session, None, "claude", "", ""]
            window, next_window = waiting.Window(box.db), waiting.Window(box.db)
            try:
                item = {"id": 12, "agent": "codex", "text": "generated relay", "session": "generated"}
                relay = window.put(ws, target, waiting.Outgoing("wire relay", "typed relay", "Codex", item))
                # A real quote reference has a label and source turn, resolved only on sending.
                quote_item = dict(quote=True, conversation=ws.session, session=ws.session, id=9,
                                  chat="sample", date="today", speaker="Claude Code", size=64)
                quote = window.put(ws, target, saved_find.Quote("words", "words", quote_item))
                window.put(ws, target, relay, now=True)
                window.reorder(ws.thread.id, [("claude", quote), ("claude", relay)])
                self.assertFalse(next_window.open(ws.thread.id))
                window.lock.release()
                recovered = next_window.open(ws.thread.id)
                self.assertEqual([dest for dest, _ in recovered], [target, target])
                first, second = [message for _, message in recovered]
                self.assertIsInstance(first, saved_find.Quote)
                self.assertEqual(first.item, quote_item)
                self.assertEqual((str(second), second.shown, second.relay, second.item),
                                 ("wire relay", "typed relay", "Codex", item))
                self.assertEqual(box.db.execute("SELECT send_now FROM waiting_messages WHERE id=?",
                                                (relay.waiting_id,)).fetchone()[0], 1)
                box.db.execute("CREATE TEMP TRIGGER fail_user BEFORE INSERT ON turn_events "
                               "WHEN NEW.kind='user' BEGIN SELECT RAISE(ABORT,'interrupted write'); END")
                log = history.TurnLog(box.db, ws.session, "claude", None)
                log.event("user", waiting_id=relay.waiting_id, text=str(relay))
                self.assertTrue(log.error)
                self.assertTrue(box.db.execute("SELECT 1 FROM waiting_messages WHERE id=?",
                                               (relay.waiting_id,)).fetchone())
                self.assertFalse(box.db.execute("SELECT 1 FROM turn_events WHERE kind='user'").fetchone())
                box.db.execute("DROP TRIGGER fail_user")
                log = history.TurnLog(box.db, ws.session, "claude", None)
                log.event("user", waiting_id=relay.waiting_id, text=str(relay))
                self.assertFalse(log.error)
                self.assertEqual([row[0] for row in box.db.execute("SELECT id FROM waiting_messages")],
                                 [quote.waiting_id])
            finally:
                window.lock.release()
                next_window.lock.release()

    def test_kill_between_agent_read_and_acknowledgement(self):
        """Hold the stand-in's acknowledgement after it reads, then kill xframe."""
        with Sandbox() as box:
            gate = box.dir / "gate"
            os.environ["FAKE_GATE"] = str(gate)
            os.environ["FAKE_STEER_ACK_GATE"] = str(box.dir / "hold-echo")
            with terminal(box) as app:
                app.send("route one opening [fake:gate]")
                received(app, "route one opening")
                words = "unconfirmed violet"
                app.send(words)
                app.wait_screen("waiting  ")
                app.send("another follow-up")
                app.wait_screen("sent while it works")
                gate.touch()
                app.wait(lambda: any(c["argv"] == ["stream:read", words] for c in box.calls()), "agent read")
                app.stop(signal.SIGKILL)
                app.start(ready="delivery unconfirmed")
                screen = app.screen()
                self.assertIn(words, screen)
                self.assertEqual([c["argv"] for c in box.calls()].count(["stream:read", words]), 1)
                self.assertFalse(any(c["argv"][-1] == words for c in box.turn_calls()))
