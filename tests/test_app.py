"""The full-screen app, driven headless with the fake agents."""

import asyncio
import io
import os
import subprocess
import time
import unittest

from helpers import ROOT, Sandbox

os.environ.setdefault("XFRAME_BACKGROUND", "dark")

import sessions  # noqa: E402
from ui.app import XframeApp  # noqa: E402
from ui.items import Line, Reply, ToolRow, UserMessage, Welcome  # noqa: E402
from workspace import Workspace  # noqa: E402


def screen_text(app):
    from rich.console import Console
    width, height = app.size
    console = Console(width=width, height=height, file=io.StringIO(), record=True,
                      force_terminal=True, color_system="truecolor")
    console.print(app.screen._compositor.render_update(full=True))
    return console.export_text(styles=True)


def plain_screen(app):
    import re
    # A no-break space looks like a space on screen; compare it as one.
    return re.sub(r"\x1b\[[0-9;]*[A-Za-z]", "", screen_text(app)).replace("\u00a0", " ")


async def until(pilot, check, timeout=10.0):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        await pilot.pause(0.05)
        if check():
            return
    raise AssertionError("state not reached in time")


async def ready(pilot, app):
    await until(pilot, lambda: app.welcome.agents is not None)


async def send(pilot, app, text):
    finished = app.turns_finished
    app.composer.set_value(text)
    await pilot.press("enter")
    await until(pilot, lambda: app.turns_finished > finished, timeout=15)
    await pilot.pause(0.2)


def items(app, kind):
    return list(app.query(kind))


def agents_row(screen):
    """The agents line above the input (the rule with one chip per agent)."""
    return next((line for line in reversed(screen.splitlines()) if line.startswith(("── ", "-- "))), "")


def agents_and_footer(screen):
    """The agents line (each agent and its model) and the footer's first line (effort, chat, state)."""
    return agents_row(screen) + "  |" + screen.splitlines()[-2]


def shown_tab(screen):
    """The agents line (the selected agent's name is bold there)."""
    return agents_row(screen)


class WelcomeTest(unittest.TestCase):
    def test_real_facts_and_compact_mark(self):
        async def scenario(box, size):
            app = XframeApp(box.db, box.workspace)
            async with app.run_test(size=size) as pilot:
                await ready(pilot, app)
                # The version shows once this run's check has answered (slow on a busy machine).
                await until(pilot, lambda: all(s.state != "checking" for s in app.welcome.facts["agents"]),
                            timeout=30)
                await pilot.pause(0.1)
                return plain_screen(app)

        with Sandbox(agents=("claude",)) as box:
            text = asyncio.run(scenario(box, (100, 30)))
            self.assertIn("2.1.331", text)            # probed from the (fake) installed CLI
            self.assertIn("not installed", text)      # codex is not on PATH here
            self.assertNotIn("██╗", text)                 # the old block banner is gone (step 13)
            self.assertIn("Claude Code and Codex. One window. One chat.", text)
            small = asyncio.run(scenario(box, (50, 14)))
            self.assertNotIn("██╗", small)
            self.assertIn("[X] FRAME", small)

    def test_ascii_fallback(self):
        with Sandbox(XFRAME_ASCII="1") as box:
            async def scenario():
                app = XframeApp(box.db, box.workspace)
                async with app.run_test(size=(100, 30)) as pilot:
                    await ready(pilot, app)
                    return plain_screen(app)
            text = asyncio.run(scenario())
            self.assertNotIn("██", text)
            self.assertNotIn("❯", text)
            self.assertIn("> ", text)


class ChatTest(unittest.TestCase):
    def test_streamed_reply_tools_footer_and_no_reprinted_banner(self):
        with Sandbox() as box:
            async def scenario():
                app = XframeApp(box.db, box.workspace)
                async with app.run_test(size=(120, 40)) as pilot:
                    await ready(pilot, app)
                    await send(pilot, app, "explain [fake:showcase]")
                    await send(pilot, app, "and again [fake:normal]")
                    # The welcome stays at the top of the chat (it scrolls up) and is never reprinted.
                    self.assertEqual(len(items(app, Welcome)), 1)
                    self.assertIsInstance(app.transcript.children[0], Welcome)
                    self.assertEqual(len(items(app, UserMessage)), 2)
                    rows = items(app, ToolRow)
                    self.assertEqual([r.state for r in rows], ["ok", "error", "ok", "error"])
                    replies = items(app, Reply)
                    first = replies[0].markdown.source
                    self.assertTrue(first.rstrip().endswith("The final line of this reply must stay visible."))
                    self.assertFalse(any(r.streaming for r in replies))
                    text = plain_screen(app)
                    # A subscription account (the fake's default): tokens, never dollars.
                    self.assertNotIn("$0.0053", text)
                    self.assertIn("context 35k / 1M", text)          # that reply's own context reading
                    self.assertIn("2 tools", text)
                    self.assertIn("File does not exist", text)   # failed tool shows its output
                    self.assertNotIn("new chat", text.splitlines()[-2])   # the status line names this chat
            asyncio.run(scenario())

    def test_markup_and_escapes_in_agent_and_user_text_are_literal(self):
        with Sandbox() as box:
            async def scenario():
                app = XframeApp(box.db, box.workspace)
                async with app.run_test(size=(140, 40)) as pilot:
                    await ready(pilot, app)
                    await send(pilot, app, "show [bold]me[/] \x1b[2J [/] [fake:inject]")
                    raw = screen_text(app)
                    text = plain_screen(app)
                    self.assertIn("[red]not red[/]", text)
                    self.assertIn("[bold]me[/]", text)
                    self.assertNotIn("\x1b[2J", raw)
                    self.assertNotIn("\x1b]0;", raw)
                    self.assertNotIn("\x07", raw)
                    self.assertNotIn("pwned-title", text)     # the OSC payload is dropped too
            asyncio.run(scenario())

    def test_errors_are_shown_and_the_next_message_works(self):
        with Sandbox() as box:
            async def scenario():
                app = XframeApp(box.db, box.workspace)
                async with app.run_test(size=(120, 40)) as pilot:
                    await ready(pilot, app)
                    await send(pilot, app, "go [fake:exit]")
                    self.assertIn("Claude Code exited with status 2", plain_screen(app))
                    self.assertIn("fake fatal failure", plain_screen(app))
                    await send(pilot, app, "go [fake:crash]")
                    self.assertIn("was stopped by SIGKILL", plain_screen(app))
                    rows = items(app, ToolRow)
                    self.assertTrue(rows)
                    self.assertEqual(rows[-1].state, "stopped")   # no spinner left running
                    await send(pilot, app, "fine now")
                    self.assertTrue(items(app, Reply))
            asyncio.run(scenario())

    def test_escape_interrupts_and_releases_the_session(self):
        with Sandbox() as box:
            async def scenario():
                app = XframeApp(box.db, box.workspace)
                async with app.run_test(size=(120, 40)) as pilot:
                    await ready(pilot, app)
                    app.composer.set_value("long one [fake:working]")
                    await pilot.press("enter")
                    await until(pilot, lambda: any(r.state == "running" for r in items(app, ToolRow)))
                    self.assertIn("esc interrupt", plain_screen(app))
                    await pilot.press("escape")
                    await until(pilot, lambda: app.busy_since is None, timeout=8)
                    text = plain_screen(app)
                    self.assertIn("interrupted", text)
                    self.assertIn("stopped", text)
                    await send(pilot, app, "next")
                    self.assertGreaterEqual(len(items(app, Reply)), 2)
            asyncio.run(scenario())


    def test_repeated_config_warnings_show_once_per_run(self):
        with Sandbox() as box:
            async def scenario():
                app = XframeApp(box.db, box.workspace)
                async with app.run_test(size=(120, 60)) as pilot:
                    await ready(pilot, app)
                    app.ws.set_agent("codex")
                    await send(pilot, app, "one")
                    await send(pilot, app, "two")
                    warnings = [line for line in items(app, Line) if "loading hooks from both" in str(line.text)]
                    self.assertEqual(len(warnings), 1)
                    self.assertEqual(len(items(app, Reply)), 4)
            asyncio.run(scenario())


class InputTest(unittest.TestCase):
    def test_newline_key_history_and_persistence(self):
        with Sandbox() as box:
            async def scenario(first):
                app = XframeApp(box.db, box.workspace)
                async with app.run_test(size=(100, 30)) as pilot:
                    await ready(pilot, app)
                    if first:
                        await pilot.press(*"line one")
                        await pilot.press("ctrl+j")
                        await pilot.press(*"two")
                        self.assertEqual(app.composer.text, "line one\ntwo")
                        await pilot.press("enter")
                        await until(pilot, lambda: not app.ws.busy and app.busy_since is None)
                        self.assertEqual(items(app, UserMessage)[0].text, "line one\ntwo")
                        await pilot.press(*"draft")
                    await pilot.press("up")
                    await pilot.pause(0.1)
                    recalled = app.composer.text
                    await pilot.press("down")
                    await pilot.pause(0.1)
                    return recalled, app.composer.text
            recalled, restored = asyncio.run(scenario(True))
            self.assertEqual((recalled, restored), ("line one\ntwo", "draft"))
            recalled, _ = asyncio.run(scenario(False))     # a new app: history came from SQLite
            self.assertEqual(recalled, "line one\ntwo")


class PaletteTest(unittest.TestCase):
    def test_palette_filters_and_runs_sessions_picker(self):
        with Sandbox() as box:
            sessions.initialize(box.db)
            for number, title in enumerate(["Fix the parser", "Write the docs", "Port the welcome"]):
                sessions.create_session(box.db, "codex" if number else "claude", str(box.workspace), title)

            async def scenario():
                app = XframeApp(box.db, box.workspace)
                async with app.run_test(size=(120, 34)) as pilot:
                    await ready(pilot, app)
                    await pilot.press("/")
                    self.assertTrue(app.chooser.is_open)
                    await pilot.press("s", "e")
                    self.assertEqual(app.chooser.matches[0].value, "/sessions")
                    await pilot.press("enter")
                    await pilot.pause(0.1)
                    self.assertEqual(app.chooser.picker.kind, "sessions")
                    await pilot.press(*"docs")
                    self.assertEqual(len(app.chooser.matches), 1)
                    await pilot.press("enter")
                    await pilot.pause(0.2)
                    self.assertFalse(app.chooser.is_open)
                    row = sessions.get_session(box.db, app.ws.session)
                    self.assertEqual(row["title"], "Write the docs")
                    self.assertEqual(app.ws.agent, "codex")
                    text = plain_screen(app)
                    self.assertNotIn("Chat: ", text)                  # the top of an opened chat is the chat
                    said = " ".join(w.text.plain for w in app.query(Line))      # (the box may cover the top line)
                    self.assertIn("kept no history, so there is nothing to show here", said)   # made before history
                    self.assertEqual(app.current, "codex")             # the agent that spoke last
                    self.assertIn("Codex", shown_tab(text))
                    # Esc closes a list without running anything.
                    await pilot.press("/")
                    await pilot.press("escape")
                    self.assertFalse(app.chooser.is_open)
                    self.assertEqual(app.composer.text, "")
                    # Tab completes a command name.
                    await pilot.press("/", "c", "o", "d", "tab")
                    self.assertEqual(app.composer.text, "/codex")
            asyncio.run(scenario())

    def test_agent_picker_switches_and_is_remembered(self):
        with Sandbox() as box:
            async def scenario():
                app = XframeApp(box.db, box.workspace)
                async with app.run_test(size=(120, 34)) as pilot:
                    await ready(pilot, app)
                    self.assertEqual(app.ws.agent, "claude")
                    app.composer.set_value("/codex")
                    await pilot.press("enter")
                    await pilot.pause(0.2)
                    self.assertEqual(app.ws.agent, "codex")
                    self.assertIn("Message Codex", plain_screen(app))
            asyncio.run(scenario())
            self.assertEqual(Workspace(box.db, box.workspace).agent, "codex")

    def test_unknown_command_says_so(self):
        with Sandbox() as box:
            async def scenario():
                app = XframeApp(box.db, box.workspace)
                async with app.run_test(size=(120, 34)) as pilot:
                    await ready(pilot, app)
                    await pilot.press(*"/zzz", "enter")
                    await pilot.pause(0.2)
                    return plain_screen(app), app.composer.text
            screen, kept = asyncio.run(scenario())
            self.assertIn("/zzz is not a command", screen)
            self.assertEqual(kept, "/zzz")                       # typed text is never thrown away


class NativeHeadlessTest(unittest.TestCase):
    def test_handoff_without_a_terminal_fails_gracefully(self):
        with Sandbox() as box:
            async def scenario():
                app = XframeApp(box.db, box.workspace)
                async with app.run_test(size=(120, 34)) as pilot:
                    await ready(pilot, app)
                    await pilot.press("ctrl+t")                 # its own window: none can open here
                    await until(pilot, lambda: "No terminal window could be opened" in plain_screen(app),
                                timeout=30)
                    text = plain_screen(app)
                    # the lock was released: a turn on the same session works
                    await send(pilot, app, "still fine")
                    return text, items(app, Reply)
            text, replies = asyncio.run(scenario())
            self.assertIn("No terminal window could be opened", text)
            self.assertTrue(replies)


class CommandLineTest(unittest.TestCase):
    def test_no_tty_prints_help_and_dumb_terminal_uses_line_mode(self):
        with Sandbox() as box:
            command = [str(ROOT / "xframe"), "--db", str(box.db_path)]
            out = subprocess.run(command, stdin=subprocess.DEVNULL, capture_output=True, text=True,
                                 timeout=20)
            self.assertIn("usage: xframe", out.stdout)
            self.assertEqual(subprocess.run([*command, "--version"], capture_output=True, text=True,
                                            timeout=20).stdout.strip(), "xframe 0.3.0")
            # A real pty with TERM=dumb gets the plain line mode, and a turn works there.
            import pty
            import select
            master, slave = pty.openpty()
            env = {**os.environ, "TERM": "dumb"}
            process = subprocess.Popen(command, stdin=slave, stdout=slave, stderr=slave, env=env,
                                       cwd=box.workspace, close_fds=True)
            os.close(slave)
            os.write(master, b"hello [fake:toolfail]\n")
            output = b""
            deadline = time.monotonic() + 20
            while time.monotonic() < deadline and b"last line is lost" not in output:
                if select.select([master], [], [], 0.2)[0]:
                    output += os.read(master, 65536)
            os.write(master, b"/exit\n")
            process.wait(timeout=10)
            os.close(master)
            text = output.decode(errors="replace")
            self.assertIn("XFRAME 0.3.0", text)
            self.assertIn("[error] Bash", text)
            self.assertIn("last line is lost", text)


if __name__ == "__main__":
    unittest.main()
