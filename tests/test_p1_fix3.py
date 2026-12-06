import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
sys.path.insert(0, str(Path(__file__).resolve().parent))

import asyncio
import unittest
from unittest.mock import patch

from helpers import Sandbox
from test_app import plain_screen, until
from test_p1_fix2 import deliveries
from test_step16 import run, send, settle, to
from ui.app import Outgoing, relay_prompt
from ui.paste import SafePasteParser


def burst(app, raw):
    # Like the terminal driver, enqueue every key from this read before yielding.
    for event in SafePasteParser().feed(raw):
        app.post_message(event)


class SharedInput(unittest.TestCase):
    def test_tab_keeps_text_for_the_agent_selected_on_enter(self):
        for busy in (False, True):
            with self.subTest(busy=busy), Sandbox() as box:
                async def scenario(pilot, app):
                    await to(pilot, app, "claude")
                    if busy:
                        await send(pilot, app, "working [fake:hang]")
                        await until(pilot, lambda: bool(deliveries(box)))
                        self.assertTrue(app.panes["claude"].replying)
                    burst(app, "choose after typing\t")
                    await until(pilot, lambda: app.current == "codex")
                    self.assertEqual(app.composer.text, "choose after typing")
                    await pilot.press("enter")
                    await until(pilot, lambda: ("codex", "choose after typing") in deliveries(box))
                    if busy:
                        self.assertTrue(app.panes["claude"].replying)
                        app.stop_reply(app.panes["claude"])
                    await settle(pilot, app, 2 if busy else 1)

                run(box, scenario)

    def test_agent_commands_keep_text_typed_after_enter(self):
        for command, start in (("claude", "codex"), ("codex", "claude")):
            for busy in (False, True):
                with self.subTest(command=command, busy=busy), Sandbox() as box:
                    async def scenario(pilot, app):
                        await to(pilot, app, start)
                        if busy:
                            await send(pilot, app, "working [fake:hang]")
                            await until(pilot, lambda: bool(deliveries(box)))
                        # Delay the command until the next draft is actually in the editor.
                        switch_agent = app.switch_agent
                        draft_ready = asyncio.Event()

                        async def switch(key):
                            await draft_ready.wait()
                            await switch_agent(key)

                        app.switch_agent = switch
                        burst(app, f"/{command}\rnext draft")
                        await until(pilot, lambda: app.composer.text == "next draft")
                        draft_ready.set()
                        await until(pilot, lambda: app.current == command)
                        self.assertEqual(app.composer.text, "next draft")
                        if busy:
                            self.assertTrue(app.panes[start].replying)
                        await pilot.press("enter")
                        await until(pilot, lambda: (command, "next draft") in deliveries(box))
                        if busy:
                            app.stop_reply(app.panes[start])
                        await settle(pilot, app, 2 if busy else 1)

                    run(box, scenario)

    def test_return_to_empty_keeps_selection_and_says_whose_text_it_was(self):
        with Sandbox() as box:
            async def scenario(pilot, app):
                await to(pilot, app, "claude")
                app.give_back("  returned to me  ", "codex")
                self.assertEqual(app.current, "claude")
                self.assertEqual(app.composer.text, "  returned to me  ")
                notice = "your message to Codex was not sent; it is back in the input"
                await until(pilot, lambda: notice in plain_screen(app))
                self.assertEqual(plain_screen(app).count(notice), 1)

            run(box, scenario)

    def test_up_recovers_each_parked_message_before_history(self):
        with Sandbox() as box:
            async def scenario(pilot, app):
                await to(pilot, app, "claude")
                app.composer.remember("ordinary history")
                app.composer.set_value("keep this draft")
                app.give_back("  first unsent\nline two  ", "codex")
                notice = "your message to Codex was not sent; press Up on an empty input to get it back"
                await until(pilot, lambda: notice in plain_screen(app))
                self.assertEqual(plain_screen(app).count(notice), 1)
                app.give_back("second unsent", "claude")
                self.assertEqual(app.composer.text, "keep this draft")
                await pilot.press("enter")
                await settle(pilot, app, 1)
                self.assertEqual(deliveries(box), [("claude", "keep this draft")])
                for expected in ("  first unsent\nline two  ", "second unsent", "keep this draft"):
                    await pilot.press("up")
                    self.assertEqual(app.current, "claude")
                    self.assertEqual(app.composer.text, expected)
                    app.composer.set_value("")
                await pilot.pause()

            run(box, scenario)

    def test_ctrl_r_retargets_on_switch_and_a_parked_attachment_comes_back(self):
        with Sandbox() as box:
            async def scenario(pilot, app):
                await to(pilot, app, "claude")
                await send(pilot, app, "source for relay")
                await settle(pilot, app, 1)
                await to(pilot, app, "codex")
                await send(pilot, app, "other source for relay")
                await settle(pilot, app, 2)
                await pilot.press("ctrl+r")
                attached = app.attachment
                self.assertEqual(attached["agent"], "claude")
                app.composer.set_value("typing with a reply attached")
                await to(pilot, app, "claude")
                self.assertEqual(app.attachment["agent"], "codex")
                self.assertEqual(app.composer.text, "typing with a reply attached")

                text = "returned with its own attachment"
                app.give_back(Outgoing(relay_prompt(text, attached), text, "Claude Code", attached), "codex")
                self.assertEqual(app.attachment["agent"], "codex")
                self.assertEqual(app.composer.text, "typing with a reply attached")
                app.set_attachment(None)
                app.composer.set_value("")
                await to(pilot, app, "codex")
                await pilot.press("up")
                self.assertEqual(app.composer.text, text)
                self.assertEqual(app.attachment, attached)
                await pilot.pause()

            run(box, scenario)

    def test_command_bursts_keep_the_keys_after_enter(self):
        with Sandbox() as box:
            async def scenario(pilot, app):
                for command, output in (("/help", "Agents run with your own settings"),
                                        ("/catchup show", "Nothing to catch up")):
                    with self.subTest(command=command):
                        burst(app, f"{command}\rafter entr\x7fer")
                        await until(pilot, lambda: output in plain_screen(app))
                        self.assertEqual(app.composer.text, "after enter")
                    app.composer.set_value("")
                    await pilot.pause()

                burst(app, "/task\ranswer already typed")
                await until(pilot, lambda: app.ask is not None)
                self.assertEqual(app.composer.text, "answer already typed")
                self.assertFalse(deliveries(box))

            run(box, scenario)

    def test_message_bursts_keep_the_keys_after_two_enters(self):
        with Sandbox() as box:
            async def scenario(pilot, app):
                await to(pilot, app, "claude")
                burst(app, "message goes once\r\rafter entr\x7fer")
                await settle(pilot, app, 1)
                self.assertEqual(deliveries(box), [("claude", "message goes once")])
                self.assertEqual(app.composer.text, "after enter")

                app.composer.set_value("")
                with patch.object(app, "provider_blocked", return_value=True):
                    burst(app, "cannot be sent\rfresh draft")
                    await until(pilot, lambda: "press Up on an empty input" in plain_screen(app))
                self.assertEqual(app.composer.text, "fresh draft")
                app.composer.set_value("")
                await pilot.press("up")
                self.assertEqual(app.composer.text, "cannot be sent")
                self.assertEqual(deliveries(box), [("claude", "message goes once")])

            run(box, scenario)


if __name__ == "__main__":
    unittest.main()
