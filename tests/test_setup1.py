"""First start with private homes, executable paths, account records and a real terminal."""

import asyncio
import json
import io
from contextlib import chdir, redirect_stdout
import os
import re
from pathlib import Path
import subprocess
import sys
import unittest
from unittest.mock import patch

from helpers import FAKES, ROOT, Sandbox
import test_tmux
from test_app import plain_screen, until
import agents
from textual import events
from ui.app import XframeApp


def install(home, directory, name):
    binary = home / directory / name
    binary.parent.mkdir(parents=True, exist_ok=True)
    binary.symlink_to(FAKES / name)
    return binary


def capture(label, screen):
    if folder := os.getenv("XFRAME_CAPTURE_DIR"):
        (Path(folder) / (label + ".txt")).write_text(screen)


class FirstStart(unittest.TestCase):
    def test_install_order_and_independent_path(self):
        with Sandbox(agents=("claude",)) as box:
            home = Path(os.environ["HOME"])
            (home / ".npmrc").write_text('prefix = "${HOME}/npm prefix"\n')
            folders = [".local/bin", ".claude/local", "bin", "npm prefix/bin", ".npm-global/bin",
                       ".nvm/versions/node/v22.10.0/bin", ".volta/bin", ".bun/bin"]
            older = install(home, ".nvm/versions/node/v22.9.0/bin", "codex")
            paths = [install(home, folder, "codex") for folder in folders]
            alternate = install(home, ".local/bin", "claude")
            self.assertEqual(agents.get("claude").detect(), str(box.bin / "claude"))
            alternate.unlink()
            for binary in paths:
                self.assertEqual(agents.get("codex").detect(), str(binary))
                binary.unlink()
            self.assertIsNone(agents.get("codex").detect())
            self.assertTrue(older.exists())
            system = [install(home, place, "codex") for place in ("usr/local/bin", "opt/homebrew/bin")]
            with patch("agents.discovery.SYSTEM_BINS", [binary.parent for binary in system]):
                for binary in system:
                    self.assertEqual(agents.get("codex").detect(), str(binary))
                    binary.unlink()
            invalid = home / ".local/bin/claude"
            invalid.mkdir()
            (box.bin / "claude").unlink()
            self.assertIsNone(agents.get("claude").detect())
            invalid.rmdir()
            invalid.touch(mode=0o644)
            self.assertIsNone(agents.get("claude").detect())
            invalid.unlink()
            invalid.symlink_to(home / "absent")
            self.assertIsNone(agents.get("claude").detect())

    def test_plain_and_shell(self):
        with Sandbox(agents=()) as box:
            cmd = [str(ROOT / "xframe"), "--db", str(box.db_path)]
            def launch(*args, user_input=None):
                return subprocess.run([*cmd, *args], cwd=box.workspace, input=user_input,
                                      env={**os.environ, "XFRAME_PLAIN": "1"}, text=True,
                                      capture_output=True, timeout=20)
            for state in ("missing", "ready"):
                expected = int(state == "missing")
                checked = launch("setup")
                self.assertEqual(checked.returncode, expected, checked.stderr)
                capture("shell-" + state, checked.stdout + f"\nexit {checked.returncode}\n")
                self.assertIn("Agent setup", checked.stdout)
                data = launch("setup", "--json")
                capture("json-" + state, data.stdout + f"\nexit {data.returncode}\n")
                self.assertEqual(data.returncode, expected)
                self.assertNotIn("\x1b", data.stdout + checked.stdout)
                rows = {row["id"]: row for row in json.loads(data.stdout)}
                self.assertEqual(rows["codex"]["state"], "not found")
                if expected:
                    self.assertIsNone(rows["claude"]["path"])
                    readme = (ROOT / "README.md").read_text()
                    for row in rows.values():
                        self.assertIn(row["next_step"], readme)
                        self.assertIn(row["docs"], readme)
                    plain = launch(user_input="/setup\n/exit\n")
                    self.assertEqual(plain.returncode, 0, plain.stderr)
                    self.assertEqual(plain.stdout.count("Agent setup"), 2)
                    capture("plain-start-and-setup", plain.stdout)
                    binary = install(Path(os.environ["HOME"]), ".local/bin", "claude")
                else:
                    self.assertEqual(rows["claude"]["state"], "ready")
                    self.assertEqual(rows["claude"]["path"], str(binary))

    def test_plain_setup_finds_the_first_agent_for_the_next_message(self):
        import linemode
        with Sandbox(agents=()) as box:
            def entries():
                install(Path(os.environ["HOME"]), ".local/bin", "codex")
                yield "/setup"
                yield "First line [fake:bookquiet]"
                yield "/exit"
            with chdir(box.workspace), patch("builtins.input", side_effect=entries()), redirect_stdout(io.StringIO()) as screen:
                linemode.run(box.db)
            self.assertIn("Codex · ready", screen.getvalue())
            self.assertIn("Finished the generated reply.", screen.getvalue())

    def test_broken_and_signed_out(self):
        with Sandbox(FAKE_CLAUDE_START_ERROR="missing library", FAKE_CODEX_LOGIN="out") as box:
            run = subprocess.run([sys.executable, str(ROOT / "cli.py"), "setup"], cwd=box.workspace,
                                 text=True, capture_output=True, timeout=20)
            self.assertIn("found but cannot start", run.stdout)
            self.assertIn("missing library", run.stdout)
            self.assertIn("found, not signed in", run.stdout)
            self.assertIn("codex login", run.stdout)
            self.assertEqual(run.returncode, 1)
            capture("broken-and-signed-out", run.stdout)

    def test_sign_in_and_second_install_without_reprobing(self):
        with Sandbox(agents=("claude",)) as box:
            login = box.dir / "login"
            login.write_text("out")
            os.environ["FAKE_LOGIN_FILE"] = str(login)

            async def scenario():
                app = XframeApp(box.db, box.workspace)
                async with app.run_test(size=(100, 32)) as pilot:
                    await until(pilot, lambda: app.ws.status("claude").state == "not logged in")
                    await until(pilot, lambda: "claude auth login" in plain_screen(app))
                    login.write_text("in")
                    app.FOCUS_ACCOUNT_WAIT = 0
                    app.on_app_focus()                # the user comes back from the other terminal
                    await until(pilot, lambda: app.ws.status("claude").usable, timeout=8)
                    await app.drop_welcome()  # opening a saved chat removes the startup widget
                    install(Path(os.environ["HOME"]), ".bun/bin", "codex")
                    await until(pilot, lambda: app.ws.status("codex").usable, timeout=8)
                    self.assertEqual(app.current, "claude")
                    self.assertEqual(sum(c["argv"] == ["--version"] for c in box.calls()), 2)
            asyncio.run(scenario())

    def test_a_signed_out_agent_is_not_started_again_and_again(self):
        def auth_calls(box):
            return sum(c["argv"][:2] == ["auth", "status"] for c in box.calls())

        with Sandbox(agents=("claude",)) as box:
            login = box.dir / "login"
            login.write_text("out")
            os.environ["FAKE_LOGIN_FILE"] = str(login)

            async def scenario():
                app = XframeApp(box.db, box.workspace)
                async with app.run_test(size=(100, 32)) as pilot:
                    await until(pilot, lambda: app.ws.status("claude").state == "not logged in")
                    await until(pilot, lambda: "claude auth login" in plain_screen(app))
                    before = auth_calls(box)
                    for _ in range(4):                # four timer checks, nothing changed
                        app.poll_setup()
                        await until(pilot, lambda: not app.setup_polling)
                    self.assertEqual(auth_calls(box), before, "the timer started the sign-in check again")
                    install(Path(os.environ["HOME"]), ".bun/bin", "codex")
                    await until(pilot, lambda: app.ws.status("codex").usable, timeout=8)
                    after = auth_calls(box)
                    app.FOCUS_ACCOUNT_WAIT = 0
                    for _ in range(3):                # another agent is usable: no automatic sign-in check
                        app.on_app_focus()
                        await until(pilot, lambda: not app.setup_polling)
                    self.assertEqual(auth_calls(box), after)
            asyncio.run(scenario())

    def test_focus_adds_second_agent_without_a_card_or_a_switch(self):
        with Sandbox(agents=("claude",)) as box:
            async def scenario():
                app = XframeApp(box.db, box.workspace)
                async with app.run_test(size=(110, 32)) as pilot:
                    await until(pilot, lambda: app.ws.status("claude").usable)
                    binary = install(Path(os.environ["HOME"]), ".volta/bin", "codex")
                    app.post_message(events.AppFocus())
                    await until(pilot, lambda: app.ws.status("codex").usable, timeout=3)
                    self.assertNotIn("Agent setup", plain_screen(app))
                    self.assertEqual(app.current, "claude")
                    self.assertIn("/setup", app.help_text()[0].plain)
                    app.composer.set_value("/setup")
                    await pilot.press("enter")
                    await until(pilot, lambda: "Codex · ready" in plain_screen(app))
                    self.assertIn("Claude Code · ready", plain_screen(app))
                    self.assertEqual(app.current, "claude")
                    ws = app.panes["codex"].ws
                    argv, _, lock = await ws.prepare_native()
                    ws.finish_native(lock, 0, 0)
                    self.assertEqual(argv[0], str(binary))
                    self.assertFalse(box.turn_calls())
                    self.assertFalse(any("Agent setup" in row[0] for row in
                                         box.db.execute("SELECT payload FROM turn_events")))
            asyncio.run(scenario())

    def test_removal_during_reply_preserves_the_reply_and_input_history(self):
        with Sandbox(agents=("claude",)) as box:
            gate = box.dir / "release"
            os.environ["FAKE_GATE"] = str(gate)

            async def scenario():
                app = XframeApp(box.db, box.workspace)
                async with app.run_test(size=(110, 32)) as pilot:
                    await until(pilot, lambda: app.ws.status("claude").usable)
                    app.composer.set_value("First message [fake:gate]")
                    await pilot.press("enter")
                    await until(pilot, lambda: bool(box.turn_calls()))
                    (box.bin / "claude").unlink()
                    app.composer.set_value("Second message")
                    await pilot.press("enter")
                    await until(pilot, lambda: "Claude Code is not installed" in plain_screen(app))
                    self.assertTrue(app.running)
                    self.assertIn("Second message", app.ws.history())
                    self.assertFalse(app.queue)
                    gate.touch()
                    await until(pilot, lambda: not app.running)
                    self.assertEqual(len(box.turn_calls()), 1)
            asyncio.run(scenario())


@unittest.skipUnless(test_tmux.TMUX, "requires tmux")
class TerminalSetup(unittest.TestCase):
    terminal = test_tmux.RealTerminalTest
    tmux, screen, keys, wait_for = terminal.tmux, terminal.screen, terminal.keys, terminal.wait_for

    def enter(self, words):
        self.keys("-l", words)
        self.keys("Enter")

    def open_setup(self):
        self.keys("-l", "/setup")
        self.wait_for("Check agent installation and sign-in")
        self.keys("Enter")

    def test_appear_reply_and_disappear(self):
        for width, height in ((146, 32), (80, 24)):
            label = f"{width}x{height}-"
            with self.subTest(size=label), Sandbox(agents=()) as box, patch.dict(os.environ, TMUX_TMPDIR=str(box.dir)):
                with self.terminal.started(self, box, "TERM=xterm-256color", size=(width, height)):
                    missing = self.wait_for("programs installed).", timeout=8)
                    self.assertIn("npm install -g @openai/codex", missing)
                    self.assertIn("npm install -g @anthropic-ai/claude-code", missing)
                    self.assertIn("no agent installed", missing)
                    capture(label + "start", missing)
                    self.open_setup()
                    capture(label + "setup-missing", self.wait_for("❯ no agent installed"))
                    self.assertFalse(box.calls())
                    home = box.dir / "home"
                    binary = install(home, ".nvm/versions/node/v22.10.0/bin", "codex")
                    ready = self.wait_for("Codex is ready.", timeout=8)
                    self.assertIn("Message Codex", ready)
                    self.assertIn("found in ~/.nvm", ready)
                    capture(label + "appeared", ready)
                    self.open_setup()
                    capture(label + "setup-ready", self.wait_for("❯ Message Codex"))
                    self.enter("First reply [fake:bookquiet]")
                    capture(label + "reply", self.wait_for("Finished the generated reply."))
                    binary.unlink()
                    self.enter("Are you still there?")
                    capture(label + "removed", self.wait_for("Codex is not installed"))
                    self.keys("C-c")  # the refused draft is back in the input
                    self.open_setup()
                    after = self.wait_for(re.compile(r"(?s)Codex is not installed.*?Agent setup.*?Codex · not found.*?❯ no agent installed"))
                    self.assertNotIn("Codex is ready.", after[after.rfind("Agent setup"):])
                    capture(label + "setup-after-removal", after)
                    self.enter("/exit")
                    self.wait_for("XFRAME-EXITED-0")
