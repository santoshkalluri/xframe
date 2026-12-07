"""Truthful awareness and readable shell lookup from saved turns."""

import subprocess
import unittest

from helpers import ROOT, Sandbox
import aware
import history
import sessions
from workspace import Workspace


class AwarenessRecord(unittest.TestCase):
    def setUp(self):
        self.box = self.enterContext(Sandbox(awareness=True))
        self.db = self.box.db
        Workspace(self.db, self.box.workspace)
        self.conversation = "generated-awareness"
        self.source = self.entry("codex")
        self.reader = self.entry("claude")

    def entry(self, agent, model=None):
        return sessions.create_session(self.db, agent, str(self.box.workspace), "Generated awareness",
                                       conversation=self.conversation, model=model)

    def turn(self, owner="Generated owner", *, files=(), commands=(), notes=(), model=None,
             book=True, outcome="completed", exit_code=0, exit_event=False):
        log = history.TurnLog(self.db, self.source, "codex")
        log.event("user", text=owner)
        log.event("text", text="Generated reply.")
        if model:
            log.model(model)
        if book:
            log.event("chat_evidence", files=[{"kind": "added", "path": path} for path in files],
                      commands=list(commands), notes=list(notes))
        if exit_event:
            log.event("exit", code=exit_code, interrupted=outcome == "interrupted")
        log.finish(exit_code, outcome, immediate=True)
        return log

    def record(self):
        return aware.prepare(self.db, self.conversation, self.reader, "Claude Code")

    def lookup(self, *args, cwd=None):
        return subprocess.run([str(ROOT / "xframe"), "--db", str(self.box.db_path), "find", *args],
                              cwd=cwd or self.box.workspace, text=True, capture_output=True, timeout=5)

    def test_last_check_started_matches_its_own_status(self):
        earlier = {"command": "python -m unittest test_earlier", "check": True,
                   "start": 1, "end": 5, "exit_code": 0}
        latest = {"command": "python -m unittest test_latest", "check": True, "start": 2}
        for status, fields, outcome, exit_event in (
                ("stopped", {"state": "running"}, "interrupted", True),
                ("did not finish", {"state": "running"}, "interrupted", False),
                ("exit 7", {"end": 3, "exit_code": 7}, "completed", True),
                ("exit 0", {"end": 3, "exit_code": 0}, "completed", True)):
            with self.subTest(status=status):
                log = self.turn(commands=[{**latest, **fields}, earlier], outcome=outcome,
                                exit_code=0 if exit_event else None, exit_event=exit_event)
                line = next(line for line in self.record().block.splitlines()
                            if line.startswith(f"turn {log.turn_id} ·"))
                self.assertIn(f"last check “python -m unittest test_latest” ({status})", line)

    def test_unrecorded_files_and_commands_are_not_zero(self):
        self.turn(book=False, outcome="interrupted", exit_code=None)
        record = self.record()
        self.assertIn("file changes not recorded · commands not recorded", record.block)
        self.assertIn("1 turn · files not recorded · commands not recorded", record.row)

    def test_recovered_commands_count_with_no_file_book(self):
        log = history.TurnLog(self.db, self.source, "codex")
        log.event("user", text="Edit before close")
        for index, command in enumerate(("printf changed", "exit 7", "sleep 30")):
            log.event("tool_start", id=str(index), name="Shell", shell=command)
            if index < 2:
                log.event("tool_end", id=str(index), name="Shell", exit_code=7 if index else 0)
        log.finish(None, "interrupted", immediate=True)
        record = self.record()
        self.assertIn("file changes not recorded · 3 commands, 1 failed", record.block)
        self.assertIn("1 turn · files not recorded · 3 commands, 1 failed", record.row)

    def test_mixed_recorded_and_missing_evidence(self):
        self.turn(book=False, outcome="interrupted", exit_code=None)
        self.turn()
        self.assertIn("0 files recorded, some not recorded", self.record().row)
        self.assertIn("0 commands recorded, some not recorded", self.record().row)
        self.turn(files=["apple.txt"], commands=[{"command": "pwd", "exit_code": 0}])
        record = self.record()
        self.assertIn("1 file recorded, some not recorded", record.row)
        self.assertIn("1 command recorded, some not recorded", record.row)
        self.assertIn("“apple.txt”", record.block)

    def test_overlapping_work_is_qualified_in_item_and_row(self):
        self.turn(files=["note.txt"], notes=[history.OVERLAP_NOTE])
        record = self.record()
        self.assertIn("files may be the other agent's: both worked at once", record.block)
        self.assertIn("1 file (overlap)", record.row)

    def test_saved_reply_model_wins_after_entry_model_changes(self):
        self.entry("codex", "gpt-6.2-astra")
        self.turn(model="gpt-6.2-sol · high")
        sessions.set_entry(self.db, self.source, model="orchard-model")
        record = self.record()
        self.assertIn("“Codex gpt-6.2-sol”", record.block)
        self.assertIn("with what Codex gpt-6.2-sol did since:", record.row)
        self.assertNotIn("orchard-model", record.block)

    def test_one_long_name_fits_the_whole_block(self):
        path = "src/" + "x" * 170 + ".py"
        self.turn(files=[path])
        self.assertIn(f"“{path}”", self.record().block)

    def test_three_names_that_fit_are_all_listed(self):
        paths = ["apricot-" + "a" * 90 + ".txt", "berry-" + "b" * 38 + ".txt", "cherry.txt"]
        self.turn(files=paths)
        block = self.record().block
        for path in paths:
            self.assertIn(f"“{path}”", block)
        self.assertNotIn(" more)", block)
        self.assertLessEqual(len(block), 1200)

    def test_forty_names_fit_until_the_block_is_full(self):
        paths = [f"fruit-{index:02d}-" + "a" * 20 + ".txt" for index in range(40)]
        self.turn(files=paths)
        block = self.record().block
        shown = [path for path in paths if f"“{path}”" in block]
        self.assertIn(paths[20], shown)
        self.assertIn(f"+{40 - len(shown)} more", block)
        self.assertLessEqual(len(block), 1200)
        self.assertGreater(len(block) + len(f', “{paths[-1]}”'), 1200)

    def test_long_paths_and_many_turns_give_names_room_newest_first(self):
        for _ in range(16):
            self.turn("older owner " * 12, files=["older-" + "o" * 180 + ".txt"])
        newest = self.turn("newest owner", files=["newest-" + "n" * 170 + ".txt",
                                                 "deep/" * 300 + "too-long.txt", "short.txt"])
        record = self.record()
        self.assertIn(f"turn {newest.turn_id} ·", record.block)
        self.assertIn("“newest-" + "n" * 170 + ".txt”", record.block)
        self.assertIn("“short.txt”", record.block)
        self.assertNotIn("too-long.txt", record.block)
        self.assertIn("older turns left out", record.block)
        self.assertGreater(len(record.ids), 1)
        self.assertEqual(list(record.ids), sorted(record.ids, reverse=True))
        self.assertLessEqual(len(record.block), 1200)

    def test_damage_to_reply_is_skipped_and_reported_once(self):
        log = self.turn(files=["surviving.txt"], commands=[{"command": "exit 7", "exit_code": 7}])
        with self.db:
            self.db.execute("UPDATE turn_events SET payload='null' WHERE turn_id=? AND kind='text'", (log.turn_id,))
        log.event("text", text="A separate saved reply.")
        result = self.lookup("--turn", str(log.turn_id))
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stderr, "")
        for text in ("Generated owner", "A separate saved reply.", "surviving.txt", "exit 7"):
            self.assertIn(text, result.stdout)
        self.assertEqual(result.stdout.count("Part of this turn could not be read."), 1)

    def test_multiple_damaged_events_keep_readable_command_and_reply(self):
        log = self.turn(book=False)
        log.event("tool_start", id="good", name="Shell", shell="exit 7")
        log.event("tool_end", id="good", name="Shell", exit_code=7)
        log.event("tool_start", id="bad", name="Shell", shell="bad command")
        with self.db:
            self.db.execute("UPDATE turn_events SET payload='{' WHERE turn_id=? AND seq=?",
                            (log.turn_id, log.seq))
            self.db.execute("UPDATE turn_events SET payload='null' WHERE turn_id=? AND kind='user'", (log.turn_id,))
        log.event("text", text="Damaged reply bytes.")
        with self.db:
            self.db.execute("UPDATE turn_events SET payload=CAST(X'FF' AS TEXT) WHERE turn_id=? AND seq=?",
                            (log.turn_id, log.seq))
        result = self.lookup("--turn", str(log.turn_id))
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stdout.count("Part of this turn could not be read."), 1)
        self.assertIn("Generated reply.", result.stdout)
        self.assertIn("“exit 7” · exit 7", result.stdout)

    def test_turn_outside_folder_is_a_one_line_failure(self):
        log = self.turn()
        outside = self.box.dir / "outside"
        outside.mkdir()
        result = self.lookup("--turn", str(log.turn_id), cwd=outside)
        self.assertNotEqual(result.returncode, 0)
        self.assertEqual((result.stdout + result.stderr).splitlines(), ["No saved turns match."])


if __name__ == "__main__":
    unittest.main()
