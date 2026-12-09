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


class Fixture(unittest.TestCase):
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

class Book(Fixture):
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
        self.assertEqual((files["seen"]["count"], files["seen"]["names"], files["seen"]["partial"]), (1, ["REPORT.md"], "build"))
        text = book_of.render_one(self.book, data, "p-path-01")
        self.assertIn("changed   1 files in its folder changed during the run (build folders were not looked into): REPORT.md", text)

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
                         {"…/lanes/c-path-01": {"commands": 3, "before": 0, "verdict": "needs revision", "together": 1}})
        table = book_of.render(data)
        self.assertIn("needs revision · p-path-01", table)
        self.assertRegex(table, r"ended, and no look at this run by another worker was seen: 3 · ")   # the lead read p-life-02
        one = book_of.render_one(self.book, data, "p-path-01")
        self.assertIn("looked at by …/lanes/c-path-01 (3 commands since this run started; its verdict line: needs revision)", one)
        self.assertIn("looked at …/lanes/p-path-01 (3 commands) · its verdict: needs revision",
                      book_of.render_one(self.book, data, "c-path-01"))
        self.assertIn("no look by another worker was seen", book_of.render_one(self.book, data, "p-path-010"))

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


class ColdRound(Fixture):
    """What the fresh tester of the worker book broke (docs/COLD15-2026-12-08.md)."""

    def test_no_line_of_a_record_is_ever_an_error(self):
        record, lane = self.producer()
        odd = [{"duration": {"secs": None, "nanos": None}}, {"duration": {"secs": "3"}}, {"exit_code": 2 ** 70},
               {"cwd": {"a": 1}}, {"command": {"a": 1}}, {"aggregated_output": ["x"], "exit_code": 1}]
        for change in odd:
            record.item({**command("echo odd", lane), **change})
        record.line("token_usage_record", {"thread_token_usage": {"total_tokens": 2 ** 70}})
        record.line("token_usage_record", {"thread_token_usage": "many"})
        record.line("turn_context", {"model": ["a", "b"]})
        record.line("event_msg", {"type": "task_complete", "last_agent_message": {"text": "odd"}})
        record.item(command("echo after", lane))
        for source in ({"subagent": "review"}, {"subagent": {"thread_spawn": "x"}}, {"subagent": None}, ["exec"]):
            Record(self.home, f"s-{len(str(source))}", lane, source=source).done("a helper")
        Record(self.home, "s-oddmeta", {"cwd": 1}).done("no folder")
        left, data = self.read()
        run = self.run_of(data, "…/lanes/p-path-01")
        self.assertEqual((left, run["commands"], run["model"], run["tokens"]), (0, 2 + len(odd) + 1, "gpt-test", 1234567))
        self.assertIn("echo after", book_of.render_one(self.book, data, "p-path-01"))
        self.assertIn("Workers · last 2 days", book_of.show(self.database, "", seconds=5.0))
        with patch.object(book_of, "render", side_effect=KeyError("a fault in the view")):
            self.assertIn("could not put the worker list together (KeyError)", book_of.show(self.database, "", seconds=5.0))

    def test_a_fault_while_reading_one_line_costs_that_line_only(self):
        record, lane = self.producer()
        record.item(command("echo before", lane))
        record.item(command("echo the-odd-one", lane))
        record.item(command("echo after", lane))
        record.done("done")
        real = book_of.places_of
        with patch.object(book_of, "places_of", side_effect=lambda text: 1 / 0 if "the-odd-one" in text else real(text)):
            left, data = self.read()
        kept = [row[0] for row in self.book.execute("SELECT text FROM events WHERE kind='command' ORDER BY seq")]
        self.assertEqual((left, kept[-2:]), (0, ["echo before", "echo after"]))
        self.assertEqual(self.run_of(data, "…/lanes/p-path-01")["state"], "ended")

    def test_helpers_of_chats_and_helpers_without_a_parent_are_not_workers(self):
        record, lane = self.producer()
        record.done("done")
        spawned = lambda parent, role: {"subagent": {"thread_spawn": {"parent_thread_id": parent, "agent_role": role}}}  # noqa: E731
        Record(self.home, "s-tui", self.lanes / "p-life-02", source="cli").done("a chat in the agent's own window")
        Record(self.home, "s-xframe", self.lanes / "p-life-02").done("an xframe chat")
        with sqlite3.connect(self.database) as main:
            main.execute("INSERT INTO turns VALUES('s-xframe', 'codex')")
        Record(self.home, "s-a", self.lanes / "p-life-02", source=spawned("s-tui", "explorer")).done("helper of the chat")
        Record(self.home, "s-b", self.lanes / "p-life-02", source=spawned("s-xframe", "explorer")).done("helper of the xframe chat")
        Record(self.home, "s-c", lane, source=spawned("s-gone", "verifier")).done("its parent is gone")
        Record(self.home, "s-d", lane, source=spawned("s-prod", "verifier")).done("a real helper")
        Record(self.home, "s-e", lane, source=spawned("s-d", "reader")).done("a helper of the helper")
        _, data = self.read()
        self.assertEqual(sorted(run["name"] for run in data["runs"]),
                         ["…/lanes/p-path-01", "…/lanes/p-path-01 › verifier", "…/lanes/p-path-01 › verifier › reader"])
        self.assertIn("…/lanes/p-path-01 · 2 sub", book_of.render(data))
        self.assertNotIn("run 2 of", book_of.render_one(self.book, data, "p-path-01"))

    def test_a_look_counts_only_for_the_run_it_was_made_after(self):
        record, lane = self.producer()
        record.done("first try")
        checker = Record(self.home, "s-check", self.lanes / "c-path-01", started=START + 100)
        checker.item(command("cat ../p-path-01/REPORT.md", self.lanes / "c-path-01"))
        checker.done("verdict: accepted")
        Record(self.home, "s-prod-2", lane, started=START + 1000).done("everything written again")
        _, data = self.read()
        newest = [run for run in data["runs"] if run["session"] == "s-prod-2"][0]
        self.assertEqual((newest["checked"], newest["checked_by"]["…/lanes/c-path-01"]["commands"]), (False, 0))
        one = book_of.render_one(self.book, data, "p-path-01")
        self.assertIn("1 commands, all before this run started: not a look at this run", one)
        self.assertNotIn("its verdict line: accepted", one)
        self.assertRegex(book_of.render(data), r"no look at this run by another worker was seen: 2 · ")
        first = [run for run in data["runs"] if run["session"] == "s-prod"][0]
        self.assertEqual((first["checked"], first["checked_by"]["…/lanes/c-path-01"]["verdict"]), (True, "accepted"))

    def test_one_verdict_line_for_several_workers_says_so(self):
        for session, name in (("s-1", "p-path-01"), ("s-2", "p-path-010")):
            Record(self.home, session, self.lanes / name).done("done")
        checker = Record(self.home, "s-check", self.lanes / "c-path-01", started=START + 100)
        checker.item(command("ls ../p-path-01", self.lanes / "c-path-01"))
        checker.item(command("python3 replay.py", self.lanes / "p-path-010"))
        checker.done("p-path-010 does not hold.\n\nverdict: needs revision")
        _, data = self.read()
        self.assertIn("its verdict line: needs revision, one line for the 2 workers it looked at",
                      book_of.render_one(self.book, data, "p-path-01"))

    def test_looks_that_were_missed(self):
        self.enterContext(patch.dict(os.environ, {"HOME": str(self.dir)}))
        own = self.lanes / "c-path-01"
        Record(self.home, "s-prod", self.lanes / "p-path-01").done("done")
        ways = ["cd .. && cat p-path-01/REPORT.md", "cat ../*/REPORT.md", "cat ~/jobs/lanes/p-path-01/REPORT.md",
                "python3 - <<'PY'\n" + "x = 1\n" * 400 + "print(open('../p-path-01/REPORT.md').read())\nPY"]
        checker = Record(self.home, "s-check", own, started=START + 100)
        for way in ways:
            checker.item(command(way, own))
        checker.item(command("cat p-path-01/REPORT.md", self.lanes))              # ran in the folder above, named it
        checker.item(command("ls p-path-01", self.lanes))
        checker.item(command("grep -c p-path-01 notes.md", own))                   # the bare name in its own folder: no look
        checker.item(command("ls ..", own))                                        # the folder above alone: no look
        checker.done("verdict: accepted")
        _, data = self.read()
        looker = [run for run in data["runs"] if run["session"] == "s-check"][0]
        self.assertEqual(looker["looked_at"], {"~/jobs/lanes/p-path-01": len(ways) + 2})

    def test_the_agent_home_behind_a_link_and_folders_that_end_alike(self):
        link = self.dir / "link-home"
        link.symlink_to(self.home, target_is_directory=True)
        record, lane = self.producer()
        with patch.dict(os.environ, {"CODEX_HOME": str(link)}):
            running = {os.path.realpath(record.path): {"pid": 1, "unit": "build-docs-01", "folder": str(lane)}}
            book_of.refresh(self.book, now=NOW, running=running)
            data = book_of.summary(self.book, self.database, now=NOW, running=running)
            self.assertEqual([(run["name"], run["state"]) for run in data["runs"]], [("build-docs-01", "running")])
            self.assertEqual(self.book.execute("SELECT count(*) FROM runs").fetchone()[0], 1)
        for side in ("x", "y"):
            (self.dir / side / "lanes/w1").mkdir(parents=True)
            Record(self.home, f"s-{side}", self.dir / side / "lanes/w1").done("done")
        other = Record(self.home, "s-look", self.dir / "y/lanes/w1", started=START + 50)
        other.item(command("cat " + str(self.dir / "x/lanes/w1/REPORT.md"), self.dir / "y/lanes/w1"))
        other.done("verdict: accepted")
        _, data = self.read()
        names = sorted(run["name"] for run in data["runs"] if run["name"].endswith("/lanes/w1"))
        self.assertEqual(names, sorted([str(self.dir / "x/lanes/w1"), str(self.dir / "y/lanes/w1"), str(self.dir / "y/lanes/w1")]))
        looker = [run for run in data["runs"] if run["session"] == "s-look"][0]
        self.assertEqual(looker["looked_at"], {str(self.dir / "x/lanes/w1"): 1})

    def test_secrets_in_commands_and_in_the_end_of_an_output(self):
        key = "ghp_" + "a1B2c3D4e" * 4
        record, lane = self.producer()
        record.item(command("export DB_PASSWORD=zq9xx && tool --api-key abcd1234 --token Zq9short", lane))
        record.item(command("curl -s https://example.test/x", lane, 1, "see " + key + " " + "\n" * 2378 + "end"))
        record.done("done")
        self.read()
        kept = " ".join(f"{row[0]} {row[1]} {row[2]}" for row in self.book.execute("SELECT text, detail, places FROM events"))
        for secret in ("zq9xx", "abcd1234", "Zq9short", key[-12:]):
            self.assertNotIn(secret, kept)
        self.assertIn("end", kept)

    def test_a_record_written_again_is_read_again(self):
        record, lane = self.producer()
        record.done("first")
        _, data = self.read()
        self.assertEqual(self.run_of(data, "…/lanes/p-path-01")["commands"], 2)
        os.unlink(record.path)
        again = Record(self.home, "s-prod", lane)
        again.item(command("echo the only command", lane))
        self.assertLess(os.path.getsize(again.path), self.book.execute("SELECT position FROM runs").fetchone()[0])
        _, data = self.read()
        run = self.run_of(data, "…/lanes/p-path-01")
        self.assertEqual((run["commands"], run["failed"], run["state"]), (1, 0, "cut off"))
        self.assertEqual([row[0] for row in self.book.execute("SELECT text FROM events WHERE kind='command'")], ["echo the only command"])

    def test_a_narrow_window_keeps_each_verdict_on_its_own_row_and_tool_folders_are_not_work(self):
        record, lane = self.producer()
        (lane / ".github").mkdir()
        (lane / ".github/flow.yml").write_text("x")
        (lane / ".git").mkdir()
        (lane / ".git/index").write_text("x")
        for path in (lane / ".github/flow.yml", lane / ".git/index"):
            os.utime(path, (START + 5, START + 5))
        record.done("done")
        checker = Record(self.home, "s-check", self.lanes / "c-path-01", started=START + 100)
        checker.item(command("cat ../p-path-01/REPORT.md", self.lanes / "c-path-01"))
        checker.done("verdict: needs revision")
        _, data = self.read()
        files = self.run_of(data, "…/lanes/p-path-01")["files"]["seen"]
        self.assertEqual((files["names"], files["partial"]), ([".github/flow.yml"], False))
        for width in (146, 100, 80, 58):
            rows = book_of.render(data, width=width).splitlines()[1:4]
            self.assertTrue(all(len(row) < width for row in rows), (width, rows))
            self.assertTrue(any("c-path-01" in row and "needs revision · p-pat" in row for row in rows), (width, rows))
        self.assertIn("gpt-test", book_of.render(data, width=146))
        self.assertNotIn("gpt-test", book_of.render(data, width=80))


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
                screen = visible(app, "/workers NAME shows one worker")
                self.assertIn("incorrect conclusion · p-path-01", screen)
                self.assertIn("1 (1 failed)", screen)
                app.send("/workers p-path-01")
                screen = visible(app, "looked at by …/lanes/c-path-01 (2 commands since this run started; its verdict line: incorrect")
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
            # One odd line in a record: the views stay, the window stays open, the other commands are kept.
            first.item({"type": "CommandExecution", "command": "ls", "cwd": str(lane), "duration": {"secs": None, "nanos": None}})
            first.item(command("echo after the odd line", lane))
            with window(box, "main") as app:
                app.send("/workers p-path-01")
                visible(app, "echo after the odd line")
                app.send("Still here [fake:bookquiet]")
                visible(app, "Finished the generated")
            self.assertFalse((box.dir / "state" / "last-crash.txt").exists())
            one = subprocess.run([str(ROOT / "xframe"), "--db", str(box.db_path), "workers", "p-path-01", "--json"],
                                 capture_output=True, text=True, timeout=60)
            self.assertEqual(one.returncode, 0, one.stderr)
            self.assertIn("echo after the odd line", [event["text"] for event in json.loads(one.stdout)["events"]])
            typo = subprocess.run([str(ROOT / "xframe"), "--db", str(box.dir / "typo/state.db"), "workers"],
                                  capture_output=True, text=True, timeout=60)
            self.assertIn("There is no xframe database in", typo.stdout)
            self.assertFalse((box.dir / "typo").exists())


if __name__ == "__main__":
    unittest.main()
