import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
sys.path.insert(0, str(Path(__file__).resolve().parent))

import json
import unittest
from unittest.mock import patch

from textual import constants, events

from helpers import Sandbox
from test_app import plain_screen, until
from test_step16 import run, settle, to
from ui.paste import SafePasteParser


async def keys_in_one_burst(app, *keys):
    # Handle the keys before the app's separate message loop can run a send.
    for key in keys:
        await app.composer._on_key(events.Key(key, None))


def deliveries(box):
    return [(call["agent"], call["argv"][-1]) for call in box.turn_calls()]


class ChatBasics(unittest.TestCase):
    def test_enter_keeps_its_recipient_when_tab_follows(self):
        with Sandbox() as box:
            async def scenario(pilot, app):
                await to(pilot, app, "claude")
                original = "  send to Claude  "
                app.composer.set_value(original)
                await keys_in_one_burst(app, "enter", "tab")
                self.assertEqual(app.input_target, "codex")       # the tap shows it at once
                await settle(pilot, app, 1)
                self.assertEqual(deliveries(box), [("claude", original)])
                app.end_switch_mode()                # the tap settles now, as the next key would do

                await to(pilot, app, "claude")
                app.composer.set_value("before /codex")
                await keys_in_one_burst(app, "enter")
                app.composer.set_value("/codex")
                await keys_in_one_burst(app, "enter")
                await settle(pilot, app, 2)
                self.assertEqual(app.current, "codex")
                self.assertEqual(deliveries(box)[-1], ("claude", "before /codex"))

            run(box, scenario)

    def test_two_enters_take_the_composer_once(self):
        with Sandbox() as box:
            async def scenario(pilot, app):
                await to(pilot, app, "claude")
                app.composer.set_value("one delivery only")
                await keys_in_one_burst(app, "enter", "enter")
                await settle(pilot, app, 1)
                self.assertEqual(deliveries(box), [("claude", "one delivery only")])
                self.assertEqual(app.composer.text, "")

            run(box, scenario)

    def test_raw_alt_enter_is_newline_and_lone_escape_is_still_escape(self):
        for chunks in (("\x1b\r",), ("\x1b", "\r")):
            with self.subTest(chunks=chunks):
                parser = SafePasteParser()
                self.assertEqual([event.key for chunk in chunks for event in parser.feed(chunk)],
                                 ["alt+enter"])

        parser = SafePasteParser()
        with patch("ui.paste.time.monotonic", return_value=10.0) as clock:
            self.assertEqual(list(parser.feed("\x1b")), [])
            clock.return_value += constants.ESCAPE_DELAY / 2
            self.assertEqual(list(parser.tick()), [])
            clock.return_value += constants.ESCAPE_DELAY
            self.assertEqual([event.key for event in parser.feed("\r")], ["escape", "enter"])

        with Sandbox() as box:
            async def scenario(pilot, app):
                await to(pilot, app, "claude")
                app.composer.set_value("first line")
                for event in SafePasteParser().feed("\x1b\r"):
                    await app.composer._on_key(event)
                self.assertEqual(app.composer.text, "first line\n")
                self.assertFalse(deliveries(box))
                app.composer.insert("second line")
                await keys_in_one_burst(app, "enter")
                await settle(pilot, app, 1)
                self.assertEqual(deliveries(box), [("claude", "first line\nsecond line")])

            run(box, scenario)

    def test_stopped_message_waits_for_an_empty_input(self):
        with Sandbox() as box:
            async def scenario(pilot, app):
                await to(pilot, app, "claude")
                stopped = "  Codex message  "
                claude_draft = "  Claude draft  "
                app.composer.set_value(claude_draft)
                app.give_back(stopped, "codex")
                await pilot.pause()
                self.assertEqual(app.current, "claude")
                self.assertEqual(app.composer.text, claude_draft)
                notice = "your message to Codex was not sent; press Up on an empty input to get it back"
                await until(pilot, lambda: notice in plain_screen(app))
                self.assertEqual(plain_screen(app).count(notice), 1)
                await to(pilot, app, "codex")
                self.assertEqual(app.composer.text, claude_draft)
                await to(pilot, app, "claude")
                self.assertEqual(app.composer.text, claude_draft)
                await keys_in_one_burst(app, "enter")
                await settle(pilot, app, 1)
                self.assertEqual(deliveries(box), [("claude", claude_draft)])
                await pilot.press("up")
                self.assertEqual(app.composer.text, stopped)

                app.composer.set_value("")
                app.start_ask("task", "A question over the input")
                app.give_back(stopped, "codex")
                self.assertEqual(app.composer.text, "")
                app.cancel_ask()
                await pilot.press("up")
                self.assertEqual(app.composer.text, stopped)

            run(box, scenario)

    def test_pasted_tabs_reach_the_agent_and_the_saved_turn(self):
        with Sandbox() as box:
            async def scenario(pilot, app):
                await to(pilot, app, "claude")
                for turn, payload in enumerate(("a\tb", "column\tß x  \n" * 35 + "end\t "), 1):
                    await app.composer._on_paste(events.Paste(payload))
                    await keys_in_one_burst(app, "enter")
                    await settle(pilot, app, turn)
                    self.assertEqual(deliveries(box)[-1], ("claude", payload))
                    (saved,) = box.db.execute(
                        "SELECT payload FROM turn_events WHERE kind='user' "
                        "ORDER BY turn_id DESC, seq DESC LIMIT 1"
                    ).fetchone()
                    self.assertEqual(json.loads(saved)["text"], payload)

            run(box, scenario)


if __name__ == "__main__":
    unittest.main()
