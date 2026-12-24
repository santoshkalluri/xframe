"""The installed `xframe` command in a real pty (a private tmux server), with the fake agents.

This checks what Textual's headless pilot cannot: the real terminal path, the
native handoff (suspend, a full-screen child, resume) and leaving the app.
Set XFRAME_CAPTURE_DIR to keep ANSI captures of each screen (for screenshots).
"""

import contextlib
import os
from pathlib import Path
import re
import shlex
import shutil
import signal
import subprocess
import time
import unittest

from helpers import ROOT, Sandbox, alive

TMUX = shutil.which("tmux")
# Always THIS tree's launcher, never the `xframe` on PATH (that one is the owner's installed copy
# with his real chats). It is started through a symlink in the test's own folder, which still
# proves the launcher works through a symlink.
LAUNCHER = ROOT / "xframe"


@unittest.skipUnless(TMUX, "tmux is not installed")
class RealTerminalTest(unittest.TestCase):
    def setUp(self):
        self.capture_dir = os.environ.get("XFRAME_CAPTURE_DIR")

    def tmux(self, *args, check=True):
        return subprocess.run([TMUX, "-L", self.server, *args], capture_output=True, text=True,
                              check=check, timeout=20)

    def screen(self, ansi=False):
        args = ["capture-pane", "-p", "-t", "main:0"] + (["-e"] if ansi else [])   # XFRAME's own window
        return self.tmux(*args).stdout

    def wait_for(self, text, timeout=30):          # generous: a busy machine starts slowly
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            current = self.screen()
            if (re.search(text, current) if isinstance(text, re.Pattern) else text in current):
                return current
            time.sleep(0.15)
        self.fail(f"never saw {text!r}; screen was:\n{self.screen()}")

    def keep(self, name):
        if self.capture_dir:
            Path(self.capture_dir, name + ".ansi").write_text(self.screen(ansi=True).rstrip("\n").replace("\n", "\r\n"))

    def keys(self, *keys):
        self.tmux("send-keys", "-t", "main:0", *keys)

    def wait_window(self, text, timeout=30):
        """An agent's own window (window 1 of this private server) showing text."""
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            done = self.tmux("capture-pane", "-p", "-t", "main:1", check=False)
            if done.returncode == 0 and (re.search(text, done.stdout) if isinstance(text, re.Pattern)
                                         else text in done.stdout):
                return done.stdout
            time.sleep(0.15)
        self.fail(f"the own window never showed {text!r}")

    def window_keys(self, *keys):
        self.tmux("send-keys", "-t", "main:1", *keys)

    def close_window(self, *keys):
        """Keys that end the program in its own window; a visit shorter than 10 s then keeps
        the window open with "Press Enter to close this window.": Enter closes it."""
        self.window_keys(*keys)
        deadline = time.monotonic() + 8
        while time.monotonic() < deadline:
            done = self.tmux("capture-pane", "-p", "-t", "main:1", check=False)
            if done.returncode != 0:
                return                                   # the window is gone already
            if "Press Enter to close this window." in done.stdout:
                self.window_keys("Enter")
                return
            time.sleep(0.15)

    @contextlib.contextmanager
    def started(self, box, *extra, size=(120, 34), after="sleep 30"):
        """The installed xframe in a private tmux server; the pane shell reports how it ended."""
        self.server = f"xframe-test-{os.getpid()}-{self._testMethodName[-20:]}"
        # The whole environment is pinned inside the command: the owner's shell start-up files
        # rewrite PATH inside tmux, and the REAL claude and codex would be found instead of the
        # fakes. Only TERM comes from tmux itself.
        home = box.dir / "home"
        home.mkdir(exist_ok=True)
        env = [f"{key}={value}" for key, value in os.environ.items()
               if key.startswith(("FAKE_", "XFRAME_")) or key in ("PATH", "PYTHONPATH", "CLAUDE_CONFIG_DIR", "CODEX_HOME")]
        env += [f"HOME={home}", "FAKE_NATIVE_SECONDS=30", "LANG=" + os.environ.get("LANG", "C.UTF-8"), *extra]
        # TMUX too (set by this private server for its pane): an agent's own window then opens
        # as a new window of this same private server.
        pinned = "env -i TERM=\"$TERM\" TMUX=\"$TMUX\" " + " ".join(shlex.quote(item) for item in env)
        found = subprocess.run(["sh", "-c", f"{pinned} sh -c 'command -v claude; command -v codex'"],
                               capture_output=True, text=True).stdout.split()
        self.assertEqual(found, [str(box.bin / a) for a in ("claude", "codex") if a in box.agents],
                         "only the fakes may be found as agents")
        link = box.dir / "xframe"
        if not link.is_symlink():
            link.symlink_to(LAUNCHER)
        assert box.db_path.parent == box.dir and str(box.dir) in os.environ["XFRAME_STATE_DIR"]   # never his data
        command = f"{pinned} {shlex.quote(str(link))} --db {shlex.quote(str(box.db_path))}; " \
                  f"echo XFRAME-EXITED-$?; {after}"
        args = ["-u", "-f", "/dev/null", "new-session", "-d", "-s", "main", "-x", str(size[0]),
                "-y", str(size[1]), "-c", str(box.workspace)]
        self.tmux(*args, command)
        try:
            yield
        finally:
            self.tmux("kill-server", check=False)
            socket = Path(os.environ.get("TMUX_TMPDIR", "/tmp"), f"tmux-{os.getuid()}", self.server)
            socket.unlink(missing_ok=True)

    def xframe_pid(self):
        shell = int(self.tmux("display", "-p", "-t", "main:0", "#{pane_pid}").stdout.strip())
        for line in subprocess.run(["ps", "-o", "pid=,args=", "--ppid", str(shell)], capture_output=True,
                                   text=True).stdout.splitlines():
            pid, _, args = line.strip().partition(" ")
            if "cli.py" in args:
                return int(pid)
        self.fail("xframe process not found")

    def flags(self):
        out = self.tmux("display", "-p", "-t", "main:0",
                        "#{alternate_on} #{cursor_flag} #{mouse_any_flag} #{mouse_sgr_flag}").stdout.split()
        return dict(zip(("alternate", "cursor", "mouse", "mouse_sgr"), out))

    def test_installed_command_chat_palette_native_and_exit(self):
        with Sandbox() as box, self.started(box):
            self.run_flow(box)

    def test_signals_mid_turn_stop_the_agent_and_leave_the_terminal_sane(self):
        for number, name in ((signal.SIGTERM, "TERM"), (signal.SIGHUP, "HUP")):
            with self.subTest(signal=name), Sandbox() as box, self.started(box, after="stty -a; sleep 30"):
                self.wait_for("Claude Code and Codex. One window. One chat.")
                self.keys("-l", "wait [fake:hang]")
                self.keys("Enter")
                deadline = time.monotonic() + 15
                while not [c for c in box.calls() if c["agent"] == "grandchild"] and time.monotonic() < deadline:
                    time.sleep(0.1)
                agent = box.turn_calls()[-1]["pid"]
                child = [c["pid"] for c in box.calls() if c["agent"] == "grandchild"][-1]
                os.kill(self.xframe_pid(), number)
                self.wait_for(f"XFRAME-EXITED-{128 + number}")
                deadline = time.monotonic() + 4
                while (alive(agent) or alive(child)) and time.monotonic() < deadline:
                    time.sleep(0.1)
                self.assertFalse(alive(agent), "agent survived")
                self.assertFalse(alive(child), "agent's child survived")
                self.wait_for("icanon")
                self.assertIn(" echo ", self.screen().replace("\n", " "))
                self.assertNotIn("-icanon", self.screen())
                self.assertEqual(self.flags(), {"alternate": "0", "cursor": "1", "mouse": "0", "mouse_sgr": "0"})

    def test_sigkill_of_xframe_takes_the_agent_with_it(self):
        with Sandbox() as box, self.started(box, after="sleep 30"):
            self.wait_for("Claude Code and Codex. One window. One chat.")
            self.keys("-l", "wait [fake:hang]")
            self.keys("Enter")
            deadline = time.monotonic() + 15
            while not [c for c in box.calls() if c["agent"] == "grandchild"] and time.monotonic() < deadline:
                time.sleep(0.1)
            agent = box.turn_calls()[-1]["pid"]
            child = [c["pid"] for c in box.calls() if c["agent"] == "grandchild"][-1]
            os.kill(self.xframe_pid(), signal.SIGKILL)
            self.wait_for("XFRAME-EXITED-137")
            deadline = time.monotonic() + 3
            while alive(agent) and time.monotonic() < deadline:
                time.sleep(0.1)
            self.assertFalse(alive(agent), "agent kept running after XFRAME was SIGKILLed")
            # Documented limit: the agent's own children are not covered by the parent-death signal.
            self.child_after_sigkill = alive(child)
            if alive(child):
                os.kill(child, signal.SIGKILL)

    def test_native_program_crashing_in_full_screen_is_cleaned_up(self):
        with Sandbox() as box, self.started(box, "FAKE_NATIVE_CRASH=1", after="stty -a; sleep 30"):
            self.wait_for("Claude Code and Codex. One window. One chat.")
            self.keys("C-t")                              # its own window: this one stays as it is
            crashed = self.wait_window(re.compile(r"Claude Code ended after \d+ s \(exit -9\)\. Press Enter to close this window\."))
            self.assertIn("Press Enter to close this window.", crashed)
            self.assertIn("⧉", self.screen())             # the agents line: its own window is open
            self.window_keys("Enter")
            back = self.wait_for(re.compile(r"Claude Code( \([^)]+\))? window closed"))
            self.assertIn("Claude Code and Codex. One window. One chat.", back)
            self.keys("-l", "still works [fake:normal]")
            self.keys("Enter")
            self.wait_for(re.compile(r"[●*]  (Claude Code|Codex)  [^\n]*  \d[\d.ms]*s(  | *[│|]? *$)", re.M))    # the reply's last line: it is over
            self.keys("C-c")
            self.keys("C-c")
            self.wait_for("XFRAME-EXITED-0")
            self.wait_for("icanon")
            self.assertNotIn("-icanon", self.screen())
            self.assertEqual(self.flags(), {"alternate": "0", "cursor": "1", "mouse": "0", "mouse_sgr": "0"})

    def test_opening_animation_in_a_real_terminal(self):
        """Frames grabbed from the pane while it plays; with XFRAME_CAPTURE_DIR they are kept."""
        with Sandbox() as box, self.started(box, "XFRAME_NO_ANIMATION=", "COLORTERM=truecolor"):
            frames = []
            deadline = time.monotonic() + 8
            while time.monotonic() < deadline:
                screen = self.screen(ansi=True)
                if not frames or screen != frames[-1]:
                    frames.append(screen)
                if "Claude Code and Codex. One window. One chat." in screen and "0.167.0" in screen and len(frames) > 3 \
                        and frames[-1] == self.screen(ansi=True):
                    time.sleep(0.3)
                    if self.screen(ansi=True) == frames[-1]:
                        break
                time.sleep(0.03)
            plain = [re.sub(r"\x1b\[[0-9;]*m", "", f) for f in frames]
            moving = len({f for f in plain if "▀" in f or "▄" in f})
            self.assertGreater(moving, 3, "no frames of the logo were caught")
            self.assertIn("Claude Code and Codex. One window. One chat.", plain[-1])
            if self.capture_dir:
                chosen = [f for f in frames if "██" in re.sub(r"\x1b\[[0-9;]*m", "", f)]
                picks = [chosen[round(i * (len(chosen) - 1) / 7)] for i in range(8)] if chosen else []
                for index, frame in enumerate(picks):
                    Path(self.capture_dir, f"tmux-intro-frame-{index}.ansi").write_text(
                        frame.rstrip("\n").replace("\n", "\r\n"))
            self.keys("C-c")
            self.keys("C-c")
            self.wait_for("XFRAME-EXITED-0")

    def test_keys_typed_right_after_launch_are_kept(self):
        """A fast typist starts typing the moment the command runs: no key may be lost."""
        for animation in ("", "1"):
            with self.subTest(animation=animation), Sandbox() as box, \
                    self.started(box, f"XFRAME_NO_ANIMATION={animation}"):
                started = time.monotonic()
                for delay, key in ((0.0, "a"), (0.05, "b"), (0.15, "c"), (0.3, "d"), (0.6, "e"), (1.2, "f")):
                    time.sleep(max(0, started + delay - time.monotonic()))
                    self.keys("-l", key)
                self.wait_for("Claude Code and Codex. One window. One chat.")
                time.sleep(1.5)
                prompt = [line for line in self.screen().splitlines() if line.startswith("\u276f ")]
                self.assertEqual(prompt[-1].strip(), "\u276f abcdef", self.screen())
                self.keys("C-c", "C-c")
                self.wait_for("XFRAME-EXITED-0")

    def test_bracketed_paste_with_escapes_never_submits(self):
        """Real pty bracketed-paste bytes: ESC at start, middle and end, several sizes, and a
        paste that arrives during the intro. Nothing is sent before Enter; the text arrives
        whole and in order, with the escape sequences stripped."""
        from textsafe import clean
        cases = [
            ("small-middle", "please review this log:\nERROR \x1b[31mdisk full\x1b[0m\nand tell me what to delete", ""),
            ("start", "\x1b[1mBOLD\x1b[0m first line\nsecond line", ""),
            ("end", "first line\nends with colour reset\x1b[0m", ""),
            ("2k", "\n".join(f"line {n} \x1b[3{n % 8}mcolour {n}\x1b[0m" for n in range(60)), ""),
            ("40k", "\n".join(f"row {n:05d} \x1b[2Kcleared {'x' * 20}" for n in range(1200)), ""),
            ("during-intro", "intro paste \x1b[31mred\x1b[0m\nline two", "XFRAME_NO_ANIMATION="),
        ]
        for name, text, extra in cases:
            with self.subTest(case=name), Sandbox() as box, self.started(box, *([extra] if extra else [])):
                if not extra:
                    self.wait_for("Claude Code and Codex. One window. One chat.")
                    time.sleep(0.3)
                else:
                    time.sleep(0.25)        # the app is starting: the intro is about to play
                buffer = Path(box.dir, "paste.txt")
                buffer.write_bytes(text.encode())
                self.tmux("load-buffer", "-b", "p", str(buffer))
                self.tmux("paste-buffer", "-p", "-b", "p", "-t", "main:0")
                time.sleep(1.5 if name != "40k" else 4)
                self.assertEqual(box.turn_calls(), [], "the paste sent a message by itself")
                self.keys("Enter")
                deadline = time.monotonic() + 15
                while not box.turn_calls() and time.monotonic() < deadline:
                    time.sleep(0.1)
                calls = box.turn_calls()
                self.assertEqual(len(calls), 1, self.screen())
                sent = calls[0]["argv"][-1]
                self.assertEqual(sent, clean(text.replace("\r", "\n")))
                self.assertNotIn("\x1b", sent)

    def test_leaving_during_a_turn_is_clean_for_both_agents(self):
        """SIGTERM, /exit twice, ctrl+c twice and ctrl+d twice while a turn runs: one plain
        line first where a key is involved, then a clean exit with no traceback."""
        dirty = ("Traceback", "Exception ignored", "Event loop is closed", "never retrieved")
        for agent in ("claude", "codex"):
            for how in ("sigterm", "/exit", "C-c", "C-d"):
                with self.subTest(agent=agent, how=how), Sandbox() as box, \
                        self.started(box, after="sleep 30"):
                    self.wait_for("Claude Code and Codex. One window. One chat.", 40)      # slow under load
                    self.keys("-l", f"/{agent}")
                    self.keys("Enter")
                    time.sleep(0.3)
                    self.keys("-l", "wait [fake:hang]")
                    self.keys("Enter")
                    deadline = time.monotonic() + 10
                    while not [c for c in box.calls() if c["agent"] == "grandchild"]:
                        self.assertLess(time.monotonic(), deadline, self.screen())
                        time.sleep(0.1)
                    if how == "sigterm":
                        os.kill(self.xframe_pid(), signal.SIGTERM)
                        code = "143"
                    else:
                        press = (lambda: (self.keys("-l", "/exit"), self.keys("Enter"))) if how == "/exit" \
                            else (lambda: self.keys(how))
                        press()
                        first = self.wait_for(re.compile(r"(Claude Code|Codex) is replying|ctrl\+[cd] again to exit"))
                        self.assertNotIn("XFRAME-EXITED", first)
                        press()
                        code = "0"
                    self.wait_for(f"XFRAME-EXITED-{code}", 15)
                    time.sleep(0.8)
                    screen = self.screen()
                    for word in dirty:
                        self.assertNotIn(word, screen)

    def test_native_failing_at_once_shows_its_reason(self):
        with Sandbox() as box, self.started(box, "FAKE_NATIVE_FAIL=1"):
            self.wait_for("Claude Code and Codex. One window. One chat.")
            self.keys("C-t")
            failed = self.wait_window("Press Enter to close")     # its words stay in its own window
            self.assertRegex(failed, r"Claude Code ended after \d+ s \(exit 1\)\. Press Enter to close this window\.")
            self.assertIn("Error: No conversation found with session ID", failed)
            self.window_keys("Enter")
            self.wait_for(re.compile(r"Claude Code( \([^)]+\))? window closed"))

    def test_normal_exit_leaves_the_conversation_in_scrollback(self):
        with Sandbox() as box, self.started(box, "NO_COLOR=1", after="sleep 30"):
            self.wait_for("[X] FRAME")                       # no colour: the one-line mark
            self.keys("-l", "remember PLUM-204 [fake:lines]")
            self.keys("Enter")
            self.wait_for("SECOND: COBALT")
            self.keys("-l", "/exit")
            self.keys("Enter")
            screen = self.wait_for("XFRAME-EXITED-0")
            self.assertIn("> remember PLUM-204 [fake:lines]", screen)
            self.assertIn("FIRST: LANTERN", screen)
            self.assertIn("Back to these chats: run xframe, then /sessions.", screen)

    def test_lang_c_and_sixteen_colour_terminal(self):
        with Sandbox() as box, self.started(box, "LANG=C", "LC_ALL=C", "TERM=xterm"):
            self.wait_for("[X] FRAME")                       # 16 colours: the one-line mark
            self.wait_for("0.167.0")
            self.keys("-l", "hi [fake:toolfail]")
            self.keys("Enter")
            screen = self.wait_for("last line is lost")
            self.wait_for(re.compile(r"[●*]  (Claude Code|Codex)  [^\n]*  \d[\d.ms]*s(  | *[│|]? *$)", re.M))   # the turn is over before ctrl+c
            self.keep("tmux-lang-c-xterm-120x34")
            self.assertNotIn("█", screen)
            self.assertNotIn("❯", screen)
            self.assertIn("> ", screen)
            ansi = self.screen(ansi=True)
            self.assertNotRegex(ansi, r"\x1b\[[0-9;]*38;[25];")   # no 256/true colour codes
            self.keys("C-c")
            self.keys("C-c")
            self.wait_for("XFRAME-EXITED-0")

    def run_flow(self, box):
        welcome = self.wait_for("Claude Code and Codex. One window. One chat.")
        self.wait_for("0.167.0")
        self.assertNotIn("██╗", welcome)                        # never the old block banner
        self.assertTrue(any(ch in welcome for ch in "▀▄▌▐"))     # the logo, mapped to 256 colours in tmux
        self.keep("tmux-welcome-120x34")

        # A message streams in; the banner is not printed again.
        self.keys("-l", "/model claude-haiku-5-5")
        self.keys("Enter")
        self.wait_for("Claude Code haiku 5.5")
        self.keys("-l", "Why does the parser drop the last line? [fake:showcase]")
        self.keys("Enter")
        screen = self.wait_for(re.compile(r"●  Claude Code  [^\n]*\d+ tools"))
        self.assertNotIn("$0.0042", screen)                 # a subscription: no dollar figure
        self.wait_for("must stay visible")
        initial = box.turn_calls()[-1]["argv"]
        session = initial[initial.index("--session-id") + 1]
        self.keep("tmux-chat-120x34")

        # The palette opens on "/", filters, and Esc closes it.
        self.keys("-l", "/se")
        palette = self.wait_for("Open a saved chat")
        self.assertNotIn("Leave XFRAME", palette)
        self.keep("tmux-palette-120x34")
        self.keys("Escape")
        time.sleep(0.4)
        self.assertNotIn("Open a saved chat", self.screen())

        # Native handoff: the fake full-screen CLI takes the terminal, a key exits it.
        self.keys("C-t")
        native = self.wait_window("FAKE CLAUDE INTERACTIVE")   # in its own window
        self.assertIn(f"session {session}", native)
        self.keep("tmux-native-120x34")
        self.close_window("m")                           # "m": a message is sent in there
        back = self.wait_for(re.compile(r"Claude Code( \([^)]+\))? window closed"))
        self.assertIn("must stay visible", back)        # this window was never taken over
        native_calls = [c["argv"] for c in box.calls()
                        if c["agent"] == "claude" and c["argv"][-2:-1] == ["--resume"]]
        self.assertEqual(native_calls, [["--model", "claude-haiku-5-5", "--resume", session]])
        self.keep("tmux-after-native-120x34")

        # The next interactive message resumes the same session.
        self.keys("-l", "one more [fake:normal]")
        self.keys("Enter")
        self.wait_for(re.compile(r"one more.*\n(?:.*\n)*.*context [\d.]+k / 1M"))
        resumed = box.turn_calls()[-1]["argv"]
        self.assertEqual(resumed[resumed.index("--model") + 1], "claude-haiku-5-5")
        self.assertEqual(resumed[resumed.index("--resume") + 1], session)

        # Ctrl+C twice leaves cleanly with exit status 0.
        self.keys("C-c")
        self.wait_for("ctrl+c again to exit")
        self.keys("C-c")
        self.wait_for("XFRAME-EXITED-0")


if __name__ == "__main__":
    unittest.main()
