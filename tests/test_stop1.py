"""Stopping, switching and native windows with stand-in agents."""

import os
from tempfile import TemporaryDirectory
from threading import Event
import unittest
from unittest.mock import patch

from helpers import Sandbox
from test_app import plain_screen, until
from test_step16 import run, send, settle, to
from test_step17 import Window


async def start_writing(pilot, app):
    await to(pilot, app, "codex")
    await send(pilot, app, "Codex reply [fake:writing]")
    await until(pilot, lambda: "word1" in plain_screen(app))


class StopAndSwitch(unittest.TestCase):
    def test_alt_x_on_idle_entry_leaves_other_reply_and_queue_in_place(self):
        with Sandbox() as box:
            async def scenario(pilot, app):
                await to(pilot, app, "codex")
                await send(pilot, app, "Keep running [fake:stubborn]")
                await until(pilot, lambda: app.ws.turn is not None)
                await send(pilot, app, "Keep waiting [fake:lines]")
                await to(pilot, app, "claude")
                await pilot.press("alt+x")
                await pilot.pause(.3)
                self.assertFalse(app.panes["codex"].stopping)
                self.assertTrue(app.panes["codex"].replying)
                self.assertEqual(app.queue, [("codex", "Keep waiting [fake:lines]")])
                self.assertIn("Claude Code has no running reply.", plain_screen(app))

            run(box, scenario)

    def test_large_startup_send_honors_stop_during_record_check(self):
        for key, lines in (("escape", 5000), ("alt+x", 25000)):
            with self.subTest(key=key), Sandbox() as box:
                async def scenario(pilot, app):
                    await to(pilot, app, "claude")
                    checking, release = Event(), Event()
                    record_size = app.ws.adapter.record_size

                    def delayed_record_size(native_id):
                        checking.set()
                        release.wait(15)
                        return record_size(native_id)

                    prompt = "Large prompt [fake:lines]\n" + ("a generated line " * 4 + "\n") * lines
                    with patch.object(app.ws.adapter, "record_size", delayed_record_size):
                        try:
                            await send(pilot, app, prompt)
                            await until(pilot, checking.is_set, timeout=15)
                            self.assertIn("esc interrupt", plain_screen(app))
                            await pilot.press(key)
                        finally:
                            release.set()
                        await settle(pilot, app, 1)
                    self.assertEqual(app.composer.text, prompt)
                    self.assertFalse(box.turn_calls())

                run(box, scenario)

    def test_switching_back_puts_the_running_reply_at_the_bottom(self):
        with Sandbox(FAKE_WRITING_WORDS="600") as box:
            async def scenario(pilot, app):
                await start_writing(pilot, app)
                await to(pilot, app, "claude")
                for number in range(1, 6):
                    await send(pilot, app, f"Claude turn {number} [fake:lines]")
                    await until(pilot, lambda: app.turns_finished >= number)
                await to(pilot, app, "codex")
                await pilot.press("ctrl+end")
                await pilot.pause(.3)
                screen = plain_screen(app)
                self.assertTrue(app.pane.replying)
                self.assertRegex(screen, r"▎ +word\d+")
                self.assertRegex(screen, r"▎ ● +Codex .*working")

            run(box, scenario)

    def test_picker_confirmations_are_above_the_live_exchange(self):
        with Sandbox(FAKE_WRITING_WORDS="600") as box:
            async def scenario(pilot, app):
                await start_writing(pilot, app)
                for command, note in (("model", "Model for this chat with Codex"),
                                      ("effort", "Effort for Codex")):
                    with self.subTest(picker=command):
                        await send(pilot, app, "/" + command)
                        await until(pilot, lambda: app.chooser.is_open)
                        await pilot.press("down", "enter")
                        await until(pilot, lambda: note in plain_screen(app))
                        screen = plain_screen(app)
                        self.assertLess(screen.index(note), screen.index("❯ Codex reply"), screen)

            run(box, scenario)

    def test_native_command_and_chord_allow_idle_entry_beside_running_reply(self):
        with Sandbox(FAKE_WRITING_WORDS="600") as box:
            window = Window(box.dir)
            with patch.dict(os.environ, window.env()):
                async def scenario(pilot, app):
                    await start_writing(pilot, app)
                    await to(pilot, app, "claude")
                    await send(pilot, app, "/native")
                    await pilot.pause(.8)
                    self.assertIn("claude", app.windows, plain_screen(app))
                    await until(pilot, lambda: "FAKE CLAUDE INTERACTIVE" in window.screen())
                    window.close()
                    await until(pilot, lambda: "claude" not in app.windows)
                    await pilot.press("tab", "right")
                    await until(pilot, lambda: "claude" in app.windows)
                    self.assertTrue(app.panes["codex"].replying)
                    await to(pilot, app, "codex")
                    await send(pilot, app, "/native")
                    await until(pilot, lambda: "A reply from Codex is running" in plain_screen(app))
                    self.assertNotIn("codex", app.windows)

                run(box, scenario)

    def test_native_failure_error_is_visible_after_return(self):
        with TemporaryDirectory() as folder:
            window = Window(folder)
            with Sandbox(**window.env(FAKE_NATIVE_FAIL="1")) as box:
                async def scenario(pilot, app):
                    await to(pilot, app, "claude")
                    await pilot.press("tab", "right")
                    await until(pilot, lambda: "Press Enter to close" in window.screen())
                    self.assertIn("Error: No conversation found with session ID", window.screen())
                    window.close()
                    await until(pilot, lambda: "window closed" in plain_screen(app))
                    await pilot.pause(.3)
                    self.assertIn("Error: No conversation found with session ID", plain_screen(app))

                run(box, scenario)

    def test_reopening_keeps_the_partial_reply_warning(self):
        warning = "the partial reply above was not kept by Codex"
        with Sandbox() as box:
            async def scenario(pilot, app):
                await to(pilot, app, "codex")
                await send(pilot, app, "Mid reply [fake:midline]")
                await until(pilot, lambda: "line 1" in plain_screen(app))
                await pilot.press("escape")
                await settle(pilot, app, 1)
                live = next(line.strip() for line in plain_screen(app).splitlines() if warning in line)
                chat = app.thread.id
                await send(pilot, app, "/new")
                await app.resume_conversation(chat)
                await until(pilot, lambda: "interrupted" in plain_screen(app))
                reopened = next(line.strip() for line in plain_screen(app).splitlines() if "interrupted" in line)
                self.assertEqual(reopened, live)

            run(box, scenario)

    def test_early_escape_restores_the_exact_catchup_and_fresh_commands(self):
        for command in ("/catchup  send  WORDS  ", "/fresh  WORDS  "):
            with self.subTest(command=command), Sandbox() as box:
                async def scenario(pilot, app):
                    await to(pilot, app, "claude")
                    await send(pilot, app, "Claude's first reply [fake:lines]")
                    await settle(pilot, app, 1)
                    await to(pilot, app, "codex")
                    await send(pilot, app, "Codex added a reply [fake:lines]")
                    await settle(pilot, app, 2)
                    await to(pilot, app, "claude")
                    with patch.dict(os.environ, FAKE_STDIN_DELAY="4.4"):
                        await send(pilot, app, command)
                        await until(pilot, lambda: app.ws.turn is not None and app.ws.turn.sent)
                        await pilot.press("escape")
                        await settle(pilot, app, 3)
                    self.assertEqual(app.composer.text, command)
                    self.assertIn("back in the input", plain_screen(app))

                run(box, scenario)


if __name__ == "__main__":
    unittest.main()
