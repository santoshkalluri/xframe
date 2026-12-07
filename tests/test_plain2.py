"""Plain line input through tmux, with only the stand-in agents."""

import os
import subprocess
import sys
import time
import unittest

from helpers import ROOT, Sandbox
from test_route1 import TMUX, terminal


def prompts(box):
    return [(call["agent"], call["argv"][-1]) for call in box.turn_calls()]


def burst(app, words, rate=50):
    next_key = time.monotonic()
    for char in words:
        app.type(char)
        next_key += 1 / rate
        time.sleep(max(0, next_key - time.monotonic()))


@unittest.skipUnless(TMUX, "tmux is required")
class PlainKeys(unittest.TestCase):
    def expect(self, app, box, expected):
        app.wait(lambda: len(prompts(box)) >= len(expected), repr(expected), timeout=4)
        self.assertEqual(prompts(box), expected)

    def test_enter_ends_each_line_during_reply(self):
        with Sandbox() as box:
            release = box.dir / "release"
            os.environ["FAKE_GATE"] = str(release)
            with terminal(box, plain=True) as app:
                first = "ahead-RUN [fake:gate]"
                app.send(first)
                self.expect(app, box, [("claude", first)])
                app.send("one-for-claude")
                time.sleep(.2)
                app.send("/codex")
                time.sleep(.2)
                burst(app, "only-for-codex", rate=60)
                app.keys("Enter")
                release.touch()
                self.expect(app, box, [("claude", first), ("claude", "one-for-claude"),
                                       ("codex", "only-for-codex")])

    def test_enter_ends_command_before_immediate_typing(self):
        with Sandbox() as box, terminal(box, plain=True) as app:
            app.send("/codex")
            burst(app, "order-0 [fake:lines]")
            app.keys("Enter")
            self.expect(app, box, [("codex", "order-0 [fake:lines]")])

    def test_escape_keeps_the_next_character(self):
        with Sandbox() as box, terminal(box, plain=True) as app:
            app.keys("Escape")
            time.sleep(.85)
            burst(app, "/codex")
            app.keys("Enter")
            burst(app, "for-codex-only")
            app.keys("Enter")
            self.expect(app, box, [("codex", "for-codex-only")])

    def test_escape_followed_immediately_by_text(self):
        with Sandbox() as box, terminal(box, plain=True) as app:
            app.keys("Escape", "x")
            burst(app, "ylophone-2", rate=60)
            app.keys("Enter")
            self.expect(app, box, [("claude", "xylophone-2")])

    def test_home_end_and_cursor_edits(self):
        with Sandbox() as box, terminal(box, plain=True) as app:
            app.type("abc")
            app.keys("Home")
            app.send("X")
            self.expect(app, box, [("claude", "Xabc")])
            app.type("abc")
            app.keys("Left", "End")
            app.type("X")
            app.keys("C-a", "Delete", "Right", "BSpace", "C-e")
            app.send("Y")
            app.type("drop this 中間")
            app.keys("Left", "Left", "C-w")
            app.type("that ")
            app.keys("Left", "Left", "C-u")
            app.send("Z")
            self.expect(app, box, [("claude", "Xabc"), ("claude", "cXY"),
                                   ("claude", "Zt 中間")])

    def test_history_down_restores_draft(self):
        with Sandbox() as box, terminal(box, plain=True) as app:
            old = "old-cobalt [fake:lines]"
            app.send(old)
            self.expect(app, box, [("claude", old)])
            app.type("keep-plum-0")
            app.keys("Up")
            app.wait(lambda: app.screen().rstrip().endswith("> " + old), "the recalled history entry")
            app.keys("Down", "Enter")
            self.expect(app, box, [("claude", old), ("claude", "keep-plum-0")])

    def test_edits_typed_during_a_reply(self):
        with Sandbox() as box:
            release = box.dir / "release"
            os.environ["FAKE_GATE"] = str(release)
            with terminal(box, plain=True) as app:
                first = "editing [fake:gate]"
                app.send(first)
                self.expect(app, box, [("claude", first)])
                app.type("abc")
                app.keys("Left", "BSpace")
                app.type("Z")
                release.touch()
                app.wait(lambda: app.screen().rstrip().endswith("> aZc"), "the edited draft", timeout=4)
                app.keys("Enter")
                self.expect(app, box, [("claude", first), ("claude", "aZc")])

    def test_unicode_and_outer_spaces_reach_the_agent(self):
        with Sandbox() as box, terminal(box, plain=True) as app:
            words = "  E0 é 中 Z+A /x [fake:lines]  "
            app.send(words)
            self.expect(app, box, [("claude", words)])

    def test_wide_characters_keep_the_visible_cursor_in_place(self):
        with Sandbox() as box, terminal(box, plain=True) as app:
            wide = "中" * 95
            app.type(wide + "ab")
            app.keys("Left", "Left")
            app.wait(lambda: app.screen().rstrip().endswith("中ab"), "the draft tail", timeout=4)
            position = app.tmux("display-message", "-p", "-t", "chat:0.0", "#{cursor_x}").stdout
            tail = app.screen().rstrip().splitlines()[-1]
            self.assertTrue(tail.startswith("> "), repr(tail))
            self.assertEqual(int(position), 2 + 2 * tail.count("中"))
            app.keys("Enter")
            self.expect(app, box, [("claude", wide + "ab")])

    def test_interrupt_keeps_already_entered_line(self):
        with Sandbox() as box, terminal(box, plain=True) as app:
            first = "STOP [fake:working]"
            app.send(first)
            app.wait_screen("[running]")
            app.send("ENTERED-BEFORE-STOP")
            app.keys("C-c")
            self.expect(app, box, [("claude", first), ("claude", "ENTERED-BEFORE-STOP")])

    def test_help_describes_pastes_and_long_lines(self):
        with Sandbox() as box, terminal(box, plain=True) as app:
            app.send("/help")
            help_screen = app.wait_screen("Plain line mode")
            long_line = "a" * 5535 + "LONG-SINGLE-END"
            app.send(long_line)
            self.expect(app, box, [("claude", long_line)])
            self.assertIn("bracketed paste", help_screen)
            self.assertIn("each Enter", help_screen)
            self.assertIn("supports long lines", help_screen)
            self.assertNotIn("4,000 bytes", help_screen)


class PlainStreams(unittest.TestCase):
    def test_explicit_plain_mode_reads_from_a_pipe(self):
        with Sandbox(XFRAME_PLAIN="1") as box:
            result = subprocess.run(
                [sys.executable, str(ROOT / "cli.py"), "--db", str(box.db_path)],
                cwd=box.workspace, input="/help\n/claude\nPIPE1-SEED\n/exit\n",
                capture_output=True, text=True, check=True, timeout=12,
                env={**os.environ, "HOME": str(box.dir / "home"), "TERM": "xterm-256color"})
            self.assertEqual(prompts(box), [("claude", "PIPE1-SEED")], result.stdout)


if __name__ == "__main__":
    unittest.main()
