"""The installed `xframe` command in a real pty (a private tmux server), with the fake agents.

This checks what Textual's headless pilot cannot: the real terminal path, the
native handoff (suspend, a full-screen child, resume) and leaving the app.
Set XFRAME_CAPTURE_DIR to keep ANSI captures of each screen (for screenshots).
"""

import contextlib
import os
from pathlib import Path
import re
import shutil
import signal
import subprocess
import time
import unittest

from helpers import ROOT, Sandbox, alive

TMUX = shutil.which("tmux")
INSTALLED = shutil.which("xframe") or str(ROOT / "xframe")


@unittest.skipUnless(TMUX, "tmux is not installed")
class RealTerminalTest(unittest.TestCase):
    def setUp(self):
        self.capture_dir = os.environ.get("XFRAME_CAPTURE_DIR")

    def tmux(self, *args, check=True):
        return subprocess.run([TMUX, "-L", self.server, *args], capture_output=True, text=True,
                              check=check, timeout=20)

    def screen(self, ansi=False):
        args = ["capture-pane", "-p", "-t", "main"] + (["-e"] if ansi else [])
        return self.tmux(*args).stdout

    def wait_for(self, text, timeout=15):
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
        self.tmux("send-keys", "-t", "main", *keys)

    @contextlib.contextmanager
    def started(self, box, *extra, size=(120, 34), after="sleep 30"):
        """The installed xframe in a private tmux server; the pane shell reports how it ended."""
        self.server = f"xframe-test-{os.getpid()}-{self._testMethodName[-20:]}"
        env = [f"{key}={os.environ[key]}" for key in
               ("PATH", "FAKE_STATE", "FAKE_LOG", "FAKE_DELAY", "XFRAME_STATE_DIR")]
        env += ["FAKE_NATIVE_SECONDS=30", "LANG=" + os.environ.get("LANG", "C.UTF-8"), *extra]
        command = f"{INSTALLED} --db {box.db_path}; echo XFRAME-EXITED-$?; {after}"
        args = ["-u", "-f", "/dev/null", "new-session", "-d", "-s", "main", "-x", str(size[0]),
                "-y", str(size[1]), "-c", str(box.workspace)]
        for item in env:
            args += ["-e", item]
        self.tmux(*args, command)
        try:
            yield
        finally:
            self.tmux("kill-server", check=False)
            socket = Path(os.environ.get("TMUX_TMPDIR", "/tmp"), f"tmux-{os.getuid()}", self.server)
            socket.unlink(missing_ok=True)

    def xframe_pid(self):
        shell = int(self.tmux("display", "-p", "-t", "main", "#{pane_pid}").stdout.strip())
        for line in subprocess.run(["ps", "-o", "pid=,args=", "--ppid", str(shell)], capture_output=True,
                                   text=True).stdout.splitlines():
            pid, _, args = line.strip().partition(" ")
            if "cli.py" in args:
                return int(pid)
        self.fail("xframe process not found")

    def flags(self):
        out = self.tmux("display", "-p", "-t", "main",
                        "#{alternate_on} #{cursor_flag} #{mouse_any_flag} #{mouse_sgr_flag}").stdout.split()
        return dict(zip(("alternate", "cursor", "mouse", "mouse_sgr"), out))

    def test_installed_command_chat_palette_native_and_exit(self):
        with Sandbox() as box, self.started(box):
            self.run_flow(box)

    def test_signals_mid_turn_stop_the_agent_and_leave_the_terminal_sane(self):
        for number, name in ((signal.SIGTERM, "TERM"), (signal.SIGHUP, "HUP")):
            with self.subTest(signal=name), Sandbox() as box, self.started(box, after="stty -a; sleep 30"):
                self.wait_for("AGENT ORCHESTRATION FRAMEWORK")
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
            self.wait_for("AGENT ORCHESTRATION FRAMEWORK")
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
            self.wait_for("AGENT ORCHESTRATION FRAMEWORK")
            self.keys("C-t")
            self.wait_for("FAKE CLAUDE INTERACTIVE")
            back = self.wait_for("returned from Claude Code · exit -9")
            self.assertIn("AGENT ORCHESTRATION FRAMEWORK", back)
            self.keys("-l", "still works [fake:normal]")
            self.keys("Enter")
            self.wait_for(re.compile(r"\$0\.0053"))
            self.keys("C-c")
            self.keys("C-c")
            self.wait_for("XFRAME-EXITED-0")
            self.wait_for("icanon")
            self.assertNotIn("-icanon", self.screen())
            self.assertEqual(self.flags(), {"alternate": "0", "cursor": "1", "mouse": "0", "mouse_sgr": "0"})

    def test_opening_animation_in_a_real_terminal(self):
        """Frames grabbed from the pane while it plays; with XFRAME_CAPTURE_DIR they are kept."""
        with Sandbox() as box, self.started(box, "XFRAME_NO_ANIMATION="):
            frames = []
            deadline = time.monotonic() + 8
            while time.monotonic() < deadline:
                screen = self.screen(ansi=True)
                if not frames or screen != frames[-1]:
                    frames.append(screen)
                if "AGENT ORCHESTRATION FRAMEWORK" in screen and "0.167.0" in screen and len(frames) > 3 \
                        and frames[-1] == self.screen(ansi=True):
                    time.sleep(0.3)
                    if self.screen(ansi=True) == frames[-1]:
                        break
                time.sleep(0.03)
            plain = [re.sub(r"\x1b\[[0-9;]*m", "", f) for f in frames]
            partial = [f for f in plain if "██" in f and "AGENT ORCHESTRATION" not in f]
            self.assertTrue(partial, "no frame caught the wordmark before the subtitle")
            self.assertIn("AGENT ORCHESTRATION FRAMEWORK", plain[-1])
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
                self.wait_for("AGENT ORCHESTRATION FRAMEWORK")
                time.sleep(1.5)
                prompt = [line for line in self.screen().splitlines() if line.startswith("\u276f ")]
                self.assertEqual(prompt[-1].strip(), "\u276f abcdef", self.screen())
                self.keys("C-c")
                self.keys("C-c")
                self.keys("C-c")
                self.keys("C-c")
                self.wait_for("XFRAME-EXITED-0")

    def test_lang_c_and_sixteen_colour_terminal(self):
        with Sandbox() as box, self.started(box, "LANG=C", "LC_ALL=C", "TERM=xterm"):
            self.wait_for("AGENT ORCHESTRATION FRAMEWORK".lower())
            self.wait_for("0.167.0")
            self.keys("-l", "hi [fake:toolfail]")
            self.keys("Enter")
            screen = self.wait_for("last line is lost")
            self.wait_for(re.compile(r"\$0\.0042"))          # the turn is over before ctrl+c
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
        welcome = self.wait_for("AGENT ORCHESTRATION FRAMEWORK")
        self.wait_for("0.167.0")
        self.assertIn("██╗", welcome)
        self.keep("tmux-welcome-120x34")

        # A message streams in; the banner is not printed again.
        self.keys("-l", "Why does the parser drop the last line? [fake:showcase]")
        self.keys("Enter")
        self.wait_for(re.compile(r"\d+ tools · \$0\.0042"))
        self.wait_for("must stay visible")
        self.keep("tmux-chat-120x34")

        # The palette opens on "/", filters, and Esc closes it.
        self.keys("-l", "/se")
        palette = self.wait_for("Resume a saved conversation")
        self.assertNotIn("Leave XFRAME", palette)
        self.keep("tmux-palette-120x34")
        self.keys("Escape")
        time.sleep(0.4)
        self.assertNotIn("Resume a saved conversation", self.screen())

        # Native handoff: the fake full-screen CLI takes the terminal, a key exits it.
        self.keys("C-t")
        native = self.wait_for("FAKE CLAUDE INTERACTIVE")
        session = re.search(r"session ([0-9a-f-]{36})", native).group(1)
        self.keep("tmux-native-120x34")
        self.keys("q")
        back = self.wait_for("returned from Claude Code · exit 0")
        self.assertIn(session[:8], back)
        self.assertIn("must stay visible", back)        # the transcript survived the handoff
        native_calls = [c for c in box.calls() if c["argv"][:1] == ["--resume"]]
        self.assertEqual(native_calls[-1]["argv"], ["--resume", session])
        self.keep("tmux-after-native-120x34")

        # The next interactive message resumes the same session.
        self.keys("-l", "one more [fake:normal]")
        self.keys("Enter")
        self.wait_for(re.compile(r"\$0\.0053"))
        resumed = box.turn_calls()[-1]["argv"]
        self.assertEqual(resumed[5:7], ["--resume", session])

        # Ctrl+C twice leaves cleanly with exit status 0.
        self.keys("C-c")
        self.wait_for("ctrl+c again to exit")
        self.keys("C-c")
        self.wait_for("XFRAME-EXITED-0")


if __name__ == "__main__":
    unittest.main()
