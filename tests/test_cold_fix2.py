import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
sys.path.insert(0, str(Path(__file__).resolve().parent))

import os
import unittest

import redact
from helpers import Sandbox
from test_send_now import running_gate
from test_step16 import run, send, settle


class EscInTerminalMode(unittest.TestCase):
    def test_a_waiting_message_never_lands_at_the_shell_prompt(self):
        with Sandbox() as box:
            gate = box.dir / "gate"
            os.environ["FAKE_GATE"] = str(gate)

            async def scenario(pilot, app):
                await running_gate(pilot, app, box, "codex")
                await send(pilot, app, "printf RAN-AS-SHELL")          # waits for Codex
                self.assertEqual(app.queue, [("codex", "printf RAN-AS-SHELL")])
                app.set_terminal_mode(True)
                await pilot.pause()
                hints = " ".join(app.hints())
                self.assertIn("esc stop a running command", hints)
                self.assertNotIn("take back", hints)
                await pilot.press("escape")
                await pilot.pause(0.5)
                self.assertEqual(app.composer.text, "")                 # nothing at the $ prompt
                self.assertEqual(app.queue, [("codex", "printf RAN-AS-SHELL")])
                self.assertTrue(app.running)
                self.assertFalse(app.panes["codex"].stopping)           # and nothing was stopped
                app.set_terminal_mode(False)
                await pilot.pause()
                await pilot.press("escape")                             # back in messages: taken back
                self.assertEqual((app.current, app.composer.text), ("codex", "printf RAN-AS-SHELL"))
                self.assertEqual(app.queue, [])
                app.composer.set_value("")
                gate.touch()
                await settle(pilot, app, 1)

            run(box, scenario)

    def test_the_esc_hint_is_silent_while_a_stop_is_under_way(self):
        with Sandbox(ESC_FAKE_DELAY="1") as box:
            os.environ["FAKE_GATE"] = str(box.dir / "gate")

            async def scenario(pilot, app):
                await running_gate(pilot, app, box, "codex")
                await send(pilot, app, "waits for the stop")
                app.composer.set_value("")
                app.stop_reply(app.panes["codex"])
                await pilot.pause()
                if app.panes["codex"].stopping:                          # the stop has not ended yet
                    self.assertNotIn("esc ", " ".join(app.hints()))
                (box.dir / "gate").touch()

            run(box, scenario)


class CodeIsNotASecret(unittest.TestCase):
    def test_code_after_a_key_like_name_is_left_as_written(self):
        for code in ("password = input()", 'password=os.getenv("PW")', "password: Optional[str] = None",
                     "token = self.token", "connect(user=user, password=password)",
                     "api_key = settings.API_KEY", 'secret = request.form["secret"]',
                     "token = base64.b64decode(raw)", "token=None"):
            with self.subTest(code=code):
                self.assertEqual(redact.text(code), code)
                self.assertEqual(redact.terminal(code), code)

    def test_a_literal_after_a_key_like_name_is_still_masked(self):
        for secret in ("password = hunter2hunter2", "password=Sup3rS3cret!", "api_key: abcdef123456",
                       "token=abc123.def456", "PASSWORD=swordfish", 'password = "hunter2hunter2"'):
            with self.subTest(secret=secret):
                masked = redact.text(secret)
                self.assertIn("[redacted: secret]", masked)
                self.assertNotIn(secret.split("=")[-1].split(":")[-1].strip(' "'), masked)

    def test_command_lines_stay_strict(self):
        self.assertEqual(redact.command("cli --password self.token DB_PASSWORD=os.environ"),
                         "cli --password [redacted: secret] DB_PASSWORD=[redacted: secret]")


class SavedTerminalCommand(unittest.TestCase):
    def test_a_terminal_command_is_saved_with_the_command_line_masking(self):
        import sessions
        with Sandbox() as box:
            sessions.initialize(box.db)
            error = sessions.store_terminal_run(box.db, "chat-1", 1.0, 2.0, box.workspace,
                                                "deploy --password hunter2 TOKEN=abc123", "done", "ended", 0)
            self.assertIsNone(error)
            saved = sessions.terminal_runs(box.db, "chat-1")[0]["command"]
        self.assertNotIn("hunter2", saved)
        self.assertNotIn("abc123", saved)
        self.assertIn("deploy --password", saved)


if __name__ == "__main__":
    unittest.main()
