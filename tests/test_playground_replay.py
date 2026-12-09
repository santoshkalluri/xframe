"""Exercise the same scorer as 'playground regress', including believable wrong inputs."""
from contextlib import redirect_stdout
import io
import json
import os
from pathlib import Path
import runpy
import shutil
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from playground import replay


class ReplayGate(unittest.TestCase):
    def test_offline_boundary_survives_exec(self):
        child = ("import socket\ntry: socket.socket(socket.AF_INET6)\n"
                 "except PermissionError: print('blocked')")
        parent = ("import subprocess,sys\nfrom playground.offline import restrict_sockets\n"
                  "restrict_sockets()\nsubprocess.run([sys.executable,'-c',sys.argv[1]],check=True)")
        result = subprocess.run([sys.executable, "-c", parent, child], cwd=replay.ROOT,
                                capture_output=True, check=True, text=True)
        self.assertEqual(result.stdout.strip(), "blocked")

    def test_pinned_cases_and_known_bad_inputs(self):
        pristine = io.StringIO()
        with redirect_stdout(pristine):
            self.assertEqual(replay.regress(), 0, pristine.getvalue())
        self.assertEqual(pristine.getvalue().splitlines(), [f"pass {name}" for name in replay.case_names()])

        # Only the stream or scripted owner actions change. Real adapters, actual output,
        # expected answers, comparator and command exit status all follow the normal path.
        observe = replay.observe

        def with_bad_input(name, case):
            return observe(name, {**case, **case["bad"]})

        failures = io.StringIO()
        with patch.object(replay, "observe", with_bad_input), redirect_stdout(failures):
            self.assertEqual(replay.regress(), 1)
        rows = failures.getvalue().splitlines()
        self.assertEqual([row.split()[:2] for row in rows], [["fail", name] for name in replay.case_names()], rows)

    def test_update_accepts_one_difference_in_a_copy(self):
        with tempfile.TemporaryDirectory() as tmp:
            cases = Path(tmp) / "cases"
            for name in ("evidence", "review"):
                shutil.copytree(replay.CASES / name, cases / name)
            expected = cases / "evidence/expected.json"
            other = cases / "review/expected.json"
            before = other.read_bytes()
            correct = json.loads(expected.read_text())
            expected.write_text(json.dumps({**correct, "saved_line": "stale fixture"}))
            output = io.StringIO()
            with patch.object(replay, "CASES", cases), redirect_stdout(output):
                self.assertEqual(replay.regress("evidence"), 0)
                self.assertEqual(replay.regress("../review"), 1)
            self.assertEqual(correct, json.loads(expected.read_text()))
            self.assertEqual(before, other.read_bytes())
            self.assertIn('-  "saved_line": "stale fixture"', output.getvalue())
            self.assertIn('+  "saved_line": "you asked for a check', output.getvalue())

    def test_reported_commands_stay_inert(self):
        case = json.loads((replay.CASES / "evidence/case.json").read_text())
        with tempfile.TemporaryDirectory() as tmp:
            marker = Path(tmp) / "must-not-be-created"
            for event in case["turns"][0]["events"][:2]:
                event["params"]["item"]["command"] = f"touch {marker}"
            result = replay.observe("evidence", case)
            self.assertFalse(marker.exists())
            self.assertEqual(result["checks"], [[0, False]])
            self.assertEqual(result["files"], [["note.txt", "changed"]])

    def test_new_variant_reuses_driver_and_creates_expectation_only_on_update(self):
        with tempfile.TemporaryDirectory() as tmp:
            cases = Path(tmp)
            variant = cases / "second-evidence-case"
            variant.mkdir()
            case = json.loads((replay.CASES / "evidence/case.json").read_text())
            (variant / "case.json").write_text(json.dumps({**case, "driver": "evidence"}))
            output = io.StringIO()
            with patch.object(replay, "CASES", cases), redirect_stdout(output):
                self.assertEqual(replay.regress(), 1)
                self.assertFalse((variant / "expected.json").exists())
                self.assertEqual(replay.regress(variant.name), 0)
            expected = json.loads((variant / "expected.json").read_text())
            self.assertEqual(expected["checks"], [[0, True]])
            self.assertIn("updated second-evidence-case", output.getvalue())


    def test_merged_replay_receipts(self):
        case = json.loads((replay.CASES / "catchup/case.json").read_text())
        actual = replay.observe("catchup", case)
        expected = json.loads((replay.CASES / "catchup/expected.json").read_text())
        self.assertEqual(actual, expected)
        self.assertEqual(actual["kept"], [])      # a hand-over that carries no rule shows no rule row

    def test_replay_waits_for_probe_exit(self):
        real_run = subprocess.run

        def until_exit(*args, **kwargs):
            self.assertIsNone(kwargs.get("timeout"), "a slow case must finish on its exit event")
            return real_run(*args, **kwargs)

        case = json.loads((replay.CASES / "evidence/case.json").read_text())
        with self.subTest("probe exit"), patch.object(subprocess, "run", until_exit):
            self.assertEqual(replay.observe("evidence", case)["checks"], [[0, True]])
            truncated = json.loads((replay.CASES / "reopen/case.json").read_text())
            truncated["turns"][-1] = {"agent": "codex", "events": []}
            self.assertEqual(replay.observe("reopen", truncated)["outcomes"][-1], "crashed")

        # The receiver can emit the entire stream before the reader saves a single row.
        with self.subTest("tool completion"), tempfile.TemporaryDirectory() as tmp:
            with patch.dict(os.environ, XFRAME_REPLAY_WORK=tmp, XFRAME_REPLAY_INPUT=tmp + "/streams.json"):
                with patch.object(sys, "path", sys.path.copy()):
                    stand_in = runpy.run_path(str(replay.ROOT / "tests/fakes/replay-agent"))
                packets = list(stand_in["packets"](case["turns"][0], "session", "turn"))
            completion = packets[1]["params"]["item"]
            self.assertLess(completion["completedAtMs"], (Path(tmp) / "note.txt").stat().st_ctime_ns // 10**6)

    def test_reopen_rejects_first_line_archive(self):
        # Apply the tester's renderer change only in a fresh replay process.
        script = """
import inspect, json, sys
from playground import replay
import scrollback
source = inspect.getsource(scrollback.render)
old = 'say(data.get("text", ""))'
assert source.count(old) == 1
exec(source.replace(old, 'say(data.get("text", "").partition(chr(10))[0])'), vars(scrollback))
print(json.dumps(replay.run_probe("reopen", json.load(sys.stdin))))
"""
        directory = replay.CASES / "reopen"
        observed = subprocess.run([sys.executable, "-c", script], input=(directory / "case.json").read_text(),
                                  cwd=replay.ROOT, capture_output=True, text=True, check=True)
        archive = json.loads(observed.stdout)["archive"]
        expected = json.loads((directory / "expected.json").read_text())["archive"]
        self.assertNotEqual(archive, expected, "first-line-only archive passed reopen")
        self.assertIn("Resumed from the saved checkpoint.", archive)
        self.assertNotIn("The next note is ready.", archive)
        self.assertIn("The next note is ready.", expected)


if __name__ == "__main__":
    unittest.main()
