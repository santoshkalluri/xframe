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
