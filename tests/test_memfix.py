"""Rules and questions at the message, chat-open and hand-over boundaries."""
import asyncio
import json
import sqlite3
import time
import unittest

from threading import Thread

from helpers import Sandbox
from test_catchup import add_entry, literal, talk
from test_p5_send import last_prompt
from test_review import plain_source

import aware
import catchup
import chat_memory as memory
import fresh
import history
from workspace import Workspace


class MemoryFix(unittest.TestCase):
    def setUp(self):
        self.box = self.enterContext(Sandbox(awareness=True))
        self.db = self.box.db
        self.ws = plain_source(self.box, "Start the record. [fake:bookquiet]")
        self.chat = self.ws.thread.id

    def turn(self, owner, answer, outcome):
        log = history.TurnLog(self.db, self.ws.session, self.ws.agent)
        log.event("user", text=owner)
        log.event("text", text=answer)
        log.finish(0 if outcome == "completed" else 1, outcome)
        return log.turn_id

    def test_reader_does_not_fail_while_another_window_writes(self):
        # Found by tester round 13: three windows on one chat, and the screen stopped with
        # "database is locked" raised from the open-question row.
        old = sqlite3.connect(self.box.db_path)
        with old:
            stamp = time.time()
            turn = old.execute("INSERT INTO turns(native_id,agent,started,conversation) VALUES(?,?,?,?)",
                               (self.ws.session, "codex", stamp, self.chat)).lastrowid
            for seq, (kind, words) in enumerate((("user", "Always save the violet slip."), ("text", "Which slip?")), 1):
                old.execute("INSERT INTO turn_events(turn_id,seq,stamp,kind,payload) VALUES(?,?,?,?,?)",
                            (turn, seq, stamp, kind, json.dumps({"text": words})))
            old.execute("UPDATE turns SET finished=?,outcome='completed' WHERE id=?", (time.time(), turn))
        holder = sqlite3.connect(self.box.db_path, isolation_level=None)
        self.addCleanup(holder.close)
        self.addCleanup(old.close)
        wait = self.db.execute("PRAGMA busy_timeout").fetchone()[0]
        self.db.execute("PRAGMA busy_timeout=20")
        self.addCleanup(lambda: self.db.execute(f"PRAGMA busy_timeout={wait}"))
        holder.execute("BEGIN IMMEDIATE")
        self.assertNotIn("Which slip?", " ".join(memory.question_lines(self.db, self.chat)))
        memory.block(self.db, self.chat)
        holder.execute("ROLLBACK")
        self.assertIn("open question from Codex: Which slip?", memory.question_lines(self.db, self.chat))
        self.assertIn("Always save the violet slip.", memory.command(self.db, self.chat, ""))

    def test_reused_compaction(self):
        rule = "Keep the folding table."
        memory.command(self.db, self.chat, "add " + rule)
        for _ in range(3):
            talk(self.ws, "Compact now [fake:compactauto]")
            turn = talk(self.ws, "Continue [fake:bookquiet]")
            self.assertIn(rule, last_prompt(self.box, "codex"))
            self.assertIn("kept: 1", aware.saved_row(next(history.user_messages(self.db, turn))[1]))
            talk(self.ws, "Continue again [fake:bookquiet]")
            self.assertNotIn(rule, last_prompt(self.box, "codex"))

    def test_empty_delivery_row(self):
        other = add_entry(self.box, self.ws, "claude")
        turn = talk(other, "Read the record. [fake:bookquiet]")
        row = aware.saved_row(next(history.user_messages(self.db, turn))[1])
        self.assertIn("what Codex did", row)
        self.assertNotIn("kept:", row)
        self.assertNotIn("kept:", aware.saved_row({"memory_kept": 0, "aware_row": "with what Codex did"}))

    def test_rule_range(self):
        for i in range(40):
            memory.command(self.db, self.chat, f"add Keep slip {i+1} in its box.")
        block = memory.block(self.db, self.chat)
        self.assertLessEqual(len(block.text), 768)
        self.assertIn("Keep slip 40 in its box.", block.text)
        self.assertEqual(block.text.splitlines()[-1],
                         f"rules 1 to {40-block.kept} are kept too: xframe find rule:N reads one")

    def test_live_legacy_writer(self):
        other = add_entry(self.box, self.ws, "claude")
        def old_turn(owner, reply):
            old = sqlite3.connect(self.box.db_path)
            try:
                with old:
                    stamp = time.time()
                    turn = old.execute("INSERT INTO turns(native_id,agent,started,conversation) VALUES(?,?,?,?)",
                                       (self.ws.session, "codex", stamp, self.chat)).lastrowid
                    for seq, (kind, words) in enumerate((("user", owner), ("text", reply)), 1):
                        old.execute("INSERT INTO turn_events(turn_id,seq,stamp,kind,payload) VALUES(?,?,?,?,?)",
                                    (turn, seq, stamp, kind, json.dumps({"text": words})))
                    old.execute("UPDATE turns SET finished=?,outcome='completed' WHERE id=?", (time.time(), turn))
            finally:
                old.close()

        old_turn("Always save the violet slip.", "Which violet slip?")
        reopened = Workspace(self.db, self.box.workspace)
        reopened.resume(self.ws.session)
        self.assertIn("Always save the violet slip.", memory.command(self.db, self.chat, ""))
        self.assertIn("open question from Codex: Which violet slip?", memory.question_lines(self.db, self.chat))
        writer = Thread(target=old_turn, args=("Never crease the gold slip.", "Which gold slip?"))
        writer.start()
        log = history.TurnLog(self.db, other.session, other.agent)
        log.event("user", text="Always keep the blue slip.")
        log.finish(0, "completed")
        writer.join()
        async def simultaneous():
            return await asyncio.gather(*(read(self.db, self.chat, other.session, other.name)
                                          for read in (catchup.read, fresh.read)))
        for pack in asyncio.run(simultaneous()):
            self.assertIn("Which gold slip?", pack.memory.text)
            self.assertIn("Never crease the gold slip.", pack.memory.text)
        listing = memory.command(self.db, self.chat, "")
        for rule in ("Never crease", "Always keep the blue slip.", "Always save the violet slip."):
            self.assertEqual(listing.count(rule), 1)

        # Upgrade an existing memory database after the old build wrote a later turn.
        with self.db:
            for table in ("turn_events", "turns"):
                self.db.execute(f"DROP TRIGGER memory_after_{table}")
            self.db.execute("DROP TABLE memory_changes")
            self.db.execute("DROP TABLE memory_cursor")
        old_turn("Never stain the silver slip.", "Which silver slip?")
        memory.initialize(self.db)
        listing = memory.command(self.db, self.chat, "")
        for colour in ("violet", "gold", "blue", "silver"):
            self.assertEqual(listing.count(colour), 1)
        self.assertIn("Which silver slip?", memory.block(self.db, self.chat).text)

    def test_check_before_later_edit(self):
        (self.box.workspace / "test_slip.py").write_text("import unittest\nclass Slip(unittest.TestCase):\n    def test_slip(self): pass\n")
        other = add_entry(self.box, self.ws, "claude")
        literal(self.box, self.ws, "python3 -m unittest test_slip")
        args = (self.db, self.chat, other.session, other.name)
        mark = "ended before the last change xframe saw"
        self.assertNotIn(mark, asyncio.run(fresh.read(*args)).text)
        literal(self.box, self.ws, "printf 'changed' > test_slip.py")
        for text in (asyncio.run(catchup.read(*args)).text, asyncio.run(fresh.read(*args)).text,
                     aware.prepare(*args).block):
            self.assertIn("exit 0", text)
            self.assertIn(mark, text)

    def test_question_overflow(self):
        turns = [self.turn(f"Where is slip {n}?", "", "failed") for n in range(6)]
        long = "Which " + "amber slip " * 100 + "is missing?"
        last = self.turn(long, "", "failed")
        lines = memory.question_lines(self.db, self.chat)
        self.assertTrue(lines[0].endswith(f"xframe find --turn {last}"))
        self.assertIn("Where is slip 5?", lines[1])
        self.assertIn("Where is slip 4?", lines[2])
        for text in (lines[-1], memory.block(self.db, self.chat).text):
            self.assertIn("4 more open questions", text)
            self.assertIn("xframe find --turn N", text)
            self.assertIn(str(turns[3]), text)
        self.assertLessEqual(len(memory.block(self.db, self.chat).text), 768)

    def test_owner_marks_answered(self):
        for result in ("failed", "interrupted"):
            turn = self.turn("Where is the fuse?", "", result)
            self.assertIn("Where is the fuse?", memory.block(self.db, self.chat).text)
            memory.command(self.db, self.chat, f"answered {turn}")
            self.assertNotIn("Where is the fuse?", memory.block(self.db, self.chat).text)
            # Without the command it clears by itself once the same agent finishes a later reply.
            self.turn("Where is the fuse?", "", result)
            self.assertIn("Where is the fuse?", memory.block(self.db, self.chat).text)
            self.turn("Describe a chair.", "Wooden.", "completed")
            self.assertNotIn("Where is the fuse?", memory.block(self.db, self.chat).text)

    def test_trailing_question_sentences(self):
        self.turn("Read the report.", "All tests pass. The report is correct. Shall I file it? Which box?", "completed")
        self.assertEqual(memory.question_lines(self.db, self.chat),
                         ["open question from Codex: Shall I file it? Which box?"])

class TesterRound13(unittest.TestCase):
    """Found by a cold tester on the merged build."""

    def test_closing_question_in_bold_is_kept(self):
        self.assertEqual(memory.question("The report is correct.\n\n**Shall I file it? Which box?**"),
                         "Shall I file it? Which box?")
        self.assertEqual(memory.question("Done. *Ready to merge?*"), "Ready to merge?")
        self.assertEqual(memory.question("Use **bold** here."), "")
        self.assertEqual(memory.question("Look at `a*b?`"), "")

    def test_a_pass_without_exit_code_is_marked_older_than_a_later_edit(self):
        # Claude Code reports no exit code; its state "ok" is the pass.
        turn = {"id": 1, "started": 100, "finished": 110}
        for row in ({"check": True, "exit_code": None, "state": "ok", "end": 105},
                    {"check": True, "exit_code": 0, "state": "ok", "end": 105}):
            catchup.mark_earlier_checks([row], turn, [(2, 200)])
            self.assertTrue(row.get("ended_before_change"))
        for row in ({"check": True, "exit_code": None, "state": "error", "end": 105},
                    {"check": True, "exit_code": None, "state": "ok", "end": 105, "foreground": False},
                    {"check": False, "exit_code": None, "state": "ok", "end": 105}):
            catchup.mark_earlier_checks([row], turn, [(2, 200)])
            self.assertFalse(row.get("ended_before_change"))
