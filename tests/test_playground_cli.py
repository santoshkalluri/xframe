"""Public command proof in a disposable home, using both native CLI stand-ins."""

import json
from pathlib import Path
import subprocess
import sys
import time
from tempfile import TemporaryDirectory
import unittest


ROOT = Path(__file__).resolve().parents[1]


class PlaygroundCLI(unittest.TestCase):
    def setUp(self):
        self.tmp = TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.home = Path(self.tmp.name)
        self.output = self.home / "runs"
        bin_dir = self.home / "bin"
        bin_dir.mkdir()
        for name in ("claude", "codex"):
            (bin_dir / name).symlink_to(ROOT / "tests/fakes/playground-agent")
            (self.home / ("." + name)).mkdir()
        self.env = {"HOME": str(self.home), "PATH": f"{bin_dir}:/usr/bin:/bin",
                    "TERM": "xterm-256color", "PYTHONPATH": str(ROOT / "tests/isolated"),
                    "XFRAME_STATE_DIR": str(self.home / "state"), "LANG": "C.UTF-8"}

    def command(self, *args):
        return subprocess.run([sys.executable, str(ROOT / "cli.py"), *args],
                              cwd=self.home, env=self.env, text=True, capture_output=True, timeout=90)

    def test_runs_and_report_across_process_restarts(self):
        for agent in ("claude", "codex"):
            for arm in ("catchup", "plain"):
                result = self.command("playground", "run", "export-order", "--arm", arm,
                                      "--agent", agent, "--runs", "1", "--out", str(self.output))
                self.assertEqual(result.returncode, 0, result.stderr + result.stdout)
        rows = [json.loads(p.read_text()) for p in self.output.glob("*/result.json")]
        self.assertEqual({(r["arm"], r["agent"], r["stand_in"], r["success"]) for r in rows},
                         {(arm, agent, True, arm == "catchup")
                          for arm in ("plain", "catchup") for agent in ("claude", "codex")})
        table = self.command("playground", "report", str(self.output))
        self.assertEqual(table.returncode, 0, table.stderr)
        self.assertIn("no difference shown", table.stdout)
        self.assertIn("median tokens", table.stdout)
        self.assertFalse((self.home / "state").exists())

    def test_rejects_global_database_before_opening_it(self):
        db = self.home / "private.sqlite"
        result = self.command("--db", str(db), "playground", "regress")
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("own private database", result.stderr)
        self.assertFalse(db.exists())

    def test_restart_preserves_another_active_attempt(self):
        waiting = self.home / "waiting-bin"
        waiting.mkdir()
        (waiting / "codex").symlink_to(ROOT / "tests/fakes/playground-wait")
        args = ("playground", "run", "export-order", "--arm", "plain", "--agent", "codex",
                "--runs", "1", "--out", str(self.output))
        env = dict(self.env, PATH=f"{waiting}:{self.env['PATH']}", TMPDIR=str(self.home))
        env["OPENAI_API_KEY"] = "dummy-test-key"
        proc = subprocess.Popen([sys.executable, str(ROOT / "cli.py"), *args], cwd=self.home, env=env)
        try:
            deadline = time.monotonic() + 15
            while not list(self.home.glob("xframe-exam-*/workspace/waiting")):
                self.assertFalse(list(self.output.glob("*/result.json")), "unfinished result was published")
                self.assertIsNone(proc.poll())
                self.assertLess(time.monotonic(), deadline)
                time.sleep(.01)
            [active] = self.output.iterdir()
            self.assertEqual(self.command(*args).returncode, 0)
            self.assertTrue(active.is_dir())
            self.assertFalse((active / "result.json").exists())
        finally:
            proc.terminate()
            proc.wait(timeout=10)
        self.assertEqual(self.command(*args).returncode, 0)
        self.assertFalse(active.exists())
        self.assertEqual(len(list(self.output.glob("*/result.json"))), 2)
