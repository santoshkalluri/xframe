"""Waiting chat navigation, draft timing and deleted bytes, through a private terminal."""
import json
import os
from pathlib import Path
import secrets
import signal
import sqlite3
import time
import unittest
from unittest.mock import patch

from helpers import Sandbox
from test_inject3 import finished
from test_route1 import Terminal, received, terminal

BANNER = "waiting when xframe closed"


def capture(name, screen):
    if folder := os.getenv("WAITFIX_CAPTURES"):
        (Path(folder) / name).write_text(screen)


def visible(app, words):
    return app.wait(lambda: screen if words in (screen := app.screen()) else None, words, timeout=6)


def queue(app, words):
    app.send("waiting origin [fake:hang]")
    received(app, "waiting origin")
    app.send(words)
    visible(app, "waiting  ")
    app.stop(signal.SIGTERM)


def scan(box, secret):
    result = {}
    for suffix in ("", "-wal", "-shm"):
        path = Path(str(box.db_path) + suffix)
        result[suffix or "main"] = path.read_bytes().count(secret.encode()) if path.exists() else None
    return result


class WaitFix(unittest.TestCase):
    def test_leave_and_reopen_waiting_chat(self):
        for plain in (False, True):
            mode = "plain" if plain else "full"
            with self.subTest(mode=mode), Sandbox() as box, terminal(box) as app:
                finished(app, "other saved chat")
                other_id = box.db.execute("SELECT native_id FROM agent_sessions").fetchone()[0][:8]
                app.send("/new")
                visible(app, "new chat · ready")
                queue(app, "leave this here")
                app.plain = plain
                app.start(ready=BANNER)
                own_id = box.db.execute("SELECT native_id FROM agent_sessions WHERE native_id NOT LIKE ?",
                                        (other_id + "%",)).fetchone()[0][:8]
                for command, result in (("/constraints", "No rules kept"), ("/metrics", "Tool calls / failed"),
                                        ("/evidence", "Reply ")):
                    app.send(command)
                    visible(app, result)
                app.send("/sessions")
                screen = visible(app, other_id if plain else "saved chats")
                capture(mode + "-sessions.txt", screen)
                if plain:
                    app.send("/resume " + other_id)
                    visible(app, "resumed Claude Code: other saved chat")
                else:
                    app.type("other saved chat")
                    app.keys("Enter")
                    visible(app, "other saved chat · ready")
                other = Terminal(box, box.dir / "second.sock", plain)
                try:
                    other.start(ready=BANNER)
                    capture(mode + "-other-window.txt", visible(other, "leave this here"))
                    other.stop(signal.SIGTERM)
                finally:
                    other.close()
                if plain:
                    app.send("/resume " + own_id)
                    visible(app, "resumed Claude Code: waiting origin")
                else:
                    app.send("/resume")
                    visible(app, "saved chats")
                    app.type("waiting origin")
                    app.keys("Enter")
                    visible(app, BANNER)
                capture(mode + "-back.txt", visible(app, "leave this here"))
                app.send("/new")
                visible(app, "new chat with" if plain else "new chat · ready")
                self.assertEqual(box.db.execute("SELECT count(*) FROM waiting_messages").fetchone()[0], 1)
                self.assertFalse(any(c["argv"][-1] == "leave this here" for c in box.turn_calls()))

    def test_plain_prompt_survives_close(self):
        for how, reopen_plain in ((signal.SIGKILL, True), (signal.SIGTERM, False),
                                  (signal.SIGHUP, True), ("window", False)):
            with self.subTest(close=how), Sandbox() as box, terminal(box, plain=True) as app:
                box.db.executescript("""
                    CREATE TABLE draft_writes (id INTEGER);
                    CREATE TRIGGER count_add AFTER INSERT ON settings WHEN NEW.key LIKE 'draft:%'
                    BEGIN INSERT INTO draft_writes VALUES (1); END;
                    CREATE TRIGGER count_edit AFTER UPDATE ON settings WHEN NEW.key LIKE 'draft:%'
                    BEGIN INSERT INTO draft_writes VALUES (1); END;
                """)
                words = "my unsent plain line"
                for char in words:
                    app.type(char)
                    time.sleep(.035)
                visible(app, "> " + words)
                if how == signal.SIGKILL:
                    # Continuous typing must reach disk even before the first pause.
                    self.assertIsNotNone(box.db.execute(
                        "SELECT 1 FROM settings WHERE key LIKE 'draft:folder:%'").fetchone())
                    time.sleep(.45)
                app.stop(how)
                writes = box.db.execute("SELECT count(*) FROM draft_writes").fetchone()[0]
                self.assertGreater(writes, 0)
                self.assertLess(writes, len(words) // 2)
                app.plain = reopen_plain
                app.start(ready=words)
                mode = "plain" if reopen_plain else "full"
                capture(mode + "-restored-draft.txt", visible(app, words))
                self.assertFalse(box.turn_calls())
                app.keys("Enter")
                received(app, words)

    def test_delivered_bytes_after_close(self):
        for plain in (False, True):
            for how in ("quit", signal.SIGTERM, signal.SIGHUP, signal.SIGKILL):
                mode = "plain" if plain else "full"
                close = how if isinstance(how, str) else how.name
                with self.subTest(mode=mode, close=close), Sandbox() as box, terminal(box) as app:
                    secret = "generated_" + secrets.token_hex(18)
                    words = "delivery API_KEY=" + secret
                    queue(app, words)
                    box.db.execute("PRAGMA wal_checkpoint(TRUNCATE)").fetchone()
                    self.assertGreater(scan(box, secret)["main"], 0)
                    app.plain = plain
                    app.start(ready=BANNER)
                    if how in ("quit", signal.SIGKILL):
                        app.keys("Escape")
                        visible(app, secret)
                    app.keys("Enter")
                    received(app, words)
                    app.wait(lambda: box.db.execute("SELECT outcome FROM turns ORDER BY id DESC LIMIT 1"
                                                    ).fetchone()[0] == "completed", "reply finished")
                    self.assertFalse(box.db.execute("SELECT id FROM waiting_messages").fetchone())
                    capture(mode + "-delivered.txt", app.screen())
                    if how == "quit":
                        app.send("/quit")
                        app.wait(lambda: app.tmux("display-message", "-p", "#{pane_dead}").stdout.strip() == "1",
                                 "normal exit")
                    else:
                        app.stop(how)
                    counts = scan(box, secret)
                    capture(mode + "-" + close + ".json", json.dumps(counts) + "\n")
                    self.assertFalse(any(counts.values()), counts)

    def test_plain_finishes_write_after_brief_lock(self):
        import history
        from test_review import line_mode

        finish = history.TurnLog.finish
        with Sandbox() as box:
            def briefly_locked(log, *args, **kwargs):
                with sqlite3.connect(box.db_path) as writer:
                    writer.execute("BEGIN IMMEDIATE")
                    finish(log, *args, **kwargs)
                    self.assertTrue(log.pending)

            with patch.object(history.TurnLog, "finish", briefly_locked):
                line_mode(box, "record this delivered reply")
            self.assertEqual(box.db.execute("SELECT outcome FROM turns").fetchone()[0], "completed")

    def test_next_draft_delete_retries_busy_checkpoint(self):
        with Sandbox() as box, terminal(box, plain=True) as app:
            secret = "generated_" + secrets.token_hex(18)
            app.type("API_KEY=" + secret)
            app.wait(lambda: any(scan(box, secret).values()), "saved exact draft", timeout=2)
            with sqlite3.connect(box.db_path) as reader:
                reader.execute("BEGIN")
                reader.execute("SELECT original FROM draft_originals").fetchall()
                app.keys("C-u", "Enter")
                app.wait(lambda: not box.db.execute("SELECT slot FROM draft_originals").fetchone(), "cleared draft")
                self.assertTrue(any(scan(box, secret).values()))
            app.type("second edit")
            app.wait(lambda: box.db.execute("SELECT 1 FROM settings WHERE key LIKE 'draft:%'").fetchone(),
                     "second saved draft")
            app.keys("C-u")
            app.wait(lambda: not any(scan(box, secret).values()), "deleted bytes removed", timeout=2)

    def test_restart_retries_checkpoint_after_reader(self):
        with Sandbox() as box, terminal(box) as app:
            secret = "generated_" + secrets.token_hex(18)
            words = "delivery API_KEY=" + secret
            queue(app, words)
            app.start(ready=BANNER)
            with sqlite3.connect(box.db_path) as reader:
                reader.execute("BEGIN")
                reader.execute("SELECT message FROM waiting_messages").fetchall()
                app.keys("Enter")
                received(app, words)
                app.wait(lambda: not box.db.execute("SELECT id FROM waiting_messages").fetchone(), "receipt")
                app.stop(signal.SIGKILL)
                self.assertTrue(any(scan(box, secret).values()))
            app.start()
            app.wait(lambda: not any(scan(box, secret).values()), "stale frames truncated", timeout=3)
