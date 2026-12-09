"""Compare saved playground attempts without launching an agent."""

import io
import json
from contextlib import redirect_stdout
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest

from helpers import ROOT
from playground import report


def attempt(arm, variant="missed", **changes):
    return {
        "experiment": "export-order", "case": "export-order", "variant": variant,
        "fixture": f"source-{variant}", "build": "build-a", "runtime_build": "runtime-a", "arm": arm,
        "agent": "codex", "model": "exam-model", "effort": "medium",
        "budget": {"turns": 1, "wall_seconds": 180}, "seed": 0, "run": 1,
        "stand_in": False, "status": "scored", "success": arm == "catchup",
        "elapsed_seconds": 3.0, "error": None, "started_at": 10,
        "usage": {"input_tokens": 80, "cached_input_tokens": 10, "output_tokens": 20},
        **changes,
    }


def pair(variant, **changes):
    baseline = attempt("plain", variant, **changes)
    treatment = attempt("catchup", variant, **changes)
    first, _ = report.arm_order(treatment, ("plain", "catchup"))
    for row in (baseline, treatment):
        row["started_at"] = 100 if row["arm"] == first else 200
    return [baseline, treatment]


class ReportTest(unittest.TestCase):
    def test_costs_count_missing_values_and_invalid_attempts(self):
        with TemporaryDirectory() as folder:
            rows = [attempt("plain", elapsed_seconds=1.0), attempt("plain", run=2, elapsed_seconds=5.0,
                    usage={"input_tokens": None, "output_tokens": 4}),
                    attempt("plain", run=3, status="error", success=None, elapsed_seconds=None,
                            error="sign-in required")]
            for i, row in enumerate(rows):
                path = Path(folder, str(i))
                path.mkdir()
                (path / "result.json").write_text(json.dumps(row))
            output = io.StringIO()
            with redirect_stdout(output):
                self.assertEqual(report.report(Path(folder)), 0)
            text = output.getvalue()
            self.assertIn("median tokens", text)
            self.assertIn("sign-in required", text)
            self.assertRegex(text, r"export-order\s+plain\s+3\s+0\s+1\s+3\s+unknown")
            self.assertIn("no difference shown", text)

    def test_only_independent_live_matched_variants_support_a_verdict(self):
        rows = [row for i in range(120) for row in pair(str(i))]
        self.assertIn("catchup improved", report.comparison(rows, "catchup"))
        many_repeats = [row for i in range(120) for row in pair("same", run=i + 1)]
        for dataset in (many_repeats, [dict(r, stand_in=True) for r in rows],
                        [dict(r, fixture=r["fixture"] + r["arm"]) for r in rows],
                        [dict(r, started_at=1) for r in rows],
                        [dict(r, success=False) for r in rows]):
            with self.subTest():
                self.assertIn("no difference shown", report.comparison(dataset, "catchup"))

    def test_unreadable_result_and_empty_folder_are_reported(self):
        with TemporaryDirectory() as folder, redirect_stdout(io.StringIO()) as output:
            self.assertEqual(report.report(Path(folder)), 1)
            path = Path(folder, "attempt")
            path.mkdir()
            (path / "result.json").write_text('{"case":')
            with self.assertRaisesRegex(ValueError, "attempt/result.json"):
                report.report(Path(folder))
            self.assertIn("No saved runs", output.getvalue())


    def test_stray_attempts_leave_complete_pairs_decisive(self):
        rows = [row for i in range(40) for row in pair(str(i))]
        clean = report.comparison(rows, "catchup")
        self.assertIn("catchup improved", clean)
        for stray in ([attempt("plain", "extra")],
                      [attempt("catchup", "extra", status="error", success=None, error="crash")]):
            self.assertEqual(report.comparison(rows + stray, "catchup").splitlines(),
                             [clean, "catchup vs plain · 1 unmatched or invalid attempt"])
        duplicate = report.comparison(rows + [rows[0]], "catchup")
        self.assertIn("39 gains", duplicate)
        self.assertIn("3 unmatched or invalid attempts", duplicate)


if __name__ == "__main__":
    unittest.main()
