import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
sys.path.insert(0, str(Path(__file__).resolve().parent))

import unittest

from helpers import Sandbox
from test_part3 import say
from test_step16 import run, send


def choices(app):
    ws = app.panes["claude"].ws
    return ws.entry_model, ws.entry_effort


async def choose(pilot, app, model, effort):
    await send(pilot, app, "/claude")
    await send(pilot, app, f"/model {model}")
    await send(pilot, app, f"/effort {effort}")


class ChatChoices(unittest.TestCase):
    def test_unused_model_and_effort_survive_reopen_and_first_message(self):
        with Sandbox() as box:
            async def save(pilot, app):
                await send(pilot, app, "/codex")
                await say(pilot, app, "only Codex has spoken")
                await choose(pilot, app, "claude-opus-5-5", "low")
                self.assertIsNone(app.ws.session)
                return app.thread.id

            chat = run(box, save)

            async def reopen(pilot, app):
                await send(pilot, app, "/sessions")
                await pilot.press("enter")
                await pilot.pause()
                self.assertEqual(app.thread.id, chat)
                self.assertIsNone(app.panes["claude"].ws.session)
                self.assertEqual(choices(app), ("claude-opus-5-5", "low"))
                await send(pilot, app, "/claude")
                await say(pilot, app, "first Claude message")
                argv = box.turn_calls()[-1]["argv"]
                self.assertEqual(argv[argv.index("--model") + 1], "claude-opus-5-5")
                self.assertEqual(argv[argv.index("--effort") + 1], "low")
                await app.resume_conversation(chat)
                self.assertEqual(app.entries_of("claude"), ["claude"])
                self.assertEqual(choices(app), ("claude-opus-5-5", "low"))

            run(box, reopen)

    def test_two_chats_keep_different_unused_choices(self):
        with Sandbox() as box:
            async def save(pilot, app):
                await send(pilot, app, "/codex")
                await say(pilot, app, "save the first chat")
                first = app.thread.id
                await choose(pilot, app, "claude-opus-5-5", "low")
                await send(pilot, app, "/new")
                self.assertEqual(choices(app), ("claude-opus-5-5", "low"))
                await send(pilot, app, "/codex")
                await say(pilot, app, "save the second chat")
                await choose(pilot, app, "sonnet", "medium")
                return first, app.thread.id

            first, second = run(box, save)

            async def reopen(pilot, app):
                self.assertEqual(choices(app), ("sonnet", "medium"))
                for chat, expected in ((first, ("claude-opus-5-5", "low")),
                                       (second, ("sonnet", "medium"))):
                    await app.resume_conversation(chat)
                    model, effort = choices(app)
                    with self.subTest(choice="model", expected=expected[0]):
                        self.assertEqual(model, expected[0])
                    with self.subTest(choice="effort", expected=expected[1]):
                        self.assertEqual(effort, expected[1])
                    self.assertIsNone(app.panes["claude"].ws.session)

            run(box, reopen)

    def test_a_browsed_second_entry_becomes_a_session_without_a_duplicate(self):
        with Sandbox() as box:
            async def save(pilot, app):
                await choose(pilot, app, "sonnet", "medium")
                await say(pilot, app, "first Claude entry")
                self.assertEqual(app.apply_model("opus"), "new")
                await send(pilot, app, "/effort low")
                self.assertIsNone(app.ws.session)
                await send(pilot, app, "/codex")
                return app.thread.id

            chat = run(box, save)

            async def reopen(pilot, app):
                await app.resume_conversation(chat)
                self.assertEqual(app.entries_of("claude"), ["claude", "claude~2"])
                self.assertEqual(choices(app), ("sonnet", "medium"))
                pending = app.panes["claude~2"].ws
                self.assertIsNone(pending.session)
                self.assertEqual((pending.entry_model, pending.entry_effort), ("opus", "low"))
                self.assertEqual(app.agent_of(app.current), "codex")    # the entry he left selected, not the last speaker
                await send(pilot, app, "/claude")
                await send(pilot, app, "/model opus")
                await say(pilot, app, "second Claude entry")
                self.assertTrue(pending.session)
                await app.resume_conversation(chat)
                self.assertEqual(app.entries_of("claude"), ["claude", "claude~2"])
                self.assertTrue(app.panes["claude~2"].ws.session)

            run(box, reopen)

    def test_choice_before_either_agent_speaks_survives_the_first_save(self):
        with Sandbox() as box:
            async def scenario(pilot, app):
                await choose(pilot, app, "opus", "low")
                await send(pilot, app, "/codex")
                await say(pilot, app, "the first message in the chat")
                chat = app.thread.id
                await send(pilot, app, "/new")
                await app.resume_conversation(chat)
                self.assertEqual(choices(app), ("opus", "low"))

            run(box, scenario)


if __name__ == "__main__":
    unittest.main()
