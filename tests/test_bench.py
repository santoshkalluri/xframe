"""Exercise the public CLI across process restarts using a temporary database."""

import json
import subprocess
import tempfile
import unittest
from pathlib import Path

BENCH = Path(__file__).resolve().parents[1] / "xframe"


class WorkerBenchmarkTest(unittest.TestCase):
    def test_independent_prediction_and_citation_scores(self):
        with tempfile.TemporaryDirectory() as folder:
            command = [str(BENCH), "--json", "--db", str(Path(folder) / "test.db")]

            def run(*args):
                return json.loads(subprocess.check_output([*command, *args], text=True))

            for case, color, quote, supported in [
                ("a", "green", "settings.after=green", False),
                ("b", "blue", "worker.after=blue", True),
            ]:
                with self.subTest(case=case):
                    packet = run("start", "--case", case, "--agent", "script", "--config", "test")
                    trial = packet["run_id"]
                    observation = run("observe", trial, "--prediction", "blue")
                    self.assertEqual(observation["stage"], "submit")
                    self.assertEqual(run("observe", trial, "--prediction", "blue"), observation)
                    result = run("submit", trial, "--answer", color, "--quote", quote)
                    self.assertEqual(result["scores"], {
                        "prediction_correct": color == "blue",
                        "observed_answer_correct": True,
                        "citation_supports_answer": supported,
                    })
                    self.assertEqual(run("show", trial)["scores"], result["scores"])
            run("start", "--case", "a", "--agent", "script", "--config", "test")
            run("start", "--case", "a", "--agent", "other", "--config", "fresh")
            rows = run("compare")
            self.assertEqual(len(rows), 3)
            a, b = [next(r for r in rows if r["case"] == c and r["agent"] == "script") for c in ("a", "b")]
            self.assertEqual((a["started"], a["scored"], a["pending"], a["citation"]), (2, 1, 1, 0))
            self.assertEqual((b["started"], b["answer"], b["citation"]), (1, 1, 1))
            self.assertNotEqual(a["fixture"], b["fixture"])
            self.assertEqual(a["fixture"], next(r["fixture"] for r in rows if r["agent"] == "other"))
