"""Step 17: Tab+Left / Tab+Right open Codex / Claude Code in their OWN terminal window, while the
XFRAME window stays usable. A fake terminal (tests/fakes/fake-terminal) stands in for the real
one: it records its arguments and runs the command in a pseudo-terminal of its own. Fakes only;
no real terminal window is ever opened (tests/helpers.py removes DISPLAY and the terminals' own
variables)."""
import json
import os
import shlex
import sys
import tempfile
import time
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
sys.path.insert(0, str(Path(__file__).resolve().parent))

from helpers import Sandbox  # noqa: E402
from test_app import plain_screen, until  # noqa: E402
from test_step16 import run, send, settle, to, turns  # noqa: E402

FAKES = Path(__file__).resolve().parent / "fakes"
TEMPLATE = f"{shlex.quote(str(FAKES / 'fake-terminal'))} --cwd {{cwd}} -e {{command}}"


class Window:
    """The fake terminal's record: its calls, the window's screen, and closing the window."""

    def __init__(self, folder):
        self.log = Path(folder) / "terminal.log"

    def env(self, **extra):
        return {"XFRAME_TERMINAL": TEMPLATE, "FAKE_TERM_LOG": str(self.log), **extra}

    def calls(self):
        return [json.loads(line) for line in self.log.read_text().splitlines()] if self.log.exists() else []

    def screen(self):
        path = Path(f"{self.log}.screen")
        return path.read_bytes().decode("utf-8", "replace") if path.exists() else ""

    def close(self):
        Path(f"{self.log}.close").write_text("")


def bar(app):
    """The agents line above the input (each agent, ⧉ while its own window is open)."""
    from test_app import agents_row
    return agents_row(plain_screen(app))


def notes(app):
    from ui.items import Line
    return "\n".join(w.text.plain for w in app.query(Line))


class OwnWindow(unittest.TestCase):
    def test_codex_in_its_own_window_while_this_window_stays_usable(self):
        with tempfile.TemporaryDirectory() as folder:
            window = Window(folder)
            with Sandbox(**window.env()) as box:
                async def scenario(pilot, app):
                    await to(pilot, app, "codex")
                    await send(pilot, app, "hi")
                    await settle(pilot, app, 1)
                    codex = app.panes["codex"].ws.session
                    await to(pilot, app, "claude")
                    await pilot.press("tab", "left")
                    await until(pilot, lambda: codex in window.screen(), timeout=20)   # the program runs there
                    opened = (bar(app), app.current, list(window.calls()))
                    await send(pilot, app, "hello")                  # Claude Code answers meanwhile
                    await settle(pilot, app, 2)
                    await to(pilot, app, "codex")
                    await send(pilot, app, "for codex")             # waits: its window is open
                    await pilot.pause(1.0)
                    await send(pilot, app, "again for codex")
                    await pilot.pause(0.3)
                    waiting = (list(app.queue), len([t for t in turns(box) if t[0] == "codex"]), notes(app),
                               plain_screen(app))
                    footer = bar(app) + "  |" + plain_screen(app).splitlines()[-2]
                    for _ in range(2):                               # again, twice: no second window
                        await pilot.press("tab", "left")
                        await pilot.pause(1.0)
                    second = (len(window.calls()), notes(app))
                    window.close()
                    await until(pilot, lambda: "codex" not in app.windows, timeout=20)
                    await settle(pilot, app, 3)
                    after = (bar(app), notes(app))
                    claude = app.panes["claude"].ws.session
                    await pilot.press("tab", "right")               # Claude Code's own window
                    await until(pilot, lambda: claude in window.screen(), timeout=20)
                    right = bar(app)
                    window.close()
                    await until(pilot, lambda: "claude" not in app.windows, timeout=20)
                    return codex, claude, opened, waiting, second, after, right, footer
                codex, claude, opened, waiting, second, after, right, footer = run(box, scenario)
                seen = turns(box)
            entry, current, calls = opened
            self.assertIn("⧉  Codex", entry)                                # its own window is open
            self.assertEqual(current, "claude")                       # the selection did not change
            self.assertEqual(len(calls), 1)
            argv = calls[0]["argv"]
            self.assertEqual(argv[:2], ["--cwd", str(box.workspace.resolve())])
            wrapper = shlex.split(argv[3])                            # {command}: one quoted string
            self.assertEqual(wrapper[1:3], [str(Path(__file__).resolve().parent.parent / "cli.py"), "native-run"])
            self.assertNotIn(codex, argv[3])                          # only a private job file is named
            queue, codex_turns, said, screen = waiting
            self.assertEqual(queue, [("codex", "for codex"), ("codex", "again for codex")])
            self.assertEqual(codex_turns, 1)                          # nothing went to Codex meanwhile
            self.assertNotIn("waits until", said)                     # no note per message in the chat
            self.assertRegex(screen, r"1 waiting  for codex +→ Codex   goes out when Codex's own window is closed")
            self.assertRegex(screen, r"2 waiting  again for codex +→ Codex *\n")   # the reason once
            self.assertIn("⧉  Codex", footer)
            self.assertNotIn("enter sends the next", footer)           # Enter cannot send it now
            self.assertEqual(second[0], 1)
            self.assertEqual(second[1].count("Codex is already open in its own window."), 1)   # not stacked
            self.assertIn("Codex's own window was closed; what was said there is not shown here.", after[1])
            self.assertIn("●  Codex gpt-6.2-astra", after[0])
            self.assertNotIn("⧉", after[0])
            self.assertIn("⧉  Claude Code", right)
            self.assertIn("●  Codex gpt-6.2-astra", right)
            self.assertEqual([(a, p) for a, _, p in seen],
                             [("codex", "hi"), ("claude", "hello"), ("codex", "for codex"), ("codex", "again for codex")])
            self.assertEqual(seen[2][1], codex)                       # its own session, after the window
            self.assertEqual(seen[1][1], claude)

    def test_a_new_session_for_an_agent_without_one_belongs_to_this_conversation(self):
        with tempfile.TemporaryDirectory() as folder:
            window = Window(folder)
            with Sandbox(**window.env()) as box:
                async def scenario(pilot, app):
                    await to(pilot, app, "claude")
                    await send(pilot, app, "hello")
                    await settle(pilot, app, 1)
                    await pilot.press("tab", "left")
                    await until(pilot, lambda: "codex" in app.windows and app.windows["codex"]["session"]
                                in window.screen(), timeout=20)
                    session = app.windows["codex"]["session"]
                    conversation = app.thread.id
                    row = box.db.execute("SELECT conversation FROM agent_sessions WHERE native_id=?",
                                         (session,)).fetchone()
                    window.close()
                    await until(pilot, lambda: "codex" not in app.windows, timeout=20)
                    return session, conversation, row[0], app.panes["claude"].ws.session
                session, conversation, stored, claude = run(box, scenario)
            self.assertNotEqual(session, claude)
            self.assertEqual(stored, conversation)

    def test_a_folder_with_spaces_quotes_and_semicolons_runs_exactly_one_program(self):
        with tempfile.TemporaryDirectory() as folder:
            window = Window(folder)
            nasty = Path(folder) / """we ird 'one"; touch INJECTED; $(touch INJECTED2) `touch INJECTED3`"""
            state = Path(folder) / "st ate'; touch INJECTED4 #"
            nasty.mkdir()
            with Sandbox(**window.env(XFRAME_STATE_DIR=str(state))) as box:
                trusted = str(nasty.resolve())
                (box.claude_home / ".claude.json").write_text(json.dumps(
                    {"projects": {trusted: {"hasTrustDialogAccepted": True}}}))
                (box.codex_home / "config.toml").write_text(f"[projects.{json.dumps(trusted)}]\ntrust_level = \"trusted\"\n")
                from ui.app import XframeApp
                import asyncio

                async def main():
                    from test_app import ready
                    app = XframeApp(box.db, nasty)
                    async with app.run_test(size=(146, 32)) as pilot:
                        await ready(pilot, app)
                        await until(pilot, lambda: all(s.state != "checking" for s in app.welcome.facts["agents"]),
                                    timeout=30)
                        await pilot.press("tab", "left")
                        await until(pilot, lambda: "FAKE CODEX INTERACTIVE" in window.screen(), timeout=20)
                        window.close()
                        await until(pilot, lambda: "codex" not in app.windows, timeout=20)
                        await pilot.pause(0.5)
                        return notes(app)
                said = asyncio.run(main())
            calls = window.calls()
            self.assertEqual(len(calls), 1)
            self.assertEqual(calls[0]["argv"][1], trusted)                  # the folder: one argument
            self.assertIn(f"cwd {trusted}", window.screen().replace("\r\n", ""))
            self.assertEqual(window.screen().count("FAKE CODEX INTERACTIVE"), 1)   # one program, once
            self.assertEqual([p.name for p in Path(folder).rglob("INJECTED*")], [])
            self.assertEqual([p.name for p in Path.cwd().rglob("INJECTED*")], [])
            self.assertIn("Codex's own window was closed", said)

    def test_no_terminal_says_why_in_one_line_and_does_nothing_else(self):
        for env, reason in (({}, "there is no graphical display here (DISPLAY and WAYLAND_DISPLAY are not set)"),
                            ({"FAKE_TERM_FAIL": "1"}, "failed (exit 1): fake-terminal: cannot open display")):
            with self.subTest(reason=reason), tempfile.TemporaryDirectory() as folder:
                window = Window(folder)
                with Sandbox(**(window.env(**env) if env else {})) as box:
                    async def scenario(pilot, app):
                        await pilot.press("tab", "left")
                        await pilot.pause(2.5)
                        return notes(app), dict(app.windows), bar(app)
                    said, windows, top = run(box, scenario)
                    sessions_made = box.db.execute("SELECT count(*) FROM agent_sessions").fetchone()[0]
                lines = [line for line in said.splitlines() if "No terminal window could be opened" in line]
                self.assertEqual(len(lines), 1, said)
                self.assertIn(reason, lines[0])
                self.assertIn("XFRAME_TERMINAL", lines[0])
                self.assertIn("ctrl+t opens Codex here instead", lines[0])
                self.assertEqual(windows, {})
                self.assertNotIn("⧉", top)
                self.assertEqual(sessions_made, 0)                      # nothing left behind


class Detection(unittest.TestCase):
    def setUp(self):
        self.bin = Path(tempfile.mkdtemp())
        for name in ("tilix", "gnome-terminal", "kitty", "tmux", "x-terminal-emulator"):
            (self.bin / name).write_text("#!/bin/sh\n")
            (self.bin / name).chmod(0o755)

    def test_the_terminal_xframe_runs_in(self):
        import terminals
        base = {"PATH": str(self.bin), "DISPLAY": ":0"}
        cases = [({"TILIX_ID": "x", "VTE_VERSION": "7600"}, "Tilix"), ({"KITTY_WINDOW_ID": "1"}, "kitty"),
                 ({"GNOME_TERMINAL_SERVICE": ":1.2"}, "GNOME Terminal"), ({"TMUX": "/tmp/s,1,0", "TILIX_ID": "x"}, "tmux"),
                 ({}, "x-terminal-emulator")]
        for extra, name in cases:
            with self.subTest(name=name):
                self.assertEqual(terminals.detect({**base, **extra})[0], name)
        with self.assertRaisesRegex(terminals.NoTerminal, "`alacritty` is not on PATH"):
            terminals.detect({**base, "ALACRITTY_WINDOW_ID": "1"})
        with self.assertRaisesRegex(terminals.NoTerminal, "no graphical display"):
            terminals.detect({"PATH": str(self.bin), "TILIX_ID": "x"})
        own = terminals.detect({**base, "XFRAME_TERMINAL": "tilix -w {cwd} -e {command}"})
        self.assertEqual(own, ("XFRAME_TERMINAL", ["tilix", "-w", "{cwd}", "-e", "{command}"]))
        with self.assertRaisesRegex(terminals.NoTerminal, "no {command} or {argv}"):
            terminals.detect({**base, "XFRAME_TERMINAL": "tilix"})

    def test_placeholders_never_add_an_argument(self):
        import terminals
        argv = ["/py thon", "cli.py", "native-run", "/st ate'; rm -rf ~ #/job"]
        folder = "/a b'; touch X; $(y)"
        tilix = dict((name, t) for name, _, t in terminals.KNOWN)["Tilix"]
        filled = terminals.fill(tilix, argv, folder)
        self.assertEqual(filled, ["tilix", f"--working-directory={folder}", "-e", shlex.join(argv)])
        self.assertEqual(shlex.split(filled[3]), argv)                       # parsed back: the same argv
        gnome = dict((name, t) for name, _, t in terminals.KNOWN)["GNOME Terminal"]
        self.assertEqual(terminals.fill(gnome, argv, folder)[-4:], argv)


if __name__ == "__main__":
    unittest.main()
