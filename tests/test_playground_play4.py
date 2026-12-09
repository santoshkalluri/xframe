"""Checks for the paired verdict, reply instructions and invalid-slot handling."""
import io
import itertools
import json
import os
import tempfile
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from unittest.mock import patch

from helpers import ROOT
from playground import catalog, experiments, report
from test_playground_report import pair


def paired_results(gains, losses, ties):
    rows = []
    for i, change in enumerate([1] * gains + [-1] * losses + [0] * ties):
        for row in pair(str(i)):
            row["success"] = change == (1 if row["arm"] == "catchup" else -1)
            rows.append(row)
    return rows


class Paired(unittest.TestCase):
    def test_exact_p_against_all_coin_flips(self):
        for n in range(11):
            flips = list(itertools.product((0, 1), repeat=n))
            for gains in range(n + 1):
                extreme = sum(abs(2 * sum(bits) - n) >= abs(2 * gains - n) for bits in flips)
                self.assertEqual(report.sign_p(gains, n - gains), extreme / len(flips))

    def test_newcombe_table_iii(self):
        # Newcombe (1998), paired data, Table III, method 10. Includes negative
        # correlation, positive correlation with the correction, and a zero margin.
        for cells, bounds in [((36, 12, 2, 0), (.0569, .3404)),
                              ((20, 12, 2, 16), (.0562, .3292)),
                              ((36, 14, 0, 0), (.1528, .4167)),
                              ((0, 30, 0, 0), (.8395, 1.))]:
            for actual, expected in zip(report.paired_interval(*cells), bounds):
                self.assertAlmostEqual(actual, expected, places=4)

    def test_verdict_and_comparison_level(self):
        for gains, losses, ties, k, verdict in (
                (9, 0, 3, 1, "catchup improved"), (0, 11, 1, 1, "catchup declined"),
                (6, 0, 6, 1, "catchup improved"), (6, 0, 6, 3, "no difference shown"),
                (6, 0, 34, 1, "catchup improved"), (6, 0, 35, 1, "no difference shown")):
            self.assertTrue(report.comparison(paired_results(gains, losses, ties), "catchup",
                                              comparisons=k).startswith(verdict))
        self.assertIn("no discordant pair", report.comparison(paired_results(0, 0, 12), "catchup"))

    def test_repeat_votes_and_twin_names(self):
        rows = pair("seats", run=1) + pair("seats", run=2)
        for row in rows[2:]:
            row["success"] = not row["success"]
        rows += pair("paths", run=1) + pair("paths", run=2)
        text = report._comparison(rows, "catchup", "plain", 1, replay=False, twin=True)
        self.assertIn("1 gain, 0 losses, 1 tie", text)
        self.assertIn("paired change +50%", text)
        self.assertIn("p=1.0", text)
        self.assertIn("paths, seats", text)
        self.assertIn("repeats", text)

    def test_case_versions_never_pool(self):
        with tempfile.TemporaryDirectory() as folder, redirect_stdout(io.StringIO()) as screen:
            for i, row in enumerate(paired_results(10, 0, 0)):
                row.update(case_version=2 if i < 10 else 3)
                path = Path(folder, str(i))
                path.mkdir()
                (path / "result.json").write_text(json.dumps(row))
            self.assertEqual(report.report(folder), 0)
            self.assertEqual(screen.getvalue().count("5 gains"), 2)
            self.assertNotIn("catchup improved", screen.getvalue())


class Receiver(unittest.TestCase):
    def test_reply_instruction_in_every_delivered_arm(self):
        with tempfile.TemporaryDirectory() as temp:
            work = Path(temp)
            for experiment, arms in catalog.ARMS.items():
                for case, _, _ in catalog.cases(experiment):
                    material = experiments._material(case, "test")
                    spec = material.spec
                    for arm in arms:
                        prompt = experiments._prompt(":memory:", work, "codex", arm, spec)["prompt"]
                        self.assertIn("\n\nYour reply to the owner", prompt, (case, arm))
                        self.assertIn("last line", prompt)
                        self.assertIn("Never write this line into a file.", prompt)
                        self.assertEqual(spec["version"], 4 if experiment == "evidence-wide" else 3)
                    if spec["scorer"] == "file-content":
                        answer = work / spec["file"]
                        answer.write_text(material.truth["content"] + "done: yes\n")
                        self.assertFalse(experiments._grade(spec, material.truth, work, "")[1])


class BatchErrors(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        home = Path(temp.name)
        (home / "bin").mkdir()
        (home / "bin/codex").symlink_to(ROOT / "tests/fakes/playground-agent")
        (home / "private-note").write_text("private")
        (home / ".codex").mkdir()
        self.fixture = home / ".codex/exam-fixture.json"
        self.out = home / "results"
        env = patch.dict(os.environ, dict(HOME=temp.name, PATH=str(home / "bin"),
                                          TERM="xterm-256color", XFRAME_STATE_DIR=str(home / "state")), clear=True)
        env.start()
        self.addCleanup(env.stop)
        for p in (patch.object(catalog, "cases", return_value=[("export-order", None, False),
                                                               ("export-order-stated", None, True)]),
                  patch.dict(experiments.BUDGET, wall_seconds=1)):
            p.start()
            self.addCleanup(p.stop)

    def batch(self, **options):
        self.fixture.write_text(json.dumps(options))
        with redirect_stdout(io.StringIO()) as output:
            code = experiments.batch("catchup", "codex", self.out)
        rows = sorted(report.read_rows(self.out), key=lambda r: r["started_at"])
        return code, rows, output.getvalue()

    def test_timeout_retried_at_end(self):
        code, rows, output = self.batch(slow_turns=[1])
        self.assertEqual(code, 0, output)
        self.assertEqual([r["status"] for r in rows], ["error"] + ["scored"] * 4)
        self.assertIn("exam time limit", rows[0]["error"])
        self.assertIsNone(rows[0]["score"])
        self.assertEqual((rows[0]["case"], rows[0]["arm"]), (rows[-1]["case"], rows[-1]["arm"]))
        self.assertEqual(len(self.batch()[1]), len(rows))

    def test_second_timeout_exhausts_slot(self):
        code, rows, output = self.batch(slow_turns=[1, 5])
        self.assertEqual(code, 2, output)
        self.assertIn("still invalid after one retry", output)
        self.assertEqual([r["status"] for r in rows], ["error"] + ["scored"] * 3 + ["error"])
        self.assertEqual(len(self.batch()[1]), len(rows))

    def test_only_consecutive_tool_failures_stop(self):
        code, rows, output = self.batch(blocked_turns=[1, 3, 4])
        self.assertEqual(code, 2, output)
        self.assertEqual([r["status"] for r in rows], ["error", "scored", "error", "error"])
        self.assertIn("tools could not start", output.splitlines()[-1])
