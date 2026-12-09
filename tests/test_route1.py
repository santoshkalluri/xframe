"""Crash recovery through the real terminal and CLI, with private data and stand-ins."""

from contextlib import contextmanager
import json
import os
from pathlib import Path
import shlex
import shutil
import signal
import sqlite3
import subprocess
import sys
import tempfile
import time
import unittest

from helpers import ROOT, Sandbox, alive


STOPPED = "This turn never finished: XFRAME stopped while it ran."
TMUX = shutil.which("tmux")


class Terminal:
    def __init__(self, box, socket, plain):
        self.box = box
        self.socket = socket
        self.plain = plain

    def tmux(self, *args, check=True):
        return subprocess.run([TMUX, "-S", str(self.socket), *args], check=check,
                              capture_output=True, text=True, timeout=10)

    def screen(self):
        return self.tmux("capture-pane", "-p", "-t", "chat:0.0").stdout

    def start(self, *, ready=None):
        box = self.box
        home = box.dir / "home"
        home.mkdir(exist_ok=True)
        env = {key: value for key, value in os.environ.items()
               if key.startswith(("FAKE_", "XFRAME_")) or key in ("PATH", "PYTHONPATH", "CODEX_HOME", "CLAUDE_CONFIG_DIR",
                                                                  "XDG_RUNTIME_DIR")}
        env.update(HOME=str(home), LANG="C.UTF-8", TERM="xterm-256color")
        env.pop("XFRAME_PLAIN", None)
        if self.plain:
            env["XFRAME_PLAIN"] = "1"
        command = "exec " + shlex.join(["env", "-i", *(f"{k}={v}" for k, v in env.items()),
                                        sys.executable, str(ROOT / "cli.py"), "--db", str(box.db_path)])
        if self.tmux("has-session", "-t", "chat", check=False).returncode:
            self.tmux("-u", "-f", "/dev/null", "new-session", "-d", "-s", "chat", "-x", "146", "-y", "32",
                      "-c", str(box.workspace), command, ";", "set-option", "remain-on-exit", "on",
                      ";", "set-option", "status", "off")
        else:
            self.tmux("respawn-pane", "-t", "chat:0.0", "-c", str(box.workspace), command)
        self.wait_screen(ready or ("\n>\n" if self.plain else "Message "))

    @property
    def pid(self):
        return int(self.tmux("display-message", "-p", "-t", "chat:0.0", "#{pane_pid}").stdout)

    def stop(self, how):
        if how == "window":
            pid = self.pid
            self.tmux("kill-session", "-t", "chat")
            self.wait(lambda: not alive(pid), "exit after closing the terminal")
            return
        os.kill(self.pid, how)
        self.wait(lambda: self.tmux("display-message", "-p", "-t", "chat:0.0",
                                   "#{pane_dead}").stdout.strip() == "1", f"exit on {how}")

    def keys(self, *keys):
        self.tmux("send-keys", "-t", "chat:0.0", *keys)

    def type(self, words):
        self.keys("-l", "--", words)

    def send(self, words):
        self.type(words)
        self.keys("Enter")

    def wait(self, check, what, timeout=20):
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            if value := check():
                return value
            time.sleep(0.025)
        raise AssertionError(f"Timed out waiting for {what}.\n{self.screen()}")

    def wait_screen(self, words):
        def visible():
            screen = self.screen()
            return screen if words in screen else None
        return self.wait(visible, repr(words))

    def open_chat(self):
        self.send("/sessions")
        self.wait_screen("saved chats")
        self.keys("Enter")
        self.wait_screen("route one opening")

    def close(self):
        self.tmux("kill-server", check=False)


@contextmanager
def terminal(box, *, plain=False):
    with tempfile.TemporaryDirectory(prefix="route1-tmux-", dir="/tmp") as scratch:
        app = Terminal(box, Path(scratch) / "socket", plain)
        try:
            app.start()
            yield app
        finally:
            app.close()


def turns(box):
    try:
        return box.db.execute("SELECT * FROM turns ORDER BY id").fetchall()
    except sqlite3.OperationalError as exc:
        if "no such table" not in str(exc):
            raise
        return []


def draft_text(box, words):
    return any(json.loads(value).get("text") == words for (value,) in box.db.execute(
        "SELECT value FROM settings WHERE key LIKE 'draft:chat:%'"))


def received(app, words):
    return app.wait(lambda: next((call for call in app.box.turn_calls()
                                 if any(words in arg for arg in call["argv"])), None), words)


def send_and_finish(app, words):
    before = max((row["id"] for row in turns(app.box)), default=0)
    app.send(words)
    received(app, words)
    app.wait(lambda: any(row["id"] > before and row["outcome"] == "completed"
                         for row in turns(app.box)), "completed turn")
    if not app.plain:
        app.wait_screen("route one opening · ready")


@unittest.skipUnless(TMUX, "tmux is required")
class DraftRecovery(unittest.TestCase):
    def two_agents(self, app, initial="claude"):
        first, second = (("claude", "codex") if initial == "claude" else ("codex", "claude"))
        app.send("/" + first)
        app.wait_screen("Message " + {"claude": "Claude Code", "codex": "Codex"}[first])
        send_and_finish(app, "route one opening")
        app.send("/" + second)
        app.wait_screen("Message " + {"claude": "Claude Code", "codex": "Codex"}[second])
        send_and_finish(app, "route one second")

    def check_draft(self, expected, how):
        names = {"claude": "Claude Code", "codex": "Codex"}
        with Sandbox() as box, terminal(box) as app:
            self.two_agents(app, expected)
            app.keys("Tab")
            app.wait_screen(f"Message {names[expected]}")
            app.type("route one draft")
            app.wait(lambda: draft_text(box, "route one draft"), "saved draft")
            saved_selection = box.db.execute(
                "SELECT value FROM settings WHERE key LIKE 'chat.target:%'").fetchone()
            app.stop(how)
            app.start()
            app.open_chat()
            app.wait_screen("route one draft")
            app.keys("Enter")
            self.assertEqual(received(app, "route one draft")["agent"], expected)
            self.assertIsNotNone(saved_selection, "the chat selection was not saved before exit")

    def test_sigkill_keeps_draft_for_claude(self):
        self.check_draft("claude", signal.SIGKILL)

    def test_sigkill_keeps_draft_for_codex(self):
        self.check_draft("codex", signal.SIGKILL)

    def test_sigterm_sighup_and_window_close_keep_draft(self):
        for how in (signal.SIGTERM, signal.SIGHUP, "window"):
            with self.subTest(how=how):
                self.check_draft("claude", how)

    def test_sigkill_keeps_selected_agent_without_draft(self):
        with Sandbox() as box, terminal(box) as app:
            self.two_agents(app)
            app.keys("Tab")
            app.wait_screen("Message Claude Code")
            app.stop(signal.SIGKILL)
            app.start()
            app.open_chat()
            app.wait_screen("Message Claude Code")

    def test_sigkill_keeps_unsent_model_entry_of_same_agent(self):
        for fail_choice_write in (False, True):
            with self.subTest(fail_choice_write=fail_choice_write), Sandbox() as box, terminal(box) as app:
                self.two_agents(app)
                if fail_choice_write:
                    box.db.executescript("""
                        CREATE TRIGGER refuse_unused_choice BEFORE INSERT ON settings
                        WHEN NEW.key LIKE 'chat.unused:%'
                        BEGIN SELECT RAISE(FAIL, 'unused choice write refused'); END;
                    """)
                app.keys("Tab", "Down")
                app.wait_screen("Message Codex gpt-6.2-sol")
                app.type("route one model draft")
                app.wait(lambda: draft_text(box, "route one model draft"), "saved model draft")
                app.stop(signal.SIGKILL)
                app.start()
                app.open_chat()
                app.wait_screen("route one model draft")
                app.keys("Enter")
                call = received(app, "route one model draft")
                self.assertEqual(call["agent"], "codex")
                self.assertEqual(call["argv"][2], "gpt-6.2-sol")

    def test_locked_write_does_not_hold_up_tab(self):
        with Sandbox() as box, terminal(box) as app:
            self.two_agents(app)
            box.db.execute("BEGIN IMMEDIATE")
            try:
                app.keys("Tab")
                app.wait(lambda: "Message Claude Code" in app.screen(), "switch under write lock", timeout=1)
            finally:
                box.db.rollback()
            app.wait(lambda: not box.db.in_transaction and box.db.execute(
                "SELECT value FROM settings WHERE key='last_agent'").fetchone()[0] == "claude",
                "retry of the selection write")

    def test_tab_retargets_a_saved_draft_before_sigterm(self):
        with Sandbox() as box, terminal(box) as app:
            self.two_agents(app)
            app.keys("Tab")
            app.wait_screen("Message Claude Code")
            app.type("route one draft before Tab")
            app.wait(lambda: draft_text(box, "route one draft before Tab"), "saved draft")
            app.keys("Tab")
            app.wait_screen("Claude Code model")
            app.stop(signal.SIGTERM)
            app.start()
            app.open_chat()
            app.wait_screen("route one draft before Tab")
            app.keys("Enter")
            self.assertEqual(received(app, "route one draft before Tab")["agent"], "codex")


@unittest.skipUnless(TMUX, "tmux is required")
class PlainRecovery(unittest.TestCase):
    def start_turn(self, app, words):
        app.send("/codex")
        app.wait_screen("agent: Codex")
        app.send(words + " [fake:midline]")
        row = app.wait(lambda: next((row for row in reversed(turns(app.box))
                                     if row["outcome"] == "running"), None), "running turn")
        app.wait_screen("line 0")
        return row

    def state(self, box, row):
        return tuple(box.db.execute("SELECT outcome, finished FROM turns WHERE id=?", (row["id"],)).fetchone())

    def test_plain_start_closes_turn_cut_by_sigkill_or_sighup(self):
        for how in (signal.SIGKILL, signal.SIGHUP):
            with self.subTest(how=how), Sandbox(FAKE_DELAY="0.2") as box, terminal(box, plain=True) as app:
                row = self.start_turn(app, "route one cut turn")
                app.stop(how)
                if how == signal.SIGKILL:
                    self.assertEqual(self.state(box, row), ("running", None))
                app.start()
                outcome, finished = self.state(box, row)
                self.assertEqual(outcome, "interrupted")
                self.assertGreaterEqual(finished, row["started"])
                if how == signal.SIGKILL:
                    app.wait_screen(STOPPED)
                # A hang-up: since WAITFIX plain mode leaves in order, as the full screen does. It files the
                # reply as stopped itself (and clears its bytes from the database's side files), so the next
                # start has nothing to recover and prints no notice.
                app.send("/resume " + row["native_id"][:8])
                app.wait_screen("resumed Codex")

    def test_plain_resume_leaves_live_owner_then_recovers_after_it_dies(self):
        with Sandbox(FAKE_DELAY="0.2") as box, terminal(box, plain=True) as owner:
            row = self.start_turn(owner, "route one owned turn")
            with terminal(box, plain=True) as reader:
                reader.send("/resume " + row["native_id"][:8])
                reader.wait_screen("resumed Codex")
                self.assertEqual(self.state(box, row), ("running", None))
                self.assertNotIn(STOPPED, reader.screen())
                owner.stop(signal.SIGKILL)
                reader.send("/resume " + row["native_id"][:8])
                reader.wait_screen(STOPPED)
                outcome, finished = self.state(box, row)
                self.assertEqual(outcome, "interrupted")
                self.assertGreaterEqual(finished, row["started"])
