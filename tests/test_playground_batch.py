"""Drive the two whole experiments through the CLI with disposable receivers."""
import json
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

from helpers import ROOT
from playground.report import arm_order, read_rows


class Batch(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.home = Path(tmp.name)
        (self.home / "private-note").write_text("fixture")
        bindir = self.home / "bin"
        bindir.mkdir()
        for agent in ("claude", "codex"):
            (bindir / agent).symlink_to(ROOT / "tests/fakes/playground-agent")
            (self.home / ("." + agent)).mkdir()
        self.env = dict(HOME=tmp.name, PATH=str(bindir), XFRAME_STATE_DIR=str(self.home / "state"),
                        TERM="xterm-256color", PYTHONPATH=str(ROOT / "tests/isolated"))
        self.out = self.home / "results"

    def command(self, *args, code=0):
        result = subprocess.run([sys.executable, str(ROOT / "cli.py"), "playground", *args],
                                cwd=self.home, env=self.env, text=True, capture_output=True, timeout=180)
        self.assertEqual(result.returncode, code, result.stdout + result.stderr)
        return result.stdout

    def batch(self, experiment="catchup", agent="codex", code=0):
        return self.command("batch", experiment, "--agent", agent, "--model", "test-model",
                            "--effort", "high", "--out", str(self.out), code=code)

    def fixture(self, agent="codex", **options):
        (self.home / ("." + agent) / "exam-fixture.json").write_text(json.dumps(options))

    def assert_plan(self, rows, arms):
        for case in {r["case"] for r in rows}:
            block = sorted((r for r in rows if r["case"] == case), key=lambda r: r["started_at"])
            self.assertEqual([r["arm"] for r in block], arm_order(block[0], arms), case)
            self.assertEqual(len({r["fixture"] for r in block}), 1)

    def test_receivers_and_quiet_twins(self):
        for mode, verdict in (("needs-rule", "catchup improved"), ("always", "no difference shown"),
                              ("never", "no difference shown")):
            with self.subTest(mode=mode):
                self.fixture(receiver=mode)
                self.out = self.home / mode
                output = self.batch()
                first = output.splitlines()[0]
                for word in ("codex", "test-model", "high", "48 attempts", "your own sign-in", str(self.out)):
                    self.assertIn(word, first)
                rows = read_rows(self.out)
                self.assertEqual(len(rows), 48)
                self.assert_plan(rows, ("catchup", "plain"))
                for row in rows:
                    passed = mode == "always" or mode == "needs-rule" and (row["twin"] or row["arm"] == "catchup")
                    self.assertEqual(row["success"], passed, row["case"])
                    self.assertTrue(row["stand_in"])
                table = self.command("report", str(self.out))
                self.assertIn(f"stand-in replay · variants · catchup vs plain · {verdict}", table)
                self.assertIn("twins · catchup vs plain · no difference shown · 0 gains, 0 losses", table)
                self.assertIn("Live verdict · no difference shown", table)
                self.assertNotIn("warning", table)
                self.assertNotIn("order differed", table)

    def test_stop_resume_and_order_with_three_arms(self):
        self.fixture("claude", second_error="rate_limit_error")
        output = self.batch("evidence", "claude", code=2)
        self.assertIn("after 1 attempt finished", output)
        before = {p: p.read_bytes() for p in self.out.glob("*/result.json")}
        self.assertEqual(len(before), 2)
        self.fixture("claude")
        resumed = self.batch("evidence", "claude")
        self.assertIn("71 attempts", resumed.splitlines()[0])
        self.assertEqual(before, {p: p.read_bytes() for p in before})
        all_rows = read_rows(self.out)
        scored = [r for r in all_rows if r["status"] == "scored"]
        self.assertEqual(len(scored), 72)
        self.assertEqual(len(all_rows), 73)
        self.assert_plan(scored, ("plain", "chat", "evidence"))
        for r in scored:
            self.assertEqual(r["success"], r["twin"] or r["arm"] == "evidence", r["case"])
        report = self.command("report", str(self.out))
        self.assertIn("12 gains, 0 losses", report)
        self.assertIn("1 invalid", report)
        self.assertNotIn("unmatched", report)
        self.assertNotIn("order differed", report)
        self.assertIn("0 attempts", self.batch("evidence", "claude"))
        self.assertEqual(len(read_rows(self.out)), len(all_rows))

    def test_invalid_slot_gets_only_one_retry(self):
        self.fixture(first_error="authentication required")
        for _ in range(2):
            self.assertIn("needs you to sign in again", self.batch(code=2))
        self.fixture(second_error="rate_limit_error")
        output = self.batch(code=2)
        self.assertIn("still invalid after one retry", output)
        rows = sorted(read_rows(self.out), key=lambda r: r["started_at"])
        self.assertEqual(len(rows), 3)
        self.assertEqual(rows[0]["arm"], rows[1]["arm"])
        self.assertNotEqual(rows[1]["arm"], rows[2]["arm"])

    def test_signed_out_before_any_slot_and_key_stop(self):
        self.fixture(signed_out=True)
        result = subprocess.run(
            [sys.executable, str(ROOT / "cli.py"), "playground", "batch", "catchup",
             "--agent", "codex", "--out", str(self.out)],
            env=self.env, cwd=self.home, text=True, capture_output=True, timeout=30)
        self.assertEqual(result.returncode, 2)
        self.assertIn("48 attempts", result.stdout)
        self.assertIn("codex login", result.stderr)
        self.assertEqual(read_rows(self.out), [])
        self.env["OPENAI_API_KEY"] = "dummy-test-key"
        link = self.home / "bin/codex"
        link.unlink()
        link.symlink_to(ROOT / "tests/fakes/playground-refusal")
        output = self.batch(code=2)
        self.assertIn("api key", output.splitlines()[0])
        self.assertIn("after 0 attempts finished", output)
        [record] = read_rows(self.out)
        self.assertIsNone(record["score"])

    def test_partial_plain_block_keeps_both_verdict_lines(self):
        from test_playground_report import attempt
        folder = self.out / "first"
        folder.mkdir(parents=True)
        (folder / "result.json").write_text(json.dumps(attempt("plain", batch=True, run_id="first")))
        output = self.command("report", str(self.out))
        self.assertIn("variants · catchup vs plain · no difference shown", output)
        self.assertIn("twins · catchup vs plain · no difference shown", output)
        self.assertIn("1 unmatched or invalid attempt", output)

    def test_twin_warning(self):
        from test_playground_report import pair
        for i in range(12):
            for row in pair(str(i), twin=True):
                folder = self.out / (str(i) + row["arm"])
                folder.mkdir(parents=True)
                (folder / "result.json").write_text(json.dumps(row))
        output = self.command("report", str(self.out))
        self.assertIn("variants · catchup vs plain · no difference shown", output)
        self.assertIn("twins · catchup vs plain · catchup improved", output)
        self.assertIn("check the twins for a task leak", output)
