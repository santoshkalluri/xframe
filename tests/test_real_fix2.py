import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
sys.path.insert(0, str(Path(__file__).resolve().parent))

import json
import re
import unittest
from unittest.mock import patch

from textual import constants

import history
import redact
import sessions
from helpers import Sandbox
from test_app import plain_screen, until
from test_part3 import say
from test_step16 import run, send, to
from ui.app import relay_prompt
from ui.paste import SafePasteParser


class LongWork(unittest.TestCase):
    def test_drafts_save_while_open_and_follow_the_chat(self):
        with Sandbox() as box:
            fresh = "before the first message"
            draft = "keep this draft\nAPI_KEY=generated-for-this-test"
            parked = "another unsent message\twith its spacing"

            def saved_drafts():
                return [row[0] for row in box.db.execute("SELECT value FROM settings WHERE key LIKE 'draft:%'")]

            async def start(pilot, app):
                app.composer.set_value(fresh)
                app.exit()                     # no time for the debounce to fire

            run(box, start)

            async def edit(pilot, app):
                self.assertEqual(app.composer.text, fresh)
                await say(pilot, app, "make a saved chat")
                app.composer.set_value(draft)
                app.give_back(parked)
                await pilot.pause(0.7)
                saved = " ".join(saved_drafts())
                self.assertIn("keep this draft", saved)
                self.assertNotIn("generated-for-this-test", saved)
                self.assertNotIn(fresh, saved)
                await app.new_conversation()
                self.assertEqual(app.composer.text, "")
                self.assertFalse(app.unsent)
                app.composer.set_value("another folder draft")
                app.exit()
                return box.db.execute("SELECT native_id FROM agent_sessions").fetchone()[0]

            session = run(box, edit)

            async def reopen(pilot, app):
                self.assertEqual(app.composer.text, "another folder draft")
                await app.resume_session(session)
                self.assertEqual(app.composer.text, redact.text(draft))
                app.composer.set_value("")
                await pilot.press("up")
                self.assertEqual(app.composer.text, parked)
                app.composer.set_value("")
                app.exit()
            run(box, reopen)

            async def empty(pilot, app):
                await app.resume_session(session)
                self.assertEqual(app.composer.text, "")
                self.assertFalse(app.unsent)
                self.assertEqual(len(saved_drafts()), 1)       # only the folder draft
            run(box, empty)

    def test_unbound_alt_letter_and_late_printable_keys(self):
        start = "\x1b"
        phrase = "Build a command-line"
        with patch("ui.paste.time.monotonic", return_value=10.0) as clock:
            def printable(events):
                return "".join(e.character for e in events if e.is_printable and e.character)

            first = SafePasteParser()
            keys = list(first.feed(start + phrase + start))
            clock.return_value += 1
            keys.extend(first.tick())
            keys.extend(first.feed("^"))
            clock.return_value += 1
            keys.extend(first.tick())
            self.assertEqual(printable(keys), "uild a command-line^")

            parser = SafePasteParser()
            keys = list(parser.feed("\x1b[999^plain"))
            clock.return_value += 1
            keys.extend(parser.tick())
            self.assertEqual(printable(keys), "plain")

            for gap in (0.1, 0.6):
                with self.subTest(gap=gap), patch.object(constants, "ESCAPE_DELAY", 0.03):
                    parser = SafePasteParser()
                    self.assertEqual(list(parser.feed(start)), [])
                    clock.return_value += gap
                    keys = list(parser.feed(phrase))
                    self.assertEqual(keys[0].key, "escape")
                    self.assertEqual(printable(keys), phrase)
            self.assertEqual([key.key for key in SafePasteParser().feed(start + "r")], ["alt+r"])

    def test_help_uses_the_running_chat_entry(self):
        with Sandbox() as box:
            (box.claude_home / "settings.json").write_text(json.dumps({"model": "fable"}))

            async def scenario(pilot, app):
                await to(pilot, app, "claude")
                await send(pilot, app, "/model opus")
                await send(pilot, app, "still working [fake:hang]")
                await until(pilot, lambda: app.pane.ws.turn is not None)
                model = app.display_model(app.current)
                self.assertIn("opus", model)
                await send(pilot, app, "/help")
                await until(pilot, lambda: "Agents run with your own settings" in plain_screen(app))
                self.assertRegex(plain_screen(app), rf"Claude Code\s+working.*model {re.escape(model)}")
                app.stop_reply(app.pane)
                await until(pilot, lambda: not app.running)
                app.queue.append(("claude", "waiting to send"))
                self.assertRegex(app.help_text()[0].plain, r"Claude Code\s+waiting")
                app.pane.needs = "trust"
                self.assertRegex(app.help_text()[0].plain, r"Claude Code\s+needs you")
            run(box, scenario)

    def test_relay_retries_an_unfinished_second_pass(self):
        with Sandbox() as box:
            async def first_pass(pilot, app):
                await to(pilot, app, "codex")
                await say(pilot, app, "first reply")
                sessions.set_setting(app.ws.db, "auto.passes", "1")
                await to(pilot, app, "claude")
                await pilot.press("alt+r")
                await until(pilot, lambda: app.auto is not None or app.turns_finished > 1)
                await until(pilot, lambda: app.auto is None and not app.running)
                conversation = app.thread.id
                item = history.finished_replies(app.ws.db, conversation)[0]
                self.assertEqual(item["agent"], "claude")
                codex = app.panes["codex"].ws.session
                # The process died after saving the relay prompt, leaving a running row.
                attempt = history.TurnLog(app.ws.db, codex, "codex")
                attempt.event("user", text=relay_prompt("", item), relay="Claude Code", relay_turn=item["id"])
                return conversation, codex, item
            conversation, codex, item = run(box, first_pass)

            async def restart(pilot, app):
                await app.resume_conversation(conversation)
                self.assertIsNone(app.auto)
                self.assertFalse(history.received(app.ws.db, codex, item))
                await pilot.press("alt+r")
                retry = "Auto on: Codex gets Claude Code's reply again (its last turn did not finish)"
                await until(pilot, lambda: retry in plain_screen(app))
                await until(pilot, lambda: app.auto is None and not app.running)
                self.assertTrue(history.received(app.ws.db, codex, item))
                failed = history.TurnLog(app.ws.db, codex, "codex")
                failed.event("user", text=relay_prompt("", item), relay="Claude Code", relay_turn=item["id"])
                failed.finish(1, "failed")
                self.assertTrue(history.received(app.ws.db, codex, item))  # a later failure changes nothing
            run(box, restart)


if __name__ == "__main__":
    unittest.main()
