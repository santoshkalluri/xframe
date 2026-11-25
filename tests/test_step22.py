"""Step 22: terminal mode. Shell commands run in a temp folder; no agent sees them. Fakes only
for the agents."""
import os
import sys
import tempfile
import time
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
sys.path.insert(0, str(Path(__file__).resolve().parent))

from helpers import Sandbox  # noqa: E402
from test_app import agents_row, plain_screen, until  # noqa: E402
from test_step16 import run, send, settle, to, turns  # noqa: E402


async def command(pilot, app, line, timeout=15):
    await send(pilot, app, line)
    await pilot.pause(0.1)
    await until(pilot, lambda: app.terminal_run is None, timeout=timeout)
    await pilot.pause(0.2)


def ends(app):
    from ui.terminal import CommandOutput
    return [w.end_text.plain for w in app.query(CommandOutput)]


class TerminalMode(unittest.TestCase):
    def test_output_status_stderr_and_cd(self):
        with tempfile.TemporaryDirectory() as folder, Sandbox() as box:
            (Path(folder) / "inside").mkdir()

            async def scenario(pilot, app):
                await send(pilot, app, "/terminal")
                look = (plain_screen(app), app.composer.placeholder)
                await command(pilot, app, f"cd {folder}")
                await command(pilot, app, "echo hello; echo oops >&2")
                await command(pilot, app, "exit 3")
                await command(pilot, app, "cd inside")
                await command(pilot, app, "pwd")
                await command(pilot, app, "cd /no/such/place")
                return look, plain_screen(app), ends(app), app.terminal_folder
            (screen_on, placeholder), screen, lines, where = run(box, scenario, size=(146, 50))
            sent = turns(box)
        self.assertEqual(placeholder, "Type a command")
        self.assertIn("terminal mode", agents_row(screen_on))
        self.assertTrue(screen_on.splitlines()[-2].startswith("  terminal · "))
        self.assertRegex(screen, r"\$ echo hello; echo oops >&2 +terminal")
        self.assertIn("▎ hello", screen)
        self.assertIn("▎ oops", screen)                                    # stderr too
        self.assertEqual([l.split("  ")[-1] for l in lines], ["done", "exit 3", "done"])
        self.assertIn(f"▎ {os.path.realpath(folder)}/inside", screen)      # cd, then pwd
        self.assertIn("cd: /no/such/place: no such folder", screen)
        self.assertEqual(where, str(Path(folder, "inside").resolve()))
        self.assertEqual(sent, [])                                         # no agent got anything

    def test_esc_stops_a_running_command_and_leaves_no_process(self):
        with tempfile.TemporaryDirectory() as folder, Sandbox() as box:
            marker = Path(folder) / "pid"

            async def scenario(pilot, app):
                await send(pilot, app, "/terminal")
                await send(pilot, app, f"echo $$ > {marker}; sleep 30")
                await until(pilot, lambda: marker.exists() and marker.read_text().strip(), timeout=10)
                await send(pilot, app, "echo second")                     # one at a time: refused
                refused = app.composer.text
                app.composer.set_value("")
                started = time.monotonic()
                await pilot.press("escape")
                await until(pilot, lambda: app.terminal_run is None, timeout=5)
                return time.monotonic() - started, refused, ends(app)
            took, refused, lines = run(box, scenario)
            pid = int(marker.read_text())
        self.assertLess(took, 3)
        self.assertEqual(refused, "echo second")
        self.assertTrue(lines[-1].endswith("stopped"))
        with self.assertRaises(ProcessLookupError):
            os.kill(pid, 0)

    def test_escape_sequences_in_output_are_neutralised(self):
        with Sandbox() as box:
            async def scenario(pilot, app):
                from ui.terminal import CommandOutput
                await send(pilot, app, "/terminal")
                await command(pilot, app, r"printf 'A\033[31mRED\033[0m\033]0;title\007B\n'")
                return list(app.query(CommandOutput))[-1].output_text()
            text = run(box, scenario)
        self.assertEqual(text, "AREDB")
        self.assertNotIn("\x1b", text)

    def test_an_agent_reply_runs_on_and_messaging_comes_back(self):
        with Sandbox(FAKE_DELAY="0.05") as box:
            async def scenario(pilot, app):
                await to(pilot, app, "claude")
                await send(pilot, app, "explain [fake:slow]")
                await until(pilot, lambda: app.panes["claude"].replying)
                await send(pilot, app, "/terminal")
                await command(pilot, app, "echo while it replies")
                still = app.panes["claude"].replying
                await send(pilot, app, "/terminal off")
                await send(pilot, app, "a message again")
                await settle(pilot, app, 2)
                return still, app.terminal_mode
            still, mode = run(box, scenario)
            sent = [p for _, _, p in turns(box)]
        self.assertTrue(still)
        self.assertFalse(mode)
        self.assertEqual(sent, ["explain [fake:slow]", "a message again"])
        self.assertNotIn("echo while it replies", " ".join(sent))

    def test_a_reopened_chat_shows_the_command(self):
        with Sandbox() as box:
            async def first(pilot, app):
                await send(pilot, app, "hello")
                await settle(pilot, app, 1)
                await send(pilot, app, "/terminal")
                await command(pilot, app, "echo stored output")
                return app.thread.id

            async def again(pilot, app):
                await app.resume_conversation(conversation)
                await pilot.pause(0.6)
                return plain_screen(app), ends(app)
            conversation = run(box, first)
            screen, lines = run(box, again)
        self.assertRegex(screen, r"\$ echo stored output +terminal")
        self.assertIn("▎ stored output", screen)
        self.assertTrue(lines and lines[-1].endswith("done"))

    def test_output_is_kept_to_the_last_400_lines(self):
        with Sandbox() as box:
            async def scenario(pilot, app):
                from ui.terminal import CommandOutput
                await send(pilot, app, "/terminal")
                await command(pilot, app, "seq 1 1000")
                output = list(app.query(CommandOutput))[-1]
                return output.lines, output.render_output().plain.splitlines()[0]
            lines, first = run(box, scenario)
        self.assertEqual(len(lines), 400)
        self.assertEqual(lines[-1], "1000")
        self.assertEqual(first, "… earlier output not shown")


if __name__ == "__main__":
    unittest.main()
