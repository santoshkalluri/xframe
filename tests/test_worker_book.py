"""The worker book: runs of `codex exec` jobs outside the chats, read from generated session records."""
import datetime
import json
import os
import sqlite3
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import worker_book as book_of  # noqa: E402

NOW = time.time()
START = NOW - 3600


def iso(stamp):
    return datetime.datetime.fromtimestamp(stamp, datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%f")[:-3] + "Z"


def command(text, cwd, code=0, output="", seconds=1.5):
    return {"type": "CommandExecution", "id": "c", "command": ["/bin/bash", "-lc", text], "cwd": str(cwd),
            "status": "failed" if code else "completed", "exit_code": code, "aggregated_output": output,
            "duration": {"secs": int(seconds), "nanos": int(seconds % 1 * 1e9)}}


class Record:
    """A session record as Codex writes it, line by line."""

    def __init__(self, home, session, cwd, *, source="exec", model="gpt-test", started=START):
        day = datetime.date.fromtimestamp(started)
        folder = Path(home) / "sessions" / f"{day.year:04d}" / f"{day.month:02d}" / f"{day.day:02d}"
        folder.mkdir(parents=True, exist_ok=True)
        self.path = folder / f"rollout-{iso(started)[:19].replace(':', '-')}-{session}.jsonl"
        self.at = started
        self.line("session_meta", {"id": session, "session_id": session, "cwd": str(cwd), "originator": "codex_exec",
                                   "source": source})
        self.line("turn_context", {"model": model, "cwd": str(cwd)})
        self.line("event_msg", {"type": "task_started", "started_at": int(started)})

    def line(self, kind, payload, raw=None):
        self.at += 1
        with open(self.path, "a", encoding="utf-8") as handle:
            handle.write(raw if raw is not None else json.dumps({"timestamp": iso(self.at), "type": kind, "payload": payload}) + "\n")

    def item(self, item):
        self.line("event_msg", {"type": "item_completed", "item": item})

    def asked(self, words):
        self.item({"type": "UserMessage", "id": "u", "content": words})

    def said(self, words):
        self.item({"type": "AgentMessage", "id": "a", "content": words, "phase": "final"})

    def traffic(self, size=5000):
        self.line("response_item", {"type": "reasoning", "encrypted_content": "x" * size})

    def tokens(self, total):
        self.line("token_usage_record", {"thread_token_usage": {"total_tokens": total}})

    def done(self, words):
        self.line("event_msg", {"type": "task_complete", "last_agent_message": words})


class Book(unittest.TestCase):
    def setUp(self):
        self.dir = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.home = self.dir / "codex-home"
        self.enterContext(patch.dict(os.environ, {"CODEX_HOME": str(self.home)}))
        self.lanes = self.dir / "jobs/lanes"
        for name in ("p-path-01", "p-path-010", "c-path-01", "p-life-02"):
            (self.lanes / name).mkdir(parents=True)
        self.database = self.dir / "state.db"
        with sqlite3.connect(self.database) as main:
            main.execute("CREATE TABLE turns(native_id TEXT, agent TEXT)")
        self.book = book_of.open_book(book_of.book_path(self.database))
        self.addCleanup(self.book.close)

    def read(self, running=None):
        left = book_of.refresh(self.book, now=NOW, running=running or {})
        return left, book_of.summary(self.book, self.database, now=NOW, running=running or {})

    def run_of(self, data, name):
        return next(run for run in data["runs"] if run["name"] == name)

    def producer(self, session="s-prod", lane="p-path-01"):
        lane = self.lanes / lane
        record = Record(self.home, session, lane)
        record.asked("TAG:x Read TASK.md and do exactly that task.")
        record.traffic()
        record.item(command("rg -n retry src | head", lane))
        record.item(command("python3 harness.py --token API_KEY=generated_0123456789abcdef0123", lane, 2, "Traceback: boom\nValueError: no page"))
        record.item({"type": "FileChange", "id": "f", "status": "completed", "changes": {str(lane / "poc.patch"): {"type": "add"}}})
        record.tokens(1234567)
        return record, lane

    def test_what_a_worker_ran_is_in_the_book(self):
        record, lane = self.producer()
        record.done("REPORT.md is written.\nNothing else changed.")
        left, data = self.read()
        run = self.run_of(data, "…/lanes/p-path-01")
        self.assertEqual((left, run["state"], run["commands"], run["failed"], run["model"], run["tokens"]),
                         (0, "ended", 2, 1, "gpt-test", 1234567))
        self.assertEqual(run["asked"], "TAG:x Read TASK.md and do exactly that task.")
        text = book_of.render_one(self.book, data, "p-path-01")
        self.assertIn("ran       2 commands, 1 failed", text)
        self.assertIn("✗ exit 2  python3 harness.py --token", text)
        self.assertIn("ValueError: no page", text)
        self.assertIn("✓ rg -n retry src | head", text)
        self.assertIn("patched   1 files by its own edits", text)
        self.assertIn("Nothing else changed.", text)
        self.assertNotIn("generated_0123456789abcdef0123", text + json.dumps(data, default=str))   # a secret is masked
        self.assertNotIn("generated_0123456789abcdef0123",
                         " ".join(str(row[0]) + str(row[1]) for row in self.book.execute("SELECT text, detail FROM events")))

    def test_a_growing_record_is_read_once_and_a_half_written_line_waits(self):
        record, lane = self.producer()
        self.read()
        self.read()
        self.assertEqual(self.book.execute("SELECT count(*) FROM events WHERE kind='command'").fetchone()[0], 2)
        whole = json.dumps({"timestamp": iso(NOW - 60), "type": "event_msg",
                            "payload": {"type": "item_completed", "item": command("ls", lane)}}) + "\n"
        record.line("", None, raw=whole[:40])
        _, data = self.read()
        self.assertEqual(self.run_of(data, "…/lanes/p-path-01")["commands"], 2)
        record.line("", None, raw=whole[40:])
        record.line("", None, raw="{broken json\n")
        _, data = self.read()
        self.assertEqual(self.run_of(data, "…/lanes/p-path-01")["commands"], 3)
        other = book_of.open_book(book_of.book_path(self.database))          # a second window reads the same record
        self.addCleanup(other.close)
        book_of.refresh(other, now=NOW, running={})
        self.assertEqual(self.book.execute("SELECT count(*) FROM events WHERE kind='command'").fetchone()[0], 3)

    def test_running_takes_the_unit_name_and_keeps_it_and_a_record_without_an_end_is_cut_off(self):
        record, lane = self.producer()
        held = {str(record.path): {"pid": 1, "unit": "build-docs-01", "folder": str(lane)}}
        _, data = self.read(held)
        run = self.run_of(data, "build-docs-01")
        self.assertEqual(run["state"], "running")
        self.assertIn("build-docs-01", book_of.render(data))
        self.assertIn("running 59m", book_of.render(data))
        _, data = self.read()                                                # the process is gone, no task end
        run = self.run_of(data, "build-docs-01")
        self.assertEqual(run["state"], "cut off")
        self.assertIn("(1 cut off)", book_of.render(data))
        self.assertLessEqual(max(map(len, book_of.render(data).splitlines())), 146)
        record.done("done")
        later = Record(self.home, "s-again", lane, started=START + 900)      # the next run in that folder, never seen running
        later.done("resumed and finished")
        _, data = self.read()
        self.assertEqual([run["state"] for run in data["runs"] if run["name"] == "build-docs-01"], ["ended", "ended"])

    def test_files_changed_in_its_folder_during_the_run(self):
        record, lane = self.producer()
        record.done("done")
        inside, before, hidden = lane / "REPORT.md", lane / "TASK.md", lane / "node_modules/big.bin"
        hidden.parent.mkdir()
        for path, when in ((inside, START + 5), (before, START - 500), (hidden, START + 5)):
            path.write_text("x")
            os.utime(path, (when, when))
        _, data = self.read()
        files = self.run_of(data, "…/lanes/p-path-01")["files"]
        self.assertEqual((files["seen"]["count"], files["seen"]["names"], files["seen"]["partial"]), (1, ["REPORT.md"], True))
        text = book_of.render_one(self.book, data, "p-path-01")
        self.assertIn("changed   1 files in its folder changed during the run (big build folders were not looked into): REPORT.md", text)

    def test_who_looked_at_whom(self):
        producer, lane = self.producer()
        producer.item(command("cat " + str(self.lanes / "p-path-01/notes.md"), lane))         # its own folder
        producer.item(command("ls", self.lanes.parent))                                        # the folder above
        producer.done("done")
        near, _ = self.producer("s-near", "p-path-010")
        near.done("done")
        checker = Record(self.home, "s-check", self.lanes / "c-path-01", model="gpt-other")
        checker.item(command("python3 check_evidence.py", self.lanes / "p-path-01"))            # ran inside it
        checker.item(command(f"sha256sum {self.lanes}/p-path-01/poc.patch", self.lanes / "c-path-01"))   # named it
        checker.item(command("cat ../p-path-01/REPORT.md", self.lanes / "c-path-01"))           # named it from its own folder
        checker.item(command("echo unrelated", self.lanes / "c-path-01"))
        checker.done("I replayed the harness.\n\nverdict: needs revision")
        lead = Record(self.home, "s-lead", self.lanes.parent)
        lead.item(command("tail -3 lanes/p-life-02/progress.md", self.lanes.parent))
        lead.done("status written")
        quiet = Record(self.home, "s-quiet", self.lanes / "p-life-02")
        quiet.done("done")
        _, data = self.read()
        looks = {run["name"]: run["looked_at"] for run in data["runs"]}
        self.assertEqual(looks["…/lanes/c-path-01"], {"…/lanes/p-path-01": 3})
        self.assertEqual(looks["…/lanes/p-path-01"], {})
        self.assertEqual(looks["…/lanes/p-path-010"], {})
        self.assertEqual(self.run_of(data, "…/lanes/p-path-01")["checked_by"],
                         {"…/lanes/c-path-01": {"commands": 3, "verdict": "needs revision"}})
        table = book_of.render(data)
        self.assertIn("needs revision · p-path-01", table)
        self.assertRegex(table, r"ended and looked at by no other worker: 4 · ")
        one = book_of.render_one(self.book, data, "p-path-01")
        self.assertIn("looked at by …/lanes/c-path-01 (3 commands, verdict needs revision)", one)
        self.assertIn("looked at …/lanes/p-path-01 (3 commands) · its verdict: needs revision",
                      book_of.render_one(self.book, data, "c-path-01"))
        self.assertIn("looked at by no other worker", book_of.render_one(self.book, data, "p-path-010"))

    def test_chats_and_xframe_sessions_are_not_workers_and_a_sub_agent_goes_under_its_parent(self):
        record, lane = self.producer()
        record.done("done")
        Record(self.home, "s-tui", lane, source="cli").done("a chat in the agent's own window")
        ours = Record(self.home, "s-xframe", lane)
        ours.done("an xframe chat")
        with sqlite3.connect(self.database) as main:
            main.execute("INSERT INTO turns VALUES('s-xframe', 'codex')")
        helper = Record(self.home, "s-sub", lane, source={"subagent": {"thread_spawn": {
            "parent_thread_id": "s-prod", "depth": 1, "agent_path": "a", "agent_nickname": "Ada", "agent_role": "reviewer"}}})
        helper.item(command("ls", lane))
        helper.done("looks fine")
        _, data = self.read()
        self.assertEqual(sorted(run["name"] for run in data["runs"]), ["…/lanes/p-path-01", "…/lanes/p-path-01 › reviewer"])
        self.assertIn("…/lanes/p-path-01 · 1 sub", book_of.render(data))
        self.assertNotIn("› reviewer", book_of.render(data))
        self.assertIn("sub-agents reviewer (ended, 1 commands)", book_of.render_one(self.book, data, "p-path-01"))

    def test_names_and_the_empty_book(self):
        left, data = self.read()
        self.assertIn("No worker runs in the last days.", book_of.render(data))
        record, _ = self.producer()
        record.done("done")
        again = Record(self.home, "s-prod-2", self.lanes / "p-path-01", started=START + 600)
        again.done("second run")
        _, data = self.read()
        self.assertIn("…/lanes/p-path-01 (+1)", book_of.render(data))
        self.assertIn("run 2 of 2", book_of.render_one(self.book, data, "p-path-01"))
        self.assertIn("second run", book_of.render_one(self.book, data, "s-prod-2"))
        self.assertIn("No worker named “nobody”", book_of.render_one(self.book, data, "nobody"))

    def test_the_time_limit_leaves_the_rest_for_the_next_look(self):
        for index in range(6):
            record = Record(self.home, f"s-{index}", self.lanes / "p-life-02", started=START + index)
            record.done("done")
        left = book_of.refresh(self.book, now=NOW, running={}, seconds=-1.0)
        self.assertEqual(left, 6)
        self.assertEqual(book_of.refresh(self.book, now=NOW, running={}), 0)
        self.assertEqual(self.book.execute("SELECT count(*) FROM runs").fetchone()[0], 6)


class RealMachine(unittest.TestCase):
    def test_only_records_of_the_agent_home_in_use_are_ever_opened(self):
        # A test (or a window started with its own CODEX_HOME) must never read the records of the
        # owner's real workers, even while they run on this machine.
        with tempfile.TemporaryDirectory() as home, patch.dict(os.environ, {"CODEX_HOME": home}):
            self.assertEqual(book_of.holders(), {})
            inside = Path(home) / "sessions/2026/12/08/rollout-x.jsonl"
            inside.parent.mkdir(parents=True)
            with open(inside, "w"), patch.object(book_of.os, "listdir", side_effect=lambda path: (
                    [str(os.getpid())] if path == "/proc" else ["7", "8"])), \
                    patch.object(book_of.os, "readlink", side_effect=lambda path: (
                        str(inside) if path.endswith("/fd/7") else "/elsewhere/sessions/rollout-y.jsonl" if path.endswith("/fd/8")
                        else "/work")), \
                    patch("builtins.open", side_effect=lambda path, *a, **k: __import__("io").StringIO("codex\n")):
                self.assertEqual(list(book_of.holders()), [str(inside)])


class OnTheScreen(unittest.TestCase):
    def test_workers_in_the_full_screen_plain_mode_and_the_shell(self):
        import subprocess
        from helpers import ROOT, Sandbox
        from test_revfix import visible, window
        with Sandbox() as box:
            lane = box.dir / "lanes/p-path-01"
            checker = box.dir / "lanes/c-path-01"
            lane.mkdir(parents=True)
            checker.mkdir()
            first = Record(os.environ["CODEX_HOME"], "s-prod", lane)
            first.item(command("python3 harness.py", lane, 1, "AssertionError: 3 != 4"))
            first.done("The harness fails on purpose.")
            second = Record(os.environ["CODEX_HOME"], "s-check", checker, model="gpt-other")
            second.item(command("cat ../p-path-01/RESULT.md", checker))
            second.item(command("python3 harness.py", lane))
            second.done("verdict: incorrect conclusion")
            with window(box, "main") as app:
                app.send("/workers")
                screen = visible(app, "/workers NAME shows what one worker ran")
                self.assertIn("incorrect conclusion · p-path-01", screen)
                self.assertIn("1 (1 failed)", screen)
                app.send("/workers p-path-01")
                screen = visible(app, "looked at by …/lanes/c-path-01 (2 commands, verdict incorrect conclusion)")
                self.assertIn("AssertionError: 3 != 4", screen)
                app.send("Hello [fake:bookquiet]")                    # the chat still works, and is not a worker
                visible(app, "Finished the generated")
                app.send("/workers")
                visible(app, "0 running · 2 ended")
            with window(box, "plain", plain=True) as app:
                app.send("/workers c-path-01")
                visible(app, "its verdict: incorrect conclusion")
            shell = subprocess.run([str(ROOT / "xframe"), "--db", str(box.db_path), "workers", "--json"],
                                   capture_output=True, text=True, timeout=60)
            names = [run["name"] for run in json.loads(shell.stdout)["runs"]]
            self.assertEqual(sorted(names), ["…/lanes/c-path-01", "…/lanes/p-path-01"])


if __name__ == "__main__":
    unittest.main()
