import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
sys.path.insert(0, str(Path(__file__).resolve().parent))

import os
import unittest

from helpers import Sandbox
from test_app import agents_row, plain_screen, until
from test_part3 import say
from test_step16 import run, send
from test_step26 import gesture


ASTRA = "gpt-6.2-astra"
SOL = "gpt-6.2-sol"


async def choose(pilot, app, model, effort):
    await send(pilot, app, f"/model {model}")
    await send(pilot, app, f"/effort {effort}")


async def reopen(pilot, app, chat):
    await send(pilot, app, "/sessions")
    await pilot.press("enter")
    await until(pilot, lambda: app.thread.id == chat and not app.chooser.is_open)
    await pilot.pause()


async def exit_chat(pilot, app):
    app.composer.set_value("/exit")
    await pilot.press("enter")


async def step(pilot, app, arrow):
    await gesture(pilot, app, [(0, "tab"), (0.05, arrow)])


class NextSend(unittest.TestCase):
    def assert_screen(self, screen, name, model, effort):
        with self.subTest(surface="band", model=model):
            self.assertIn(f"{name} {model} {effort} ", agents_row(screen))
        with self.subTest(surface="input", model=model):
            # The input names the selected entry: the agent, with its model when the agent has several entries.
            lines = [line.strip() for line in screen.splitlines()]
            self.assertTrue({f"❯ Message {name}", f"❯ Message {name} {model}"} & set(lines), lines[-8:])

    async def check_send(self, box, pilot, app, model, effort, *, agent="codex", session=None, label=None):
        screen = plain_screen(app)
        prompt = "Send with the choice shown"
        await say(pilot, app, prompt)
        call = box.turn_calls()[-1]
        self.assert_screen(screen, "Codex" if agent == "codex" else "Claude Code", label or model, effort)
        with self.subTest(surface="agent arguments", model=model):
            self.assertEqual(call["agent"], agent)
            argv = call["argv"]
            self.assertEqual(argv[-1], prompt)
            if agent == "codex":
                self.assertEqual(argv[0], "app-server:turn/start")
                self.assertEqual(argv[2:4], [model, effort])
                if session:
                    self.assertEqual(argv[1], session)
            else:
                self.assertEqual(argv[argv.index("--model") + 1], model)
                self.assertEqual(argv[argv.index("--effort") + 1], effort)

    def test_used_entry_reopens_with_its_own_choice(self):
        with Sandbox() as box:
            async def save(pilot, app):
                await send(pilot, app, "/codex")
                await choose(pilot, app, SOL, "low")
                await say(pilot, app, "Use Sol in this chat")
                chat, session = app.thread.id, app.ws.session
                await send(pilot, app, "/new")
                await choose(pilot, app, ASTRA, "high")
                await say(pilot, app, "Use Astra in another chat")
                return chat, session

            chat, session = run(box, save)

            async def again(pilot, app):
                await app.resume_conversation(chat)
                await self.check_send(box, pilot, app, SOL, "low", session=session)

            run(box, again)

    def test_unused_agent_choice_is_the_target_on_reopen(self):
        with Sandbox() as box:
            async def save(pilot, app):
                await send(pilot, app, "/codex")
                await say(pilot, app, "Save the chat with only Codex used")
                await send(pilot, app, "/claude")
                await choose(pilot, app, "sonnet", "medium")
                chat = app.thread.id
                await exit_chat(pilot, app)
                return chat

            chat = run(box, save)

            async def again(pilot, app):
                await reopen(pilot, app, chat)
                await self.check_send(box, pilot, app, "sonnet", "medium", agent="claude", label="sonnet 5.5")

            run(box, again)

    def test_an_agent_only_tabbed_to_is_the_target_on_reopen(self):
        with Sandbox() as box:
            async def save(pilot, app):
                await send(pilot, app, "/claude")
                await say(pilot, app, "Claude Code speaks last")
                await send(pilot, app, "/codex")                 # selected, no model chosen, nothing sent
                chat = app.thread.id
                await exit_chat(pilot, app)
                return chat

            chat = run(box, save)

            async def again(pilot, app):
                await reopen(pilot, app, chat)
                selected = app.agent_of(app.current)
                await say(pilot, app, "For the agent I had selected")
                return selected, box.turn_calls()[-1]["agent"]

            self.assertEqual(run(box, again), ("codex", "codex"))

    def test_second_codex_entry_is_restored_without_a_selection_key(self):
        with Sandbox() as box:
            async def save(pilot, app):
                await send(pilot, app, "/codex")
                await send(pilot, app, "/effort high")
                await say(pilot, app, "Save the Astra entry")
                first = app.ws.session
                await step(pilot, app, "down")
                await send(pilot, app, "/effort")
                await pilot.press("down", "down", "enter")
                await pilot.pause()
                chat = app.thread.id
                await exit_chat(pilot, app)
                return chat, first

            chat, first = run(box, save)

            async def again(pilot, app):
                await reopen(pilot, app, chat)
                await self.check_send(box, pilot, app, SOL, "medium")
                sol_call = box.turn_calls()[-1]["argv"]
                with self.subTest(surface="second entry session"):
                    self.assertNotEqual(sol_call[1], first)
                await send(pilot, app, f"/model {ASTRA}")
                await self.check_send(box, pilot, app, ASTRA, "high", session=first)

            run(box, again)

    def test_reopening_after_exit_keeps_a_selected_used_second_entry(self):
        with Sandbox() as box:
            async def save(pilot, app):
                await send(pilot, app, "/codex")
                await send(pilot, app, "/effort high")
                await say(pilot, app, "Start on Astra")
                await step(pilot, app, "down")
                await send(pilot, app, "/effort medium")
                await say(pilot, app, "Use Sol")
                session = app.ws.session
                await send(pilot, app, f"/model {ASTRA}")
                await say(pilot, app, "Astra speaks last")
                await send(pilot, app, f"/model {SOL}")
                chat = app.thread.id
                await exit_chat(pilot, app)
                return chat, session

            chat, session = run(box, save)

            async def again(pilot, app):
                await reopen(pilot, app, chat)
                await self.check_send(box, pilot, app, SOL, "medium", session=session)

            run(box, again)

    def test_new_chat_inherits_unsent_model_and_effort(self):
        with Sandbox() as box:
            async def scenario(pilot, app):
                await send(pilot, app, "/codex")
                await choose(pilot, app, SOL, "medium")
                await send(pilot, app, "/new")
                await self.check_send(box, pilot, app, SOL, "medium")

            run(box, scenario)

    def test_tab_down_and_up_use_the_reopened_entry_choices(self):
        with Sandbox() as box:
            async def save(pilot, app):
                await send(pilot, app, "/codex")
                await send(pilot, app, "/effort low")
                await say(pilot, app, "Start from Astra")
                chat, session = app.thread.id, app.ws.session
                await step(pilot, app, "down")
                await send(pilot, app, "/effort medium")
                await exit_chat(pilot, app)
                return chat, session

            chat, session = run(box, save)

            async def again(pilot, app):
                await reopen(pilot, app, chat)
                await step(pilot, app, "up")
                await self.check_send(box, pilot, app, ASTRA, "low", session=session)
                await step(pilot, app, "down")
                await self.check_send(box, pilot, app, SOL, "medium")

            run(box, again)

    def test_model_and_effort_commands_apply_in_place(self):
        with Sandbox() as box:
            async def scenario(pilot, app):
                await send(pilot, app, "/codex")
                await choose(pilot, app, ASTRA, "high")
                await say(pilot, app, "Establish the session")
                session = app.ws.session
                await choose(pilot, app, SOL, "medium")
                await self.check_send(box, pilot, app, SOL, "medium", session=session)

            run(box, scenario)

    def test_the_running_line_keeps_its_settings_when_the_next_send_changes(self):
        with Sandbox() as box:
            gate = box.dir / "release"
            os.environ["FAKE_BOOK_GATE"] = str(gate)

            async def scenario(pilot, app):
                await send(pilot, app, "/codex")
                await choose(pilot, app, ASTRA, "high")
                self.assert_screen(plain_screen(app), "Codex", ASTRA, "high")
                await send(pilot, app, "Run on Astra [fake:bookexternal]")
                try:
                    await until(pilot, gate.with_suffix(".ready").exists)
                    await choose(pilot, app, SOL, "medium")
                    screen = plain_screen(app)
                    self.assert_screen(screen, "Codex", SOL, "medium")
                    with self.subTest(surface="running line"):
                        self.assertRegex(screen, r"Codex  gpt-6\.2-astra high  working")
                    self.assertEqual(box.turn_calls()[-1]["argv"][2:4], [ASTRA, "high"])
                finally:
                    gate.touch()
                await until(pilot, lambda: not app.running)
                await self.check_send(box, pilot, app, SOL, "medium")

            run(box, scenario)

    def test_default_commands_drop_the_previous_turns_choices(self):
        with Sandbox() as box:
            async def save(pilot, app):
                await send(pilot, app, "/codex")
                await choose(pilot, app, SOL, "medium")
                await say(pilot, app, "Start on Sol")
                return app.thread.id, app.ws.session

            chat, session = run(box, save)

            async def again(pilot, app):
                await reopen(pilot, app, chat)
                for command in ("/model", "/effort"):
                    await send(pilot, app, command)
                    await until(pilot, lambda: app.chooser.is_open)
                    if app.chooser.index:
                        await pilot.press(*(["up"] * app.chooser.index))
                    self.assertEqual(app.chooser.current().value, "")  # Default
                    await pilot.press("enter")
                    await pilot.pause()
                await self.check_send(box, pilot, app, ASTRA, "high", session=session)

            run(box, again)

    def test_second_start_keeps_the_selected_model_before_any_key(self):
        with Sandbox() as box:
            async def save(pilot, app):
                await send(pilot, app, "/codex")
                await send(pilot, app, "/effort high")
                await say(pilot, app, "Start with Astra")
                await step(pilot, app, "down")
                await send(pilot, app, "/effort medium")
                await exit_chat(pilot, app)

            run(box, save)

            async def again(pilot, app):
                await self.check_send(box, pilot, app, SOL, "medium")

            run(box, again)


if __name__ == "__main__":
    unittest.main()
