"""Metrics from generated saved chat records, including earlier recording formats."""

from datetime import datetime, timedelta
import json
from pathlib import Path
import sqlite3
import subprocess
import sys
import tempfile
import time
import unittest

from helpers import ROOT
import history
import sessions


class MetricsTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.folder = Path(self.temp.name)
        self.path = self.folder / "generated.db"
        self.db = sqlite3.connect(self.path)
        self.addCleanup(self.db.close)
        sessions.initialize(self.db)
        history.initialize(self.db)
        self.now = datetime.now().replace(hour=12, minute=0, second=0, microsecond=0)
        for name, agent, folder in (("a", "claude", self.folder), ("b", "codex", self.folder / "two")):
            self.db.execute("INSERT INTO agent_sessions(native_id,agent,workspace,title,updated) VALUES(?,?,?,?,1)",
                            (name, agent, str(folder), name))
        self.db.commit()

    def turn(self, name="a", age=0, outcome="completed", events=(), seconds=20, task=None):
        stamp = (self.now - timedelta(days=age, minutes=5)).timestamp()
        with self.db:
            turn = self.db.execute(
                "INSERT INTO turns(native_id,agent,task_id,started,finished,outcome) VALUES(?,?,?,?,?,?)",
                (name, "claude" if name == "a" else "codex", task, stamp - seconds, stamp, outcome)).lastrowid
            self.db.executemany("INSERT INTO turn_events(turn_id,seq,stamp,kind,payload) VALUES(?,?,?,?,?)",
                                ((turn, i, stamp, k, json.dumps(v)) for i, (k, v) in enumerate(events)))
        return turn

    def summary(self, days=7):
        import metrics
        return metrics.report(self.db, self.folder, days, now=self.now.timestamp())

    def test_saved_activity_windows_scope_and_review_of_older_reply(self):
        source = self.turn(age=10)
        book = {"mcp_calls": [{"status": "failed"}], "hooks": [{"blocked": True}, {"blocked": False}],
                "files": [{"path": "old", "kind": "changed"}, {"path": "unseen", "kind": "reported"}],
                "commands": [{"id": "two", "check": True, "exit_code": 1},
                             {"id": "three", "check": True, "exit_code": 0}]}
        self.turn(events=[("user", {"skill_hint": {"kind": "named"}, "skill_used": True,
                                    "knowledge": {"offered": ["one", "two"], "runs": {"one": 3}}}),
                          ("tool_start", {"id": "one"}), ("tool_start", {"id": "one"}),
                          ("tool_end", {"id": "one", "state": "error", "hook_blocked": True}),
                          ("tool_end", {"id": "two", "state": "error"}),
                          ("tool_end", {"id": "three", "state": "ok"}),
                          ("notice", {"compaction": {"boundary_id": "id"}}),
                          ("notice", {"compaction": {"boundary_id": "id"}}),
                          ("notice", {"compaction": {"warning": True}}),
                          ("result", {"tokens_in": 333, "tokens_out": 0}), ("chat_evidence", book)])
        reviewer = self.turn("b", age=6, seconds=30, events=[("user", {"review_turn": source})])
        with self.db:
            self.db.execute("INSERT INTO turn_events(turn_id,seq,stamp,kind,payload) VALUES(?,0,0,'chat_review',?)",
                            (source, json.dumps({"reviewer_turn": reviewer, "verdict": "needs revision"})))
        self.turn("b", age=7)
        self.turn(outcome="native")
        self.turn(outcome="running")
        self.turn(task=8)
        self.turn(events=[("user", {"plan": True})])
        self.turn(events=[("user", {"advice": True})])
        data = self.summary()
        today = data["folder"]["today"]
        expected = dict(replies=1, tool_calls=3, failed_tool_calls=1, mcp_calls=1, hooks_blocked=1,
                        checks_passed=1, checks_failed=1, files_changed=1, compactions=1,
                        hints_offered=1, hints_used=1, knowledge_offered=2, knowledge_used=1)
        self.assertEqual(expected, {k: today[k] for k in expected})
        self.assertEqual((333, 0), tuple(today["agents"]["claude"][key] for key in ("tokens_in", "tokens_out")))
        week = data["all"]["period"]
        self.assertEqual((2, 25, 30, 1, 1), tuple(week[key] for key in
                         ("replies", "median_seconds", "longest_seconds", "review_requests", "needs_revision")))
        self.assertEqual(1, self.summary(6)["all"]["period"]["replies"])
        import metrics
        lines = metrics.render(data).splitlines()
        self.assertLessEqual(max(map(len, lines)), 80)
        self.assertLessEqual(len(lines), 17)

    def test_missing_fields_and_interrupted_exit(self):
        self.turn(outcome="interrupted")
        self.turn(outcome="interrupted", events=[("exit", {"interrupted": True, "tools": 0})])
        self.turn(outcome="failed", events=[("result", {"tokens_out": 0})])
        data = self.summary()
        week = data["all"]["period"]
        self.assertEqual(week["stopped_by_owner"], 1)
        self.assertEqual(week["not_recorded"]["stopped_by_owner"], 1)
        self.assertEqual(week["failed"], 1)
        for key in ("mcp_calls", "hooks_blocked", "checks_passed", "files_changed", "hints_used", "knowledge_used"):
            self.assertIsNone(week[key])
        self.assertIsNone(week["agents"]["claude"]["tokens_in"])
        import metrics
        self.assertIn("not recorded", metrics.render(data))
        self.assertIn("1*", metrics.render(data))

    def test_older_claude_hook_block_is_neither_check_nor_tool_failure(self):
        book = {"commands": [{"id": "bash", "check": True, "state": "error"}], "files": []}
        events = [("tool_end", {"id": "bash", "name": "Bash", "state": "error",
                                "output": "PreToolUse:Bash hook error: generated refusal"}),
                  ("chat_evidence", book)]
        self.turn(events=events)
        self.turn("b", events=events)
        data = self.summary()
        claude = data["folder"]["today"]
        self.assertEqual((1, 0, 0, 0), tuple(claude[k] for k in
                         ("tool_calls", "failed_tool_calls", "checks_passed", "checks_failed")))
        self.assertIsNone(claude["hooks_blocked"])
        self.assertIsNone(claude["mcp_calls"])
        self.assertEqual(1, data["all"]["today"]["checks_failed"])
        self.assertEqual(1, data["all"]["today"]["failed_tool_calls"])
        import metrics
        view = metrics.render(data)
        self.assertIn("not recorded", view)
        mcp_line = next(line for line in view.splitlines() if line.startswith("MCP calls / hooks blocked"))
        self.assertEqual(4, mcp_line.count("—/—"))
        self.turn(events=[("tool_end", {"id": "another", "name": "Bash", "state": "error",
                                        "output": "PreToolUse: diagnostic from the command"})])
        self.assertEqual(1, self.summary()["folder"]["today"]["failed_tool_calls"])

    def test_only_evidenced_failures_and_review_outcomes(self):
        self.turn(events=[("user", {}), ("tool_end", {"id": "failed", "state": "error"}),
                          ("tool_start", {"id": "unfinished"}), ("tool_end", {"id": "failed", "state": "error"}),
                          ("exit", {"tools": 5})])
        source = self.turn(age=20)
        for outcome, verdict in (("failed", None), ("interrupted", None), ("completed", None),
                                 ("completed", "none given"), ("completed", "accepted"),
                                 ("completed", "verdict not understood: generated")):
            reviewer = self.turn(events=[("user", {"review_turn": source})], outcome=outcome)
            if verdict:
                with self.db:
                    self.db.execute("INSERT INTO turn_events(turn_id,seq,stamp,kind,payload) "
                                    "VALUES(?,0,0,'chat_review',?)",
                                    (source, json.dumps({"reviewer_turn": reviewer, "verdict": verdict})))
        totals = self.summary()["folder"]["period"]
        self.assertEqual((2, 1), (totals["tool_calls"], totals["failed_tool_calls"]))
        self.assertEqual(6, totals["review_requests"])
        self.assertTrue(all(totals[key] == 1 for key in ("review_failed", "review_interrupted",
                            "review_outcome_missing", "no_verdict", "accepted", "unrecognized_verdict")))

    def test_interrupted_journal_before_the_reply_book(self):
        self.turn(outcome="interrupted", events=[
            ("user", {"knowledge": {"offered": ["old line"]}}),
            ("tool_start", {"id": "call", "mcp": {"server": "generated"}}),
            ("hook", {"event": "PreToolUse", "id": "hook", "blocked": None}),
            ("hook", {"event": "PreToolUse", "tool_id": "call", "blocked": True}),
            ("hook", {"event": "PreToolUse", "id": "hook", "tool_id": "call", "blocked": True})])
        day = self.summary()["folder"]["today"]
        self.assertEqual((1, 1), (day["mcp_calls"], day["hooks_blocked"]))
        self.assertEqual(1, day["not_recorded"]["hooks_blocked"])
        self.assertEqual(1, day["not_recorded"]["mcp_calls"])
        self.assertEqual(1, day["knowledge_offered"])
        self.assertIsNone(day["knowledge_used"])

    def test_a_provider_is_shown_by_its_name(self):
        import metrics
        key = "provider-" + "a1" * 16
        with self.db:
            self.db.execute("CREATE TABLE provider_profiles(id TEXT PRIMARY KEY, name TEXT)")
            self.db.execute("INSERT INTO provider_profiles VALUES(?,?)", (key, "orchid"))
            self.db.execute("INSERT INTO agent_sessions(native_id,agent,workspace,title,updated) VALUES('p',?,?,'p',1)",
                            (key, str(self.folder)))
            stamp = self.now.timestamp() - 60
            turn = self.db.execute(
                "INSERT INTO turns(native_id,agent,task_id,started,finished,outcome) VALUES('p',?,NULL,?,?,'completed')",
                (key, stamp - 5, stamp)).lastrowid
            self.db.execute("INSERT INTO turn_events(turn_id,seq,stamp,kind,payload) VALUES(?,0,?,'result',?)",
                            (turn, stamp, json.dumps({"tokens_in": 7, "tokens_out": 3})))
        self.turn(events=[("result", {"tokens_in": 1, "tokens_out": 1})])
        data = self.summary()
        self.assertIn(key, data["all"]["period"]["agents"])           # the saved record keeps the id
        shown = metrics.render(data)
        self.assertIn("orchid tokens in/out", shown)
        self.assertIn("Claude Code tokens in/out", shown)
        self.assertNotIn(key, shown)
        self.assertNotIn("provider-", shown)

    def test_readonly_cli_and_options(self):
        self.turn(age=2)
        before = self.path.read_bytes()
        def run(*args):
            return subprocess.run([sys.executable, str(ROOT / "cli.py"), "--db", str(self.path), *args],
                                  cwd=self.folder, capture_output=True, text=True, timeout=15)
        result = run("metrics", "--json", "--days", "9")
        self.assertEqual(result.returncode, 0, result.stderr)
        data = json.loads(result.stdout)
        self.assertEqual(1, data["folder"]["period"]["replies"])
        import metrics
        self.assertEqual(metrics.render(data), run("metrics", "--days", "9").stdout.rstrip("\n"))
        self.assertIn("positive", run("metrics", "--days", "0").stderr)
        self.assertEqual(self.path.read_bytes(), before)
        self.assertEqual(sorted(p.name for p in self.folder.iterdir()), ["generated.db"])

    def test_generated_large_history(self):
        import metrics
        # One year of generated replies across two folders.
        end = time.time() - 1
        stamps = [end - i * 365 * 86400 / 50_000 for i in range(50_000)]
        with self.db:
            self.db.executemany("INSERT INTO turns(native_id,agent,started,finished,outcome) "
                                "VALUES(?,?,?,?, 'completed')",
                                (("a" if i % 2 else "b", "claude" if i % 2 else "codex", stamp-12, stamp)
                                 for i, stamp in enumerate(stamps)))
            for kind, payload in (("user", "{}"), ("tool_end", '{"id":"one","state":"ok"}'),
                                  ("result", '{"tokens_in":123,"tokens_out":321}'),
                                  ("chat_evidence", '{"files":[],"commands":[],"mcp_calls":[],"hooks":[]}')):
                self.db.execute("INSERT INTO turn_events(turn_id,seq,stamp,kind,payload) "
                                "SELECT id, ?, finished, ?, ? FROM turns", (0, kind, payload))
        start = time.perf_counter()
        data = metrics.read(self.path, self.folder)
        view = metrics.render(data)
        elapsed = time.perf_counter() - start
        print(f"50,000 turns, 200,000 events, {data['all']['period']['replies']} in window: {elapsed:.3f}s")
        with self.db:
            # Keep every turn within the default seven-day window.
            self.db.execute("UPDATE turns SET finished=? - id * 8, started=? - id * 8 - 12", (end, end))
            self.db.execute("UPDATE turn_events SET stamp=? - turn_id * 8", (end,))
        start = time.perf_counter()
        dense = metrics.read(self.path, self.folder)
        metrics.render(dense)
        print(f"Seven dense days, {dense['all']['period']['replies']} in window: {time.perf_counter()-start:.3f}s")
        self.assertEqual(50_000, dense["all"]["period"]["replies"])
        self.assertIn("MCP calls", view)
        self.assertGreater(data["all"]["period"]["replies"], 810)
        self.assertLess(data["all"]["period"]["replies"], 970)
