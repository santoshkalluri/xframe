"""Small terminal regressions, using only stand-in agents and private data."""

import io
import json
import os
import re
import time
import unittest
from contextlib import redirect_stdout
from unittest.mock import patch

import test_tmux
from helpers import ROOT, Sandbox
from test_app import plain_screen, until
from test_step16 import run, send, settle

import history
import linemode
from workspace import Workspace


def readme():
    return (ROOT / "docs/GUIDE.md").read_text()


class HelpAndQueue(unittest.TestCase):
    def test_help_describes_replies_per_entry_and_full_replay(self):
        with Sandbox() as box:
            async def scenario(pilot, app):
                return app.help_text()[0].plain, app.shortcuts_text()[0].plain

            help_text, shortcuts = run(box, scenario)
        for source, words in (("README", readme()), ("/help", help_text), ("/shortcuts", shortcuts)):
            with self.subTest(source=source):
                words = " ".join(words.split())
                self.assertTrue("Each entry can run its own reply at the same time" in words,
                                "Missing the rule for simultaneous replies")
                self.assertTrue("its entry is busy" in words, "Missing the rule for when Enter waits")
                if source == "README":
                    self.assertIn("replays all its turns", words)
                    self.assertNotIn("40 turns", words)

    def test_plain_help_warns_at_4095_bytes_and_resume_counts_turns(self):
        with Sandbox() as box, redirect_stdout(io.StringIO()) as output:
            ws = Workspace(box.db, box.workspace)
            linemode.send(ws, "Saved words stay out of plain replay. [fake:bookquiet]")
            output.seek(0)
            output.truncate()
            with patch("builtins.input", side_effect=[
                    "/help" + "\u00a0" * 2045, "/sessions" + " " * 4085,
                    f"/resume {ws.session}", "/exit"]), patch("sys.stdin.isatty", return_value=True):
                linemode.run(box.db)
            plain = output.getvalue()
        shared = (
            "There is no waiting list or 20-message limit",
            "continues the chat without printing its old turns",
        )
        help_phrases = shared + (
            "The terminal editor supports long lines",
            "With bracketed paste, pasted lines form one draft",
            "Without bracketed paste, each Enter or pasted line break sends or runs one line",
            "Lines typed during a reply run in order when it ends",
            "Ctrl+C stops a reply and keeps entered lines",
        )
        for source, words, phrases in (("README", readme(), shared), ("plain /help", plain, help_phrases)):
            with self.subTest(source=source):
                words = " ".join(words.split())
                self.assertEqual([phrase for phrase in phrases if phrase not in words], [])
        with self.subTest(output="warning"):
            self.assertEqual(plain.count("Warning: this line may have been cut by the terminal."), 1)
        with self.subTest(output="resume"):
            self.assertRegex(plain, r"(?m)^  resumed .*1 saved turn\. The full screen shows it\.$")
            self.assertNotIn("Finished the generated reply.", plain)

    def test_queue_full_note_stays_out_of_saved_and_reopened_chat(self):
        with Sandbox() as box:
            gate = box.dir / "release"
            os.environ["FAKE_GATE"] = str(gate)
            notice = "20 messages are already waiting."

            async def scenario(pilot, app):
                await send(pilot, app, "Hold this reply [fake:gate]")
                await until(pilot, lambda: app.running and bool(box.turn_calls()))
                for index in range(21):
                    await app.route(f"Waiting message {index:02}", app.current)
                await until(pilot, lambda: notice in plain_screen(app))
                app.queue.clear()
                app.show_queue()
                gate.touch()
                await settle(pilot, app, 1)
                conversation = app.thread.id
                rows = history.conversation_turns(box.db, conversation)
                self.assertEqual(len(rows), 1)
                self.assertNotIn(notice, str(history.turn_events(box.db, rows[0]["id"])))
                await app.resume_conversation(conversation)
                await pilot.pause()
                return plain_screen(app)

            replay = run(box, scenario, size=(146, 32))
        self.assertIn("Hold this reply", replay)
        self.assertNotIn(notice, replay)


@unittest.skipUnless(test_tmux.TMUX, "tmux is not installed")
class RealTerminal(unittest.TestCase):
    terminal = test_tmux.RealTerminalTest
    tmux, screen, wait_for, keys = terminal.tmux, terminal.screen, terminal.wait_for, terminal.keys
    wait_window, window_keys, close_window = terminal.wait_window, terminal.window_keys, terminal.close_window

    def started(self, box):
        return self.terminal.started(self, box, "TERM=xterm-256color", size=(146, 32))

    def enter(self, text):
        self.keys("-l", text)
        self.keys("Enter")

    def turn(self, box, prompt, outcome="completed", timeout=15):
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            row = box.db.execute("SELECT * FROM turns WHERE outcome=? AND id IN "
                                 "(SELECT turn_id FROM turn_events WHERE kind='user' "
                                 "AND json_extract(payload, '$.text')=?)", (outcome, prompt)).fetchone()
            if row is not None:
                return row
            time.sleep(0.05)
        self.fail(f"Turn {prompt!r} never reached {outcome}:\n{self.screen()}")

    def test_evidence_marks_python_options_and_wrappers(self):
        runners = (
            "python -B -m unittest", "timeout 120 python -B -m unittest",
            "env X=1 python -B -m unittest", "nice python -B -m unittest",
            "time python -B -m unittest", "uv run python -B -m unittest",
            "poetry run python -B -m unittest", "python3.12 -X dev -W ignore -m unittest",
        )
        mentions = ("echo 'python -B -m unittest' > /dev/null", "printf '%s' 'python -B -m unittest' > /dev/null",
                    "python -c 'pass' -m unittest")
        with Sandbox(agents=("codex",)) as box, patch.dict(os.environ, TMUX_TMPDIR=str(box.dir)):
            os.environ["FAKE_BOOK_LITERAL"] = json.dumps([(cmd, str(box.workspace)) for cmd in (*runners, *mentions)])
            with self.started(box):
                self.wait_for("Claude Code and Codex. One window. One chat.")
                prompt = "Report these shell commands [fake:bookliteral]"
                self.enter(prompt)
                self.turn(box, prompt)
                self.wait_for(re.compile(r"(?s)Finished the generated reply\..*· ready +F2"))
                self.enter("/evidence")
                screen = self.wait_for(re.compile(r"(?m)^ *exit \d+ +.*" + re.escape(mentions[-1])))
        for command in (*runners, *mentions):
            with self.subTest(command=command):
                pattern = re.compile(r"^ *exit \d+ +(?:.* · )?" + re.escape(command) + r"$")
                lines = [line for line in screen.splitlines() if pattern.match(line.rstrip(" │"))]
                self.assertEqual(len(lines), 1, screen)
                self.assertEqual("names a test runner" in lines[0], command in runners)

    def test_native_visit_without_send_in_live_reopened_and_exit_text(self):
        with Sandbox(agents=("codex",)) as box, patch.dict(os.environ, TMUX_TMPDIR=str(box.dir)), self.started(box):
            self.wait_for("Claude Code and Codex. One window. One chat.")
            prompt = "Before the native visit [fake:bookquiet]"
            self.enter(prompt)
            self.turn(box, prompt)
            self.keys("C-t")
            self.wait_window("FAKE CODEX INTERACTIVE")
            self.close_window("q")
            live = self.wait_for("window closed")
            visit = box.db.execute("SELECT id FROM turns WHERE outcome='native'").fetchone()[0]
            self.assertIs(next(data["grew"] for kind, data in history.turn_events(box.db, visit)
                               if kind == "native"), False)
            self.enter("/new")
            self.wait_for("Claude Code and Codex. One window. One chat.")
            self.enter("/sessions")
            self.wait_for("saved chats")
            self.keys("Enter")
            self.wait_for("window closed")
            reopened = self.screen()
            self.enter("/exit")
            printed = self.wait_for("XFRAME-EXITED-0")
        for where, words in (("live", live), ("reopened", reopened), ("exit", printed)):
            with self.subTest(where=where):
                self.assertIn("nothing was sent", words.lower())

    def test_exit_prints_interleaved_turns_in_send_order(self):
        with Sandbox() as box, patch.dict(os.environ, TMUX_TMPDIR=str(box.dir)):
            gate = box.dir / "release"
            os.environ["FAKE_GATE"] = str(gate)
            with self.started(box):
                self.wait_for("Claude Code and Codex. One window. One chat.")
                prompts = [f"Order {index:02} [fake:{'gate' if index == 1 else 'bookquiet'}]"
                           for index in range(1, 5)]
                for index, prompt in enumerate(prompts):
                    if index:
                        target = "codex" if index % 2 else "claude"
                        self.keys("Tab")
                        deadline = time.monotonic() + 5
                        args = ("last_agent", target)
                        while not box.db.execute("SELECT 1 FROM settings WHERE key=? AND value=?", args).fetchone():
                            self.assertLess(time.monotonic(), deadline, self.screen())
                            time.sleep(0.05)
                    self.enter(prompt)
                    if index == 0:
                        self.assertEqual(self.turn(box, prompt, "running")["agent"], "claude")
                    else:
                        row = self.turn(box, prompt)
                        self.assertEqual(row["agent"], "codex" if index % 2 else "claude")
                    if index == 1:
                        gate.touch()
                        first = self.turn(box, prompts[0])
                        self.assertGreater(first["finished"], row["finished"])
                self.enter("/exit")
                self.wait_for("XFRAME-EXITED-0")
                printed = self.tmux("capture-pane", "-p", "-S", "-", "-t", "main:0").stdout
        self.assertEqual(re.findall(r"(?m)^> Order (\d\d)", printed), ["01", "02", "03", "04"])
