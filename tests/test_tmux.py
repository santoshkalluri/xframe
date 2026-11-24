"""The installed `xframe` command in a real pty (a private tmux server), with the fake agents.

This checks what Textual's headless pilot cannot: the real terminal path, the
native handoff (suspend, a full-screen child, resume) and leaving the app.
Set XFRAME_CAPTURE_DIR to keep ANSI captures of each screen (for screenshots).
"""

import os
from pathlib import Path
import re
import shutil
import subprocess
import time
import unittest

from helpers import ROOT, Sandbox

TMUX = shutil.which("tmux")
INSTALLED = shutil.which("xframe") or str(ROOT / "xframe")


@unittest.skipUnless(TMUX, "tmux is not installed")
class RealTerminalTest(unittest.TestCase):
    def setUp(self):
        self.server = f"xframe-test-{os.getpid()}"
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

    def test_installed_command_chat_palette_native_and_exit(self):
        with Sandbox() as box:
            env = [f"{key}={os.environ[key]}" for key in
                   ("PATH", "FAKE_STATE", "FAKE_LOG", "FAKE_DELAY", "XFRAME_STATE_DIR")]
            env += ["FAKE_NATIVE_SECONDS=30", "LANG=" + os.environ.get("LANG", "C.UTF-8")]
            command = f"{INSTALLED} --db {box.db_path}; echo XFRAME-EXITED-$?; sleep 30"
            args = ["-u", "-f", "/dev/null", "new-session", "-d", "-s", "main", "-x", "120", "-y", "34",
                    "-c", str(box.workspace)]
            for item in env:
                args += ["-e", item]
            self.tmux(*args, command)
            try:
                self.run_flow(box)
            finally:
                self.tmux("kill-server", check=False)
                socket = Path(os.environ.get("TMUX_TMPDIR", "/tmp"), f"tmux-{os.getuid()}", self.server)
                socket.unlink(missing_ok=True)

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

        # The next embedded message resumes the same session.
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
