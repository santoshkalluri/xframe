"""S4, the class: hostile bytes from every input source, through the real app in a real pty.

The terminal's raw input is recorded byte for byte. Each source carries its own visible
marker next to the same hostile payload (CSI, OSC 52 clipboard, OSC 2 title, OSC 8 link,
DCS, C1 bytes, a bidi override). The test checks for the markers the app displays and
requires the invalid effort setting and all hostile sequences to stay off the terminal.

Sources: workspace (cwd) name, file names listed by /trust, session title, task objective,
task note, model name (stored setting and stream report), effort, usage window and plan
(stored rows written raw, bypassing the storage cleaning, as an old database would hold
them; and a window name from the stream), agent version string, agent stderr, tool name,
tool input, tool output, reply text streamed one character per delta, history replay of
raw stored events, the exit printout, and line mode.
"""

import fcntl
import json
import os
import re
import pty
import select
import sqlite3
import struct
import subprocess
import termios
import time
import unittest
import uuid

from helpers import ROOT, Sandbox

PAYLOAD = ("\x1b]52;c;UFdORUQ=\x07\x1b]2;PWNED-TITLE\x1b\\\x1b]8;;http://evil.example\x1b\\L\x1b]8;;\x1b\\"
           "\x1bP1$qPWNED\x1b\\\x9b31m\x9d0;C1\x9c‮RTL")
NAME_PAYLOAD = PAYLOAD.replace("http://evil.example", "evil.example")      # no "/" in a file name
FORBIDDEN = {
    "OSC 52 clipboard": b"\x1b]52;",
    "OSC 2 title": b"\x1b]2;PWNED",
    "OSC 8 hostile link": b"evil.example\x1b\\",
    "DCS": b"\x1bP1$q",
    "C1 CSI": "\x9b".encode(),
    "C1 OSC": "\x9d".encode(),
    "C1 ST": "\x9c".encode(),
    "bidi override": "‮".encode(),
}


class Pty:
    def __init__(self, argv, cwd, env, size=(150, 50)):
        self.master, slave = pty.openpty()
        fcntl.ioctl(slave, termios.TIOCSWINSZ, struct.pack("HHHH", size[1], size[0], 0, 0))
        self.process = subprocess.Popen(argv, cwd=cwd, env=env, stdin=slave, stdout=slave, stderr=slave,
                                        start_new_session=True, close_fds=True)
        os.close(slave)
        self.data = bytearray()

    def pump(self, seconds):
        deadline = time.monotonic() + seconds
        while time.monotonic() < deadline:
            ready, _, _ = select.select([self.master], [], [], 0.05)
            if ready:
                try:
                    chunk = os.read(self.master, 65536)
                except OSError:
                    return
                if not chunk:
                    return
                self.data += chunk

    def wait_for(self, marker, seconds=15):
        """The marker as the screen shows it: also when each letter has its own colour (the
        subtitle under the logo is the logo's rainbow, one colour per letter)."""
        deadline = time.monotonic() + seconds
        while time.monotonic() < deadline:
            if marker.encode() in self.data or marker.encode() in re.sub(rb"\x1b\[[0-9;:?]*[@-~]", b"",
                                                                          bytes(self.data)):
                return True
            self.pump(0.1)
        return False

    def type(self, text, enter=True):
        os.write(self.master, text.encode() + (b"\r" if enter else b""))
        self.pump(0.3)

    def close(self):
        try:
            self.process.wait(timeout=10)
        except subprocess.TimeoutExpired:
            self.process.kill()
        self.pump(0.5)
        os.close(self.master)


def seed(box, workspace):
    """A database with hostile strings written raw (as an old or tampered database holds them)."""
    import history
    import sessions
    import tasks
    import usage
    db = sqlite3.connect(box.db_path)
    for module in (sessions, history, tasks, usage):
        module.initialize(db)
    now = time.time()
    session = str(uuid.uuid4())
    path = str(workspace.resolve())
    db.execute("INSERT INTO agent_sessions(native_id, agent, workspace, title, task_id, updated, last_exit, "
               "conversation) VALUES (?, ?, ?, ?, NULL, ?, NULL, ?)",
               (session, "claude", path, "SRC-TITLE" + PAYLOAD, now - 60, session))
    task = db.execute("INSERT INTO tasks(objective, workspace, agent) VALUES (?, ?, ?)",
                      ("SRC-TASK" + PAYLOAD, path, "claude")).lastrowid
    db.execute("INSERT INTO task_events(task_id, stamp, message) VALUES (?, ?, ?)",
               (task, "2026-11-24T00:00:00", "SRC-NOTE" + PAYLOAD))
    db.execute("INSERT INTO settings(key, value) VALUES ('model:claude', ?)", ("SRC-MODEL" + PAYLOAD,))
    db.execute("INSERT INTO settings(key, value) VALUES ('effort:codex', ?)", ("SRC-EFFORT" + PAYLOAD,))
    db.execute("INSERT INTO usage(agent, window, percent, resets_at, status, plan, observed, source) "
               "VALUES ('codex', ?, 85, NULL, NULL, ?, ?, 'stream')",   # shown: other limits from 80%
               ("SRC-WINDOW" + PAYLOAD, "SRC-PLAN" + PAYLOAD, now))
    turn = db.execute("INSERT INTO turns(native_id, agent, task_id, started, finished, exit_code, outcome) "
                      "VALUES (?, 'claude', NULL, ?, ?, 0, 'completed')", (session, now - 50, now - 49)).lastrowid
    for seq, (kind, payload) in enumerate([("user", {"text": "SRC-REPLAYQ" + PAYLOAD}),
                                           ("text", {"text": "SRC-REPLAY" + PAYLOAD})]):
        db.execute("INSERT INTO turn_events(turn_id, seq, stamp, kind, payload) VALUES (?, ?, ?, ?, ?)",
                   (turn, seq, now, kind, json.dumps(payload)))
    db.commit()
    db.close()
    return session


def trust_both(box, workspace):
    """What the owner does in each agent's own terminal: its own record now trusts the folder."""
    (box.claude_home / ".claude.json").write_text(json.dumps(
        {"projects": {str(workspace.resolve()): {"hasTrustDialogAccepted": True}}}))
    (box.codex_home / "config.toml").write_text(f'[projects."{workspace.resolve()}"]\ntrust_level = "trusted"\n')


class HostileBytesNeverReachTheTerminal(unittest.TestCase):
    def check(self, data, markers):
        for name, sequence in FORBIDDEN.items():
            at = bytes(data).find(sequence)
            self.assertEqual(at, -1, f"{name} reached the terminal: {bytes(data)[max(0, at - 60):at + 40]!r}")
        missing = [m for m in markers if m.encode() not in data]
        self.assertEqual(missing, [], "these sources were not shown at all, so they were not tested")

    def test_full_screen_app(self):
        with Sandbox(trusted=False, FAKE_CLAUDE_VERSION="SRC-VERSION" + NAME_PAYLOAD) as box:
            workspace = box.dir / ("SRC-CWD" + NAME_PAYLOAD)
            workspace.mkdir()
            (workspace / ".claude" / "commands").mkdir(parents=True)
            (workspace / ".claude" / "commands" / ("SRC-FILE" + NAME_PAYLOAD)).write_text("x")
            seed(box, workspace)
            trust_both(box, workspace)                   # the agents' own records trust it (step 27)
            env = {**os.environ, "TERM": "xterm-256color", "XFRAME_NO_ANIMATION": "1", "LANG": "C.UTF-8"}
            term = Pty([str(ROOT / "xframe"), "--db", str(box.db_path)], workspace, env)
            try:
                self.assertTrue(term.wait_for("SRC-CWD"), bytes(term.data[-2000:]))
                term.wait_for("SRC-VERSION")
                # /trust shows what the folder carries (the hostile file name too); it asks nothing.
                term.type("/trust")
                term.wait_for("SRC-FILE")
                term.wait_for("nothing was changed")
                term.type("/sessions")
                term.wait_for("SRC-TITLE")
                term.type("SRC-TITLE", enter=True)       # resume it: the history replays
                term.wait_for("SRC-REPLAY")
                term.type("go [fake:hostile]")
                term.wait_for("SRC-TOOLOUT", 20)
                term.wait_for(" end", 20)
                term.type("boom [fake:hostileerr]")
                term.wait_for("SRC-STDERR", 20)
                for command, marker in (("/usage", "SRC-WINDOW"), ("/help", "environment"),
                                        ("/tasks", "SRC-TASK")):
                    term.type(command)
                    term.wait_for(marker)
                term.type("\x1b[B", enter=True)          # the task (after "+ new task"): its timeline
                term.wait_for("SRC-NOTE")
                term.type("\x1b", enter=False)
                term.type("/codex")
                self.assertTrue(term.wait_for("Message Codex"), bytes(term.data[-2000:]))
                term.type("/exit")
            finally:
                term.close()
            # The exit printout came after the screen was gone: it must be clean too.
            self.assertIn(b"Back to these chats", term.data)
            self.assertNotIn(b"SRC-EFFORT", term.data)
            self.check(term.data, ["SRC-CWD", "SRC-FILE", "SRC-VERSION", "SRC-TITLE", "SRC-TASK", "SRC-NOTE",
                                   "SRC-MODEL", "SRC-WINDOW", "SRC-PLAN", "SRC-STDERR",
                                   "SRC-TOOLNAME", "SRC-TOOLIN", "SRC-TOOLOUT", "SRC-REPLY", "SRC-REPLAY",
                                   "SRC-STREAMWINDOW"])

    def test_line_mode(self):
        with Sandbox(trusted=False) as box:
            workspace = box.dir / ("SRC-CWD" + NAME_PAYLOAD)
            workspace.mkdir()
            seed(box, workspace)
            trust_both(box, workspace)                   # the agents' own records trust it (step 27)
            env = {**os.environ, "TERM": "dumb", "LANG": "C.UTF-8"}
            term = Pty([str(ROOT / "xframe"), "--db", str(box.db_path)], workspace, env)
            try:
                term.wait_for("> ")
                term.type("/sessions")
                term.wait_for("SRC-TITLE")
                term.type("/trust")
                term.wait_for("nothing was changed")
                term.type("go [fake:hostile]")
                term.wait_for(" end", 20)
                term.type("/exit")
            finally:
                term.close()
            self.check(term.data, ["SRC-CWD", "SRC-TITLE", "SRC-TOOLNAME", "SRC-REPLY"])


if __name__ == "__main__":
    unittest.main()
