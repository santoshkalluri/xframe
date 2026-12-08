"""Send waiting chat messages into the same reply by default. Stand-ins only."""
import os
import unittest

from helpers import Sandbox
from test_app import plain_screen, until
from test_send_now import prompts, running_gate, users
from test_step16 import run, send, settle, to
from test_step20 import said
from test_supervisor import ONE, WRITES, started, team


ALWAYS = "Send now is always on: a second message sends the waiting ones (alt+s sends one right away)."
HELP = ("The first follow-up waits. A second sends both in order into the running reply. "
        "Alt+S sends one waiting message right away.")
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
    def test_old_command_is_hidden_and_help_explains_waiting_messages(self):
        with Sandbox() as box:
            async def scenario(pilot, app):
                for text in (app.help_text()[0], app.shortcuts_text()[0]):
                    self.assertNotIn("/autosend", text)
                    self.assertIn(HELP, text)
                await pilot.press("/", *"autose")
                self.assertNotIn("/autosend", plain_screen(app))

            run(box, scenario)

    def test_old_command_always_answers_with_the_same_line(self):
        with Sandbox() as box:
            async def scenario(pilot, app):
                for suffix in ("", " on", " off", " maybe"):
                    before = said(app)
                    await send(pilot, app, "/autosend" + suffix)
                    self.assertEqual(said(app)[len(before):], [ALWAYS])
                self.assertEqual(box.turn_calls(), [])

            run(box, scenario)

    def test_first_waits_second_sends_both_in_order_and_clears_the_strip(self):
        with Sandbox() as box:
            gate = gate_for(box)

            async def scenario(pilot, app):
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

    def test_saved_off_is_ignored_and_left_in_place(self):
        with Sandbox() as box:
            gate = gate_for(box)
            box.db.execute("INSERT INTO settings VALUES ('autosend', 'off')")
            box.db.commit()
            queries = []
            box.db.set_trace_callback(queries.append)

            async def scenario(pilot, app):
                await running_gate(pilot, app, box, "codex")
                await send(pilot, app, "first")
                await send(pilot, app, "second")
                await until(pilot, lambda: steers(box) == ["first", "second"], timeout=3)
                gate.touch()
                await settle(pilot, app, 1)
                self.assertEqual(mid_users(box), ["first", "second"])
                await send(pilot, app, "/autosend on")

            run(box, scenario)
            self.assertFalse(any("'autosend'" in query.lower() for query in queries))
            saved, = box.db.execute("SELECT value FROM settings WHERE key='autosend'").fetchone()
            self.assertEqual(saved, "off")

    def test_old_off_command_does_not_change_a_waiting_message_or_the_next_send(self):
        with Sandbox() as box:
            gate = gate_for(box)

            async def scenario(pilot, app):
                await running_gate(pilot, app, box)
                await send(pilot, app, "first")
                await send(pilot, app, "/autosend off")
                self.assertEqual(app.queue, [("claude", "first")])
                await send(pilot, app, "second")
                await until(pilot, lambda: not app.queue, timeout=3)
                gate.touch()
                await settle(pilot, app, 1)
                self.assertEqual(mid_users(box), ["first", "second"])

            run(box, scenario)
