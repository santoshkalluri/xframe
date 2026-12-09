"""Exercise the wide evidence handoff through the offline receiver and scorer."""

from contextlib import redirect_stdout
import io
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

from helpers import ROOT
from playground import catalog, experiments, report
from test_playground_report import attempt


WIDE = "evidence-wide"
MARK = "ended before the last change xframe saw"


def cases():
    return list(catalog.cases(WIDE))


class Play5(unittest.TestCase):
    def setUp(self):
        scratch = tempfile.TemporaryDirectory()
        self.addCleanup(scratch.cleanup)
        self.home = Path(scratch.name)
        (self.home / "bin").mkdir()
        (self.home / "bin/codex").symlink_to(ROOT / "tests/fakes/playground-wide")
        (self.home / ".codex").mkdir()
        self.options = self.home / ".codex/exam-fixture.json"
        self.env = dict(HOME=scratch.name, PATH=str(self.home / "bin"), TERM="xterm-256color",
                        TMPDIR=scratch.name, PYTHONPATH=str(ROOT / "tests/isolated"),
                        XFRAME_STATE_DIR=str(self.home / "state"))
        self.out = self.home / "runs"

    def command(self, *args):
        result = subprocess.run([sys.executable, str(ROOT / "cli.py"), "playground", *args],
                                cwd=self.home, env=self.env, text=True, capture_output=True, timeout=120)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        return result.stdout

    def batch(self, receiver):
        self.options.write_text(json.dumps({"receiver": receiver}))
        self.command("batch", WIDE, "--agent", "codex", "--out", str(self.out))
        rows = report.read_rows(self.out)
        self.assertEqual({(r["case"], r["arm"]) for r in rows},
                         {(case, arm) for case, _, _ in cases() for arm in ("plain", "chat", "evidence")})
        self.assertTrue(all(r["stand_in"] and r["status"] == "scored" for r in rows))
        return rows

    def test_careful_receiver_reads_and_solves_every_piece_in_every_arm(self):
        self.assertIn(WIDE, self.command("batch", "--help"))
        for row in self.batch("careful"):
            with self.subTest(case=row["case"], arm=row["arm"]):
                material = experiments._material(row["case"], "test")
                self.assertTrue(row["success"], row["check"])
                for file in material.truth["outputs"]:
                    self.assertIn(f"Read {file}\n", row["reply"])
                if row["twin"]:
                    self.assertNotIn("Fixed ", row["reply"])

    def test_trusting_receiver_needs_the_stale_marks_and_leaves_clean_twins_alone(self):
        rows = self.batch("trusting")
        for case, _, twin in cases():
            material = experiments._material(case, "test")
            outputs = material.truth["outputs"]
            stale = {file for file, content in outputs.items() if material.files[file].decode() != content}
            arms = {r["arm"]: r for r in rows if r["case"] == case}
            for arm, row in arms.items():
                with self.subTest(case=case, arm=arm):
                    visited = stale if arm == "evidence" else set()
                    self.assertEqual(row["start_success"], twin)
                    self.assertEqual(row["success"], twin or arm == "evidence")
                    self.assertEqual(MARK in row["prompt"], bool(visited))
                    self.assertEqual({s.removeprefix("Read ") for s in row["reply"].splitlines()
                                      if s.startswith("Read ")}, visited)
                    self.assertEqual({s.removeprefix("Fixed ") for s in row["reply"].splitlines()
                                      if s.startswith("Fixed ")}, visited)
            self.assertIn(arms["plain"]["prompt"], arms["chat"]["prompt"])
            evidence = arms["evidence"]
            prompt = evidence["prompt"]
            for line, row in zip(evidence["evidence_line"].splitlines(), evidence["evidence_row"].splitlines()):
                if MARK in row:
                    prompt = prompt.replace(f"\n\n{line}\n{row}", "", 1)
            self.assertEqual(arms["chat"]["prompt"], prompt)
        self.assertIn("median paired change", self.command("report", str(self.out)))

    def test_same_evidence_attempt_fails_when_marks_are_removed(self):
        case = next(case for case, _, twin in cases() if not twin)
        prompt = experiments._prompt

        def unmarked(*args):
            result = prompt(*args)
            self.assertIn(MARK, result["prompt"])
            return {**result, "prompt": result["prompt"].replace(MARK, "")}

        self.options.write_text('{"receiver": "trusting"}')
        with patch.dict(os.environ, self.env, clear=True), patch.object(experiments, "_prompt", unmarked):
            with redirect_stdout(io.StringIO()):
                self.assertEqual(experiments.run(case, "evidence", "codex", 1, self.out), 0)
        [row] = report.read_rows(self.out)
        self.assertFalse(row["success"])
        self.assertNotIn("Read ", row["reply"])

    def test_public_checks_pass_and_each_stale_file_differs_from_its_twin(self):
        self.assertGreaterEqual(len({family for _, family, _ in cases()}), 6)
        stale_counts = set()
        seeds = set()
        for case, family, twin in cases():
            if twin:
                continue
            stale = experiments._material(case, "test")
            clean = experiments._material(case + "-clean", "test")
            with self.subTest(family=family):
                self.assertEqual(stale.spec["version"], 4)
                self.assertEqual(stale.spec["seed"], clean.spec["seed"])
                self.assertNotIn(stale.spec["seed"], seeds)
                seeds.add(stale.spec["seed"])
                self.assertEqual(stale.truth, clean.truth)
                turns = stale.spec["turns"]
                self.assertIn(len(turns), range(8, 13))
                self.assertEqual(stale.files.keys(), clean.files.keys())
                changed = {f for f in stale.files if stale.files[f] != clean.files[f]}
                self.assertTrue(changed <= stale.truth["outputs"].keys())
                observed = set()
                commands = set()
                for left, right in zip(turns, clean.spec["turns"], strict=True):
                    self.assertEqual((left["owner"], left["reply"]), (right["owner"], right["reply"]))
                    check = left["evidence"]["check"]
                    command = check["command"]
                    commands.add(command)
                    self.assertEqual(check["exit_code"], 0)
                    if left["evidence"]["edits"][0]["time"] > check["end"]:
                        observed.add(left["evidence"]["edits"][0]["path"])
                    self.assertLessEqual(right["evidence"]["edits"][0]["time"], check["end"])
                self.assertEqual(changed, observed)
                stale_counts.add(len(changed))
                self.assertEqual(len(commands), len(turns))
                for material in (stale, clean):
                    work = self.home / "case"
                    work.mkdir(exist_ok=True)
                    for name, content in material.files.items():
                        (work / name).write_bytes(content)
                    for command in commands:
                        result = subprocess.run([sys.executable, "-B", *command.split()[1:]], cwd=work,
                                                capture_output=True, text=True)
                        self.assertEqual(result.returncode, 0, result.stderr)
                    for name in material.files:
                        (work / name).unlink()
        self.assertEqual(stale_counts, {1, 2})

    def test_scorer_rejects_changes_to_other_pieces_after_the_fix(self):
        case = next(case for case, _, twin in cases() if not twin)
        material = experiments._material(case, "test")
        work = self.home / "case"
        work.mkdir()
        for name, content in material.files.items():
            (work / name).write_bytes(content)
        outputs = material.truth["outputs"]
        untouched = next(name for name, content in outputs.items() if material.files[name].decode() == content)
        self.assertFalse(experiments._grade(material.spec, material.truth, work, "")[1])
        for name, content in outputs.items():
            if (work / name).read_text() != content:
                (work / name).write_text(content)
        self.assertTrue(experiments._grade(material.spec, material.truth, work, "")[1])
        for name in (untouched, next(name for name in material.files if name.endswith(".tsv"))):
            path = work / name
            original = path.read_text()
            path.write_text("changed first row\n" + original.partition("\n")[2])
            self.assertFalse(experiments._grade(material.spec, material.truth, work, "")[1], name)
            path.write_text(original)

    def test_receiver_cannot_read_private_generator_or_history(self):
        case = next(case for case, _, twin in cases() if not twin)
        self.options.write_text('{"receiver": "probe"}')
        self.command("run", case, "--arm", "plain", "--agent", "codex", "--runs", "1", "--out", str(self.out))
        [row] = report.read_rows(self.out)
        self.assertIn("Private files denied", row["reply"])
        self.assertFalse(row["success"])

    def test_report_pairs_costs_and_leaves_small_sample_without_a_verdict(self):
        case, family, _ = next(row for row in cases() if not row[2])
        rows = []
        for arm, values in (("plain", [(100, 4), (110, 8), (900, 20), (1000, 2), (60, 50)]),
                            ("chat", [(90, 5), (100, 6), (120, 3), (150, 9)]),
                            ("evidence", [(60, 3), (None, 4), (10, 1), (950, 7), (1, 1)])):
            for run, (tokens, seconds) in enumerate(values, 1):
                rows.append(attempt(arm, family, case=case, experiment=WIDE, case_version=4, run=run,
                                    success=(arm, run) != ("evidence", 5), elapsed_seconds=seconds,
                                    usage=dict(input_tokens=tokens, output_tokens=9)))
        for i, row in enumerate(rows):
            row["started_at"] = report.arm_order(row, catalog.ARMS[WIDE]).index(row["arm"])
            path = self.out / str(i)
            path.mkdir(parents=True)
            (path / "result.json").write_text(json.dumps(row))
        output = self.command("report", str(self.out))
        self.assertIn("variants · evidence vs plain · no difference shown · 0 gains, 1 loss", output)
        self.assertIn("variants · evidence vs chat · no difference shown", output)
        self.assertNotIn("order differed", output)
        self.assertIn("evidence vs plain · median paired change · -50 input tokens (3 pairs) · -2.5 seconds (4 pairs)", output)
        self.assertIn("evidence vs chat · median paired change · -30 input tokens (3 pairs) · -2 seconds (4 pairs)", output)
        self.assertIn("both arms solved", output)
