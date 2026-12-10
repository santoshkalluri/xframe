"""Timed Tab bytes through the CLI's real terminal driver, with fake agents."""
import codecs
from contextlib import contextmanager
import fcntl
import os
import pty
import select
import shlex
import struct
import subprocess
import sys
import termios
import time
import unittest

import pyte

from helpers import FAKES, ROOT, Sandbox
import sessions


PAUSES = (0.05, 0.2, 0.45, 0.59, 0.8, 1.2, 1.9)
ARROWS = {"up": b"\x1b[A", "down": b"\x1b[B", "left": b"\x1b[D", "right": b"\x1b[C"}
REPEAT_DELAY = 0.15
REPEAT_INTERVAL = 0.035
# Force repeats into the shortest cell and exactly one repeat into the 0.20 s cell.
REPEAT_DELAYS = {0.05: 0.01, 0.2: 0.18}


class Terminal:
    def __init__(self, master):
        self.master = master
        self.screen = pyte.Screen(146, 32)
        self.stream = pyte.Stream(self.screen)
        self.decode = codecs.getincrementaldecoder("utf-8")("replace")

    @property
    def text(self):
        return "\n".join(self.screen.display)

    @property
    def agents(self):
        return next((line for line in self.screen.display
                     if line.startswith("── ") and "Codex" in line and "Claude Code" in line), "")

    def wait(self, seconds):
        deadline = time.monotonic() + seconds
        while (left := deadline - time.monotonic()) > 0:
            if not select.select([self.master], [], [], left)[0]:
                break
            self.stream.feed(self.decode.decode(os.read(self.master, 65536)))

    def until(self, condition, timeout=15):
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            self.wait(0.02)
            if condition():
                return
        raise AssertionError("\n".join(line.rstrip() for line in self.screen.display).strip())

    def type(self, data):
        os.write(self.master, data)

    def chord(self, pause, arrow, repeats=False, repeat_delay=REPEAT_DELAY):
        start = time.monotonic()
        self.type(b"\t")
        repeat_at = repeat_delay
        while repeats and repeat_at < pause:
            self.wait(start + repeat_at - time.monotonic())
            self.type(b"\t")
            repeat_at += REPEAT_INTERVAL
        self.wait(start + pause - time.monotonic())
        self.type(ARROWS[arrow])


@contextmanager
def terminal():
    with Sandbox(XFRAME_BACKGROUND="dark", FAKE_NATIVE_QUICK="1") as box:
        home = box.dir / "home"
        home.mkdir()
        native_log = box.dir / "terminal.log"
        native_terminal = shlex.quote(str(FAKES / "fake-terminal"))
        env = {**os.environ, "TERM": "xterm-256color", "HOME": str(home),
               "XDG_CONFIG_HOME": str(home / "config"), "XDG_DATA_HOME": str(home / "data"),
               "XDG_STATE_HOME": str(home / "state"), "XDG_CACHE_HOME": str(home / "cache"),
               "FAKE_TERM_LOG": str(native_log),
               "XFRAME_TERMINAL": f"{native_terminal} --cwd {{cwd}} -e {{command}}"}
        env.pop("NO_COLOR", None)
        master, slave = pty.openpty()
        fcntl.ioctl(slave, termios.TIOCSWINSZ, struct.pack("HHHH", 32, 146, 0, 0))
        process = subprocess.Popen(
            [sys.executable, str(ROOT / "cli.py"), "--db", str(box.db_path)],
            stdin=slave, stdout=slave, stderr=slave, cwd=box.workspace, env=env,
            start_new_session=True,
        )
        os.close(slave)
        tty = Terminal(master)
        try:
            tty.until(lambda: "Message Claude Code" in tty.text and "tab agent" in tty.text
                      and "Codex gpt-6.2-astra" in tty.agents, timeout=25)
            tty.wait(0.25)
            yield tty, box
        finally:
            if native_log.exists():
                native_log.with_suffix(".log.close").touch()
            try:
                if process.poll() is None:
                    process.terminate()
                    process.wait(timeout=5)
            except subprocess.TimeoutExpired:
                process.kill()
                process.wait()
            finally:
                os.close(master)


class TabHold(unittest.TestCase):
    def check_arrow(self, tty, box, pause, arrow, repeats, repeat_delay=REPEAT_DELAY):
        tty.type(b"/model sonnet\r")
        tty.until(lambda: "Claude Code sonnet 5.5 " in tty.agents)
        codex_model = tty.agents.split("Codex ", 1)[1].split(" ── ", 1)[0].split()[0]
        tty.chord(pause, arrow, repeats, repeat_delay)
        tty.wait(0.25)
        self.assertIn("Message Claude Code", tty.text)
        self.assertIn(f"Codex {codex_model}", tty.agents)
        if arrow in ("up", "down"):
            model = "fable 5.2" if arrow == "up" else "haiku 5.5"
            self.assertIn(f"Claude Code {model} ", tty.agents)
        else:
            agent = "codex" if arrow == "left" else "claude"
            native_screen = box.dir / "terminal.log.screen"
            tty.until(lambda: native_screen.exists()
                      and f"FAKE {agent.upper()} INTERACTIVE".encode() in native_screen.read_bytes())
            self.assertIn("Claude Code sonnet 5.5 ", tty.agents)

    def test_each_arrow_at_each_pause_with_and_without_repeats(self):
        for pause in PAUSES:
            for arrow in ARROWS:
                for repeats in (False, True):
                    if not repeats and pause > 0.9:
                        continue        # a real held Tab has repeated by then; without repeats it was a tap
                    with self.subTest(pause=pause, arrow=arrow, repeats=repeats), terminal() as (tty, box):
                        repeat_delay = REPEAT_DELAYS.get(pause, REPEAT_DELAY)
                        self.check_arrow(tty, box, pause, arrow, repeats, repeat_delay)

    def test_five_second_hold(self):
        with terminal() as (tty, box):
            self.check_arrow(tty, box, 5, "down", True, 0.66)

    def test_tap_is_visible_at_once_and_settles(self):
        with terminal() as (tty, _):
            tty.type(b"\t")
            tty.wait(0.2)
            self.assertIn("Message Codex", tty.text)
            tty.until(lambda: "tab agent" in tty.text)
            self.assertIn("Message Codex", tty.text)

    def test_letter_digit_enter_and_paste_resolve_tap_before_input(self):
        for first, message in ((b"q", "q follows Tab"), (b"7", "7 follows Tab"),
                               (b"\r", "draft for Enter"),
                               (b"\x1b[200~pasted 7\x1b[201~", "pasted 7")):
            with self.subTest(first=first), terminal() as (tty, box):
                if first == b"\r":
                    tty.type(message.encode())
                tty.type(b"\t" + first)
                if first in (b"q", b"7"):
                    tty.type(message[1:].encode())
                tty.wait(0.12)
                self.assertIn("tab agent", tty.text)
                if first != b"\r":
                    tty.type(b"\r")
                tty.until(lambda: bool(box.turn_calls()))
                self.assertEqual([call["agent"] for call in box.turn_calls()], ["codex"])
                self.assertEqual(box.turn_calls()[0]["argv"][-1], message)

    def test_delayed_chord_keeps_draft_and_saved_recipient(self):
        with terminal() as (tty, box):
            tty.type(b"/claude\r")
            tty.until(lambda: "already selected" in tty.text)
            saved = sessions.setting(box.db, "last_agent")
            tty.type(b"draft before Tab\t")
            tty.wait(0.8)
            self.assertIn("draft before Tab", tty.text)
            self.assertIn("↑↓ Claude Code model", tty.text)
            # The entry the screen shows is saved at once, so a hard end in this second keeps it;
            # the draft carries its own recipient, and the chord below puts the selection back.
            self.assertFalse(box.turn_calls())
            tty.type(ARROWS["down"] + b"\r")
            tty.until(lambda: bool(box.turn_calls()))
            turn = box.turn_calls()[0]
            self.assertEqual(turn["agent"], "claude")
            self.assertIn("draft before Tab", turn["argv"])
            self.assertIn(sessions.setting(box.db, "last_agent"), (saved, "claude"))

    def test_two_and_three_taps_at_repeat_delay_and_faster(self):
        for gap in (0.08, 0.25, 0.66, 2.1):
            with self.subTest(gap=gap), terminal() as (tty, _):
                for target in ("Codex", "Claude Code", "Codex"):
                    tty.type(b"\t")
                    tty.wait(min(gap, 0.07))
                    self.assertIn(f"Message {target}", tty.text)
                    tty.wait(gap - min(gap, 0.07))
                tty.until(lambda: "tab agent" in tty.text)
                self.assertIn("Message Codex", tty.text)

    def test_up_and_down_after_the_tap_settles_walk_input_history(self):
        with terminal() as (tty, box):
            tty.type(b"history for testing\r")
            tty.until(lambda: bool(box.turn_calls()) and " · ready " in tty.text)
            tty.type(b"\t")
            tty.wait(1.08)
            tty.until(lambda: "Message Codex" in tty.text)
            models = tty.agents
            tty.type(ARROWS["up"])
            tty.until(lambda: any("❯ history for testing" in line for line in tty.screen.display[-6:]))
            tty.type(b"\t")
            tty.wait(1.08)
            tty.type(ARROWS["down"])
            tty.until(lambda: "Message Claude Code" in tty.text)
            self.assertEqual(tty.agents, models)


if __name__ == "__main__":
    unittest.main()
