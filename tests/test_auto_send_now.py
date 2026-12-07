"""Send waiting chat messages into the same reply with /autosend. Stand-ins only."""
import os
import sqlite3
import unittest

from helpers import Sandbox
from test_app import plain_screen, until
from test_send_now import MID, prompts, running_gate, users
from test_step16 import run, send, settle, to
from test_step20 import said
from test_supervisor import ONE, WRITES, started, team


ON = "send now on"
OFF = "send now off"
HELP = "Send waiting messages now when you send a second one (on/off)"
REFUSED = "{} could not take it mid-run; it goes after this reply."


def gate_for(box):
    gate = box.dir / "gate"
    os.environ["FAKE_GATE"] = str(gate)
    return gate


def mid_users(box):
    return [text for _, text, mid in users(box) if mid]


def steers(box):
    return [call["argv"][-1] for call in box.calls() if call["argv"][0] == "app-server:turn/steer"]


class AutoSendNow(unittest.TestCase):
    def test_off_by_default_and_command_is_listed(self):
        with Sandbox() as box:
            gate = gate_for(box)

            async def scenario(pilot, app):
                await running_gate(pilot, app, box)
                await send(pilot, app, "first")
                await send(pilot, app, "second")
                self.assertEqual(list(app.queue), [("claude", "first"), ("claude", "second")])
                self.assertNotIn(MID, plain_screen(app))
                gate.write_text("go")
                await settle(pilot, app, 3)
                self.assertEqual(prompts(box, "claude")[1:], ["first", "second"])
                self.assertEqual(mid_users(box), [])

                await send(pilot, app, "/help")
                self.assertIn(HELP, app.help_text()[0])
                await send(pilot, app, "/shortcuts")
                self.assertIn(HELP, app.shortcuts_text()[0])
                await pilot.press("/", *"autose")
                self.assertIn("/autosend", plain_screen(app))

            run(box, scenario)

    def test_on_and_off_words_set_the_state_they_name(self):
        with Sandbox() as box:
            async def scenario(pilot, app):
                await send(pilot, app, "/autosend off")
                self.assertFalse(app.auto_send_now, "off must never switch it on")
                await send(pilot, app, "/autosend on")
                self.assertTrue(app.auto_send_now)
                await send(pilot, app, "/autosend on")
                self.assertTrue(app.auto_send_now, "on twice stays on")
                await send(pilot, app, "/autosend maybe")
                self.assertTrue(app.auto_send_now, "an unknown word changes nothing")
                self.assertIn("Use /autosend, /autosend on or /autosend off.", plain_screen(app))
                await send(pilot, app, "/autosend off")
                self.assertFalse(app.auto_send_now)
                await send(pilot, app, "/autosend")
                self.assertTrue(app.auto_send_now, "alone it still flips")

            run(box, scenario)

    def test_first_waits_second_sends_both_in_order_and_clears_the_strip(self):
        with Sandbox() as box:
            gate = gate_for(box)

            async def scenario(pilot, app):
                await send(pilot, app, "/autosend")
                await running_gate(pilot, app, box)
                strip = app.query_one("#queued")
                turn = app.ws.turn
                await send(pilot, app, "first extra")
                self.assertEqual(list(app.queue), [("claude", "first extra")])
                self.assertTrue(strip.display)
                self.assertIn("first extra", plain_screen(app))
                await send(pilot, app, "second extra")
                await pilot.pause(0.5)
                self.assertEqual(app.queue, [], "the second message should send both waiting messages")
                self.assertFalse(strip.display)
                self.assertIs(app.ws.turn, turn)
                gate.write_text("go")
                await settle(pilot, app, 1)
                logged = users(box)
                self.assertEqual(mid_users(box), ["first extra", "second extra"])
                self.assertEqual({turn_id for turn_id, _, _ in logged}, {logged[0][0]})
                self.assertNotIn("interrupted", plain_screen(app))

            run(box, scenario)

    def test_the_third_goes_into_the_same_reply_with_an_empty_queue(self):
        with Sandbox() as box:
            gate = gate_for(box)

            async def scenario(pilot, app):
                await send(pilot, app, "/autosend")
                await running_gate(pilot, app, box)
                for message in ("first", "second", "third"):
                    await send(pilot, app, message)
                gate.write_text("go")
                await settle(pilot, app, 1)
                self.assertEqual(mid_users(box), ["first", "second", "third"])

                gate.unlink()
                await running_gate(pilot, app, box)
                await send(pilot, app, "a new first")
                self.assertEqual(app.queue, [("claude", "a new first")])
                gate.write_text("go")
                await settle(pilot, app, 3)

            run(box, scenario)

    def test_refused_messages_keep_their_order_and_show_one_note(self):
        with Sandbox(FAKE_NO_STEER="1") as box:
            gate = gate_for(box)

            async def scenario(pilot, app):
                await send(pilot, app, "/autosend")
                await running_gate(pilot, app, box, "codex")
                for message in ("first", "second", "third"):
                    await send(pilot, app, message)
                self.assertEqual(said(app).count(REFUSED.format("Codex")), 1)
                self.assertEqual(steers(box), ["first"])
                self.assertEqual(app.queue, [("codex", text) for text in ("first", "second", "third")])
                self.assertTrue(app.query_one("#queued").display)
                gate.write_text("go")
                await settle(pilot, app, 4)
                self.assertEqual(prompts(box, "codex")[1:], ["first", "second", "third"])
                self.assertEqual(mid_users(box), [])

            run(box, scenario)

    def test_accepted_but_unread_messages_return_in_order_with_one_note(self):
        with Sandbox(FAKE_NO_STEER="1") as box:
            gate = gate_for(box)

            async def scenario(pilot, app):
                await send(pilot, app, "/autosend")
                await running_gate(pilot, app, box)
                for message in ("first", "second", "third"):
                    await send(pilot, app, message)
                await pilot.pause(0.4)
                self.assertEqual(app.queue, [], "Claude accepted the messages into its input stream")
                self.assertFalse(app.query_one("#queued").display)
                gate.write_text("go")
                await settle(pilot, app, 4)
                self.assertEqual(said(app).count(REFUSED.format("Claude Code")), 1)
                self.assertEqual(prompts(box, "claude")[1:], ["first", "second", "third"])
                self.assertEqual(mid_users(box), [])

            run(box, scenario, size=(146, 50))

    def test_the_supervisor_turn_is_left_alone(self):
        with team(ONE, WRITES, FAKE_ADVICE="wait") as box:
            async def scenario(pilot, app):
                await send(pilot, app, "/autosend")
                await started(pilot, app)
                await until(pilot, lambda: app.advice_waiting, timeout=30)
                key = next(iter(app.advice_waiting.values()))
                await to(pilot, app, key)
                await until(pilot, lambda: app.ws.turn is not None and app.ws.turn.sent, timeout=20)
                turn = app.ws.turn
                await send(pilot, app, "first")
                await send(pilot, app, "second")
                self.assertIn("Alt+S works on a chat reply only.", said(app))
                self.assertTrue(app.advice_waiting)
                self.assertIs(app.ws.turn, turn)
                self.assertEqual(app.queue, [(key, "first"), (key, "second")])
                self.assertEqual(steers(box), [])

            run(box, scenario, size=(146, 40))

    def test_waiting_messages_belong_to_their_own_agent(self):
        with Sandbox() as box:
            gate = gate_for(box)

            async def scenario(pilot, app):
                await send(pilot, app, "/autosend")
                await running_gate(pilot, app, box, "codex")
                await send(pilot, app, "codex extra")
                await running_gate(pilot, app, box)
                await send(pilot, app, "claude first")
                self.assertEqual(app.queue, [("codex", "codex extra"), ("claude", "claude first")])
                await send(pilot, app, "claude second")
                await pilot.pause(0.4)
                self.assertEqual(app.queue, [("codex", "codex extra")])
                self.assertTrue(app.query_one("#queued").display)
                self.assertEqual(steers(box), [])
                gate.write_text("go")
                await settle(pilot, app, 3)
                self.assertEqual(mid_users(box), ["claude first", "claude second"])
                self.assertEqual(prompts(box, "codex")[1:], ["codex extra"])

            run(box, scenario)

    def test_the_option_survives_a_restart(self):
        with Sandbox() as box:
            gate = gate_for(box)

            async def enable(pilot, app):
                await send(pilot, app, "/autosend")

            async def restart(pilot, app):
                await running_gate(pilot, app, box, "codex")
                await send(pilot, app, "first")
                await send(pilot, app, "second")
                self.assertEqual(steers(box), ["first", "second"])
                gate.write_text("go")
                await settle(pilot, app, 1)
                self.assertEqual(mid_users(box), ["first", "second"])

            run(box, enable)
            box.db.close()
            box.db = sqlite3.connect(box.db_path)
            box.db.row_factory = sqlite3.Row
            run(box, restart)

    def test_turning_it_off_leaves_waiting_messages_in_line(self):
        with Sandbox() as box:
            gate = gate_for(box)

            async def scenario(pilot, app):
                await send(pilot, app, "/autosend")
                await running_gate(pilot, app, box)
                await send(pilot, app, "first")
                await send(pilot, app, "/autosend")
                self.assertIn(ON, plain_screen(app))
                self.assertIn(OFF, plain_screen(app))
                await send(pilot, app, "second")
                self.assertEqual(app.queue, [("claude", "first"), ("claude", "second")])
                gate.write_text("go")
                await settle(pilot, app, 3)
                self.assertEqual(mid_users(box), [])
                self.assertEqual(prompts(box, "claude")[1:], ["first", "second"])

            run(box, scenario)
