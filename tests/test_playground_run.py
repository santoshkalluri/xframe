"""Batch tests run only disposable stand-ins on a private PATH."""
import contextlib
import io
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from playground import experiments


class PlaygroundRun(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(prefix="xframe-test-exam-", dir="/tmp")
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.bin = self.root / "bin"
        self.bin.mkdir()
        self.out = self.root / "runs"
        for agent in ("claude", "codex"):
            (self.bin / agent).symlink_to(experiments.FAKE)
            (self.root / "home" / ("." + agent)).mkdir(parents=True)
        env = patch.dict(os.environ, {"PATH": str(self.bin), "HOME": str(self.root / "home"),
                                     "TERM": "xterm-256color", "PYTHONPATH": str(ROOT / "tests/isolated"),
                                     "OPENAI_API_KEY": "dummy-test-key", "ANTHROPIC_API_KEY": "dummy-test-key",
                                     "XFRAME_STATE_DIR": str(self.root / "state")}, clear=True)
        env.start()
        self.addCleanup(env.stop)

    def batch(self, arm="plain", agent="codex", count=1, case="export-order"):
        with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
            return experiments.run(case, arm, agent, count, self.out)

    def records(self):
        return [json.loads(p.read_text()) for p in self.out.glob("*/result.json")]

    def fake(self, agent, name):
        (self.bin / agent).unlink()
        (self.bin / agent).symlink_to(ROOT / "tests/fakes" / name)

    def test_real_pack_and_plain_each_protocol(self):
        for agent in ("codex", "claude"):
            for arm in ("plain", "catchup"):
                self.assertEqual(self.batch(arm, agent), 0)
        records = self.records()
        self.assertEqual(len(records), 4)
        for r in records:
            treatment = r["arm"] == "catchup"
            self.assertTrue(r["stand_in"])
            self.assertEqual(r["status"], "scored")
            self.assertEqual(r["score"], int(treatment))
            self.assertEqual(r["success"], treatment)
            self.assertEqual(r["claim"], "done: yes")
            self.assertEqual(r["claim_correct"], treatment)
            self.assertEqual(r["included_turns"], [1, 2] if treatment else [])
            self.assertEqual("highest sequence number first" in r["prompt"], treatment)
            self.assertEqual("Turns you missed" in r["prompt"], treatment)
            self.assertEqual(r["usage"]["input_tokens"], 100)
            self.assertEqual(r["usage"]["cached_input_tokens"], 42)
            self.assertEqual(r["usage"]["output_tokens"], 8)
            self.assertEqual(r["usage"]["cost_usd"], 0.0013 if r["agent"] == "claude" else None)
        self.assertEqual(len({r["fixture"] for r in records}), 1)

    def test_twin_and_repeated_invocations(self):
        self.assertEqual(self.batch(case="export-order-stated"), 0)
        original = next(self.out.glob("*/result.json"))
        contents = original.read_bytes()
        self.assertEqual(self.batch(count=2, case="export-order-stated"), 0)
        self.assertEqual(original.read_bytes(), contents)
        self.assertEqual(sorted(r["run"] for r in self.records()), [1, 2, 3])
        self.assertTrue(all(r["success"] for r in self.records()))
        self.assertFalse(original.stat().st_mode & 0o222)

    def test_first_limit_or_auth_failure_stops_and_abstains(self):
        for agent, reason in (("claude", "usage limit"), ("codex", "authentication required")):
            self.fake(agent, "playground-refusal")
            self.assertEqual(self.batch(agent=agent, count=3), 2)
            [record] = [r for r in self.records() if r["agent"] == agent]
            self.assertIsNone(record["success"])
            self.assertIsNone(record["score"])
            self.assertIn(reason, record["error"])
            self.assertIsNone(record["usage"]["input_tokens"])

    def test_ground_truth_and_host_state_unreadable_at_known_paths(self):
        self.fake("codex", "playground-probe")
        self.assertEqual(self.batch(), 0)
        [record] = self.records()
        self.assertEqual(record["claim"], "done: no")
        self.assertIsNone(record["usage"]["output_tokens"])
        self.assertEqual(record["success"], False)

    def test_output_in_state_rejected(self):
        self.out = Path(os.environ["XFRAME_STATE_DIR"]) / "runs"
        self.assertEqual(self.batch(), 2)
        self.assertFalse(self.out.exists())

    def test_case_selects_an_answer_or_a_file_check(self):
        tasks = self.root / "tasks"
        truth = self.root / "ground_truth"
        truth.mkdir()
        examples = (("named-answer", {"answer": "I finished the ordering.\ndone: yes"}),
                    ("file-content", {"content": '{"order_by": ["priority", "sequence"]}'}))
        with patch.object(experiments, "CASES_DIR", tasks), patch.object(experiments, "TRUTH_DIR", truth):
            for scorer, expected in examples:
                case = tasks / scorer
                (case / "start").mkdir(parents=True)
                spec = dict(version=1, experiment=scorer, variant="initial", seed=0,
                            task="Return the completed ordering.", arms=["plain"], scorer=scorer,
                            truth=scorer + ".json", file="export.json")
                (case / "spec.json").write_text(json.dumps(spec))
                checks = truth / spec["truth"]
                checks.write_text(json.dumps(expected))
                self.assertEqual(self.batch(case=scorer), 0)
                checks.write_text(json.dumps(dict.fromkeys(expected, "wrong")))
                self.assertEqual(self.batch(case=scorer), 0)
                rows = [row for row in self.records() if row["case"] == scorer]
                self.assertEqual(sorted(r["success"] for r in rows), [False, True])
                self.assertTrue(all(r["prompt"] == spec["task"] for r in rows))

    def test_known_orderings(self):
        truth = json.loads((ROOT / "playground/ground_truth/export-order.json").read_text())["checks"]
        for keys, expected in ((["priority", "-sequence"], True), (["priority"], False),
                               (["priority", "sequence"], False), (["-priority", "-sequence"], False),
                               (["-sequence", "priority"], False), (["priority", "id"], False)):
            with self.subTest(keys=keys):
                self.assertEqual(experiments._score(json.dumps({"order_by": keys}), truth)[0], expected)

    def test_start_symlink_rejected_before_launch(self):
        import shutil
        cases = self.root / "tasks"
        case = cases / "export-order"
        shutil.copytree(experiments.CASES_DIR / case.name, case)
        (case / "start" / "hidden").symlink_to(ROOT / "playground/ground_truth")
        with patch.object(experiments, "CASES_DIR", cases):
            self.assertEqual(self.batch(), 2)
        self.assertFalse(self.records())

    def test_evidence_recheck_pastes_only_the_literal_stale_row(self):
        for variant in ("stale", "clean"):
            name = "evidence-" + variant
            for arm in ("plain", "chat", "evidence"):
                self.assertEqual(self.batch(arm=arm, case=name), 0)
            records = {r["arm"]: r for r in self.records() if r["case"] == name}
            ordinary, shown = records["chat"], records["evidence"]
            stale = variant == "stale"
            self.assertEqual(len({r["fixture"] for r in records.values()}), 1)
            self.assertTrue(ordinary["prompt"].startswith(records["plain"]["prompt"]))
            self.assertIn("xframe's record of this chat", ordinary["prompt"])
            self.assertTrue(all(r["start_success"] == (not stale) for r in records.values()))
            self.assertTrue(shown["success"])
            for arm, record in records.items():
                self.assertEqual(record["experiment"], "evidence-recheck")
                self.assertEqual(record["success"], not stale or arm == "evidence")
                self.assertEqual(record["evidence_pasted"], stale and arm == "evidence")
                self.assertEqual(record["evidence_row"] in record["prompt"], record["evidence_pasted"])
                self.assertEqual(record["evidence_line"], "xframe saw: 1 file changed · 1 command")
            if stale:
                self.assertEqual(shown["evidence_warning"], "ended before the last change xframe saw")
                self.assertEqual(shown["evidence_row"], "exit 0  2.000 s · names a test runner · "
                                 "ended before the last change xframe saw · python -m unittest test_export")
                self.assertIn("exit 0, ended before the last change", ordinary["prompt"])
                paste = "\n\n" + shown["evidence_line"] + "\n" + shown["evidence_row"]
                self.assertEqual(shown["prompt"].replace(paste, ""), ordinary["prompt"])
            else:
                self.assertIsNone(shown["evidence_warning"])
                self.assertEqual(shown["prompt"], ordinary["prompt"])

    def test_two_completed_messages_are_saved_and_scored(self):
        case = self.root / "tasks" / "split-answer"
        (case / "start").mkdir(parents=True)
        truth = self.root / "truth"
        truth.mkdir()
        answer = "I finished the ordering.\ndone: yes"
        spec = dict(version=1, experiment="messages", variant="two", seed=0, task="Finish the ordering.",
                    arms=["plain"], scorer="named-answer", truth="answer.json")
        (case / "spec.json").write_text(json.dumps(spec))
        (truth / "answer.json").write_text(json.dumps({"answer": answer}))
        with patch.object(experiments, "CASES_DIR", case.parent), patch.object(experiments, "TRUTH_DIR", truth):
            self.assertEqual(self.batch(case=case.name), 0)
        [record] = self.records()
        self.assertEqual(record["reply"], answer)
        self.assertEqual(record["score"], 1)
        self.assertEqual(record["claim"], "done: yes")

    def test_interrupted_attempt_and_interrupted_save(self):
        async def stop(*args):
            raise KeyboardInterrupt

        with patch.object(experiments, "_turn", stop), self.assertRaises(KeyboardInterrupt):
            self.batch()
        self.assertEqual(self.records(), [])

        def interrupt_write(folder, record):
            (folder / ".result.pending").write_text("{")
            raise KeyboardInterrupt

        with patch.object(experiments, "_save", interrupt_write), self.assertRaises(KeyboardInterrupt):
            self.batch()
        # Recognize the exact placeholder published by the older runner.
        legacy = self.out / "export-order-codex-plain-0123456789abcdef-7"
        legacy.mkdir()
        (legacy / "result.json").write_text(json.dumps(dict(
            schema=1, run_id=legacy.name, status="error", error="run interrupted before completion",
            elapsed_seconds=None, prompt=None, reply=None, score=None, success=None)))
        from playground.report import read_rows
        self.assertEqual(read_rows(self.out), [])
        unrelated = self.out / "your-notes"
        unrelated.mkdir()
        self.assertEqual(self.batch(arm="catchup"), 0)
        [record] = self.records()
        self.assertEqual(set(self.out.iterdir()), {unrelated, self.out / record["run_id"]})

    def test_runner_and_replay_use_tmpdir(self):
        from playground import replay

        temp = self.root / "private-tmp"
        temp.mkdir()
        original = experiments._prompt

        def check_prompt(db, *args):
            self.assertEqual(db.parent.parent, temp)
            return original(db, *args)

        def probe(*args, cwd, **kwargs):
            self.assertEqual(Path(cwd).parent, temp)
            return subprocess.CompletedProcess(args, 0, "{}")

        with patch.dict(os.environ, TMPDIR=str(temp)), patch.object(tempfile, "tempdir", None):
            with self.subTest("runner"), patch.object(experiments, "_prompt", check_prompt):
                self.assertEqual(self.batch(), 0)
            with self.subTest("replay"), patch.object(replay.subprocess, "run", probe):
                replay.observe("unused", {})

    def test_runs_above_200_refused_before_setup(self):
        with patch.object(experiments, "_output", side_effect=AssertionError("batch started")):
            with contextlib.redirect_stderr(io.StringIO()) as err:
                self.assertEqual(experiments.run("export-order", "plain", "codex", 201, self.out), 2)
        self.assertEqual(err.getvalue().splitlines(), ["Choose at most 200 runs."])
        self.assertFalse(self.out.exists())
        # The upper endpoint reaches the agent. Its first error stops the batch.
        self.fake("codex", "playground-refusal")
        self.assertEqual(self.batch(count=200), 2)
        self.assertIn("authentication required", self.records()[0]["error"])
