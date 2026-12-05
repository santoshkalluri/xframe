"""Relay choice and display in native and mixed five-entry chats."""

import os
import unittest

from helpers import Sandbox
from test_app import plain_screen, until
from test_part3 import say
from test_start_entries import generated_profiles
from test_step16 import run, send
from test_step25 import relay_rows

from agents import profiles
import history


class RelayPartner(unittest.TestCase):
    def setUp(self):
        self.addCleanup(profiles.unload)

    async def five_entries(self, pilot, app):
        for name in ("mythos", "claude-api", "openai-api"):
            await send(pilot, app, f"/provider-{name}")
        self.assertEqual(len(app.panes), 5)

    def test_previous_entry_takes_priority_and_its_replies_cycle_first(self):
        with Sandbox(RELAY_TEST_KEY="stand-in-only") as box:
            ids = generated_profiles(box, enable=True)

            async def scenario(pilot, app):
                await self.five_entries(pilot, app)
                await say(pilot, app, "API reply")
                await send(pilot, app, "/codex")
                await say(pilot, app, "Codex first")
                await say(pilot, app, "Codex second")
                await send(pilot, app, "/provider-claude-api")
                await say(pilot, app, "newest API reply")
                await send(pilot, app, "/codex")
                await send(pilot, app, "/claude")
                seen = []
                for _ in range(5):
                    await pilot.press("ctrl+r")
                    seen.append((app.attachment and app.attachment["agent"], relay_rows(app)))
                self.assertEqual([agent for agent, _ in seen],
                                 ["codex", "codex", ids["claude-api"], ids["openai-api"], None])
                self.assertIn("Codex", seen[0][1][0])
                self.assertIn("→ Claude Code", seen[0][1][0])
                await pilot.press("alt+r")
                await until(pilot, lambda: app.auto is not None)
                self.assertEqual(app.auto["keys"], ("codex", "claude"))
                self.assertIn("auto: Codex ⇄ Claude Code", plain_screen(app))
                await pilot.press("alt+r")
                await until(pilot, lambda: not app.running)
            run(box, scenario)

    def test_last_owner_message_wins_and_idle_entries_are_skipped(self):
        with Sandbox(RELAY_TEST_KEY="stand-in-only") as box:
            generated_profiles(box, enable=True)
            gate = box.dir / "gate"
            os.environ["FAKE_GATE"] = str(gate)

            async def scenario(pilot, app):
                await self.five_entries(pilot, app)
                await say(pilot, app, "older API message")
                await send(pilot, app, "/codex")
                await say(pilot, app, "first Codex reply")
                await send(pilot, app, "/provider-claude-api")
                await say(pilot, app, "newest finished reply")
                await send(pilot, app, "/codex")
                await send(pilot, app, "[fake:gate] latest message")
                await until(pilot, lambda: app.panes["codex"].ws.turn is not None)
                await send(pilot, app, "/provider-mythos")   # never took part
                await send(pilot, app, "/claude")
                await pilot.press("ctrl+r")
                self.assertEqual(app.attachment["agent"], "codex")
                await pilot.press("escape")
                await pilot.press("alt+r")
                await until(pilot, lambda: app.auto is not None)
                self.assertEqual(app.auto["keys"], ("codex", "claude"))
                await pilot.press("alt+r")
                gate.write_text("go\n")
                await until(pilot, lambda: not app.running)
            run(box, scenario)

    def test_single_other_participant_keeps_two_entry_behavior(self):
        for five in (False, True):
            with self.subTest(five=five), Sandbox() as box:
                if five:
                    generated_profiles(box)

                async def scenario(pilot, app):
                    if five:
                        await self.five_entries(pilot, app)
                    await send(pilot, app, "/codex")
                    await say(pilot, app, "one Codex reply")
                    await send(pilot, app, "/claude")
                    await pilot.press("ctrl+r")
                    self.assertEqual(app.attachment["agent"], "codex")
                    await pilot.press("escape", "alt+r")
                    await until(pilot, lambda: app.auto is not None)
                    self.assertFalse(app.chooser.is_open)
                    self.assertEqual(app.auto["keys"], ("codex", "claude"))
                    await pilot.press("alt+r")
                    await until(pilot, lambda: not app.running)
                run(box, scenario)

    def test_picker_when_only_the_current_entry_got_an_owner_message(self):
        with Sandbox(RELAY_TEST_KEY="stand-in-only") as box:
            generated_profiles(box, enable=True)

            async def scenario(pilot, app):
                await self.five_entries(pilot, app)
                await send(pilot, app, "/codex")
                await say(pilot, app, "owner message")
                # Use the existing auto feature to bring in other participants without
                # introducing another owner message. A saved chat has no previous selection.
                for name in ("claude-api", "openai-api", "mythos"):
                    await send(pilot, app, f"/provider-{name}")
                    other = app.current
                    await send(pilot, app, "/codex")
                    item = next(r for r in history.finished_replies(app.ws.db, app.thread.id)
                                if r["agent"] == "codex")
                    app.auto = {"keys": ("codex", other), "done": 0, "max": 1, "proposal": None, "ball": None}
                    await app.auto_pass(item, other)
                    await until(pilot, lambda: not app.running and app.auto is None)
                await say(pilot, app, "another owner message")
                await app.resume_conversation(app.thread.id)
                self.assertEqual(app.current, "codex")
                self.assertEqual(len(app.panes), 5)
                await pilot.press("alt+r")
                await until(pilot, lambda: app.chooser.is_open or app.auto is not None)
                self.assertIsNone(app.auto)
                picker = app.chooser.picker
                self.assertIn("pass replies between Codex and", picker.title)
                self.assertEqual({choice.cells[0][0] for choice in picker.choices},
                                 {"claude-api", "openai-api", "mythos"})
                self.assertIn(app.entry_name(app.current), plain_screen(app))
                await pilot.press("enter")
                await until(pilot, lambda: app.auto is not None)
                self.assertFalse(app.chooser.is_open)
                await pilot.press("alt+r")
                await until(pilot, lambda: not app.running)
            run(box, scenario)

    def test_two_entries_of_one_agent_are_named_by_model(self):
        with Sandbox() as box:
            async def scenario(pilot, app):
                await send(pilot, app, "/codex")
                await send(pilot, app, "/model gpt-6.2-astra")
                await say(pilot, app, "Astra reply")
                app.apply_model("gpt-6.2-sol")
                await say(pilot, app, "Sol reply")
                await pilot.press("ctrl+r")
                source = app.entry_name("codex")
                target = app.entry_name(app.current)
                self.assertNotEqual(source, target)
                self.assertIn(f"{source}'s last reply is attached → {target}", plain_screen(app))
            run(box, scenario)
