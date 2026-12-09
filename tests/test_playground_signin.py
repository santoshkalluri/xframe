"""Exercise the public batch command with generated homes and offline agent programs."""
import json
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[1]
CONFIG = {"claude": "CLAUDE_CONFIG_DIR", "codex": "CODEX_HOME"}
MODELS = {"claude": "claude-opus-5-5", "codex": "gpt-6.2-astra"}


class PlaygroundSignIn(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.home = self.root / "user"
        self.bin = self.root / "bin"
        self.bin.mkdir()
        self.out = self.root / "runs"
        self.env = dict(HOME=str(self.home), PATH=str(self.bin), TERM="xterm-256color",
                        PYTHONPATH=str(ROOT / "tests/isolated"), XFRAME_STATE_DIR=str(self.root / "state"))
        for agent in CONFIG:
            (self.bin / agent).symlink_to(ROOT / "tests/fakes/playground-agent")
            folder = self.home / ("." + agent)
            folder.mkdir(parents=True)
            (folder / "exam-fixture.json").write_text("{}")
        (self.home / "private-note").write_text("private")

    def command(self, *args):
        return subprocess.run([sys.executable, str(ROOT / "cli.py"), "playground", *args], env=self.env,
                              cwd=self.root, capture_output=True, text=True, timeout=30)

    def batch(self, agent, *args, runs=1, arm="plain"):
        return self.command("run", "export-order", "--arm", arm, "--agent", agent, "--runs", str(runs),
                            "--out", str(self.out), *args)

    def rows(self):
        return [json.loads(path.read_text()) for path in self.out.glob("*/result.json")]

    def test_own_signin_flags_and_private_home(self):
        for agent, variable in CONFIG.items():
            with self.subTest(agent=agent):
                folder = self.home / ("." + agent)
                if agent == "claude":
                    override = self.home / "custom config"
                    folder.rename(override)
                    folder = override
                    self.env[variable] = str(folder)
                result = self.batch(agent)
                self.assertEqual(result.returncode, 0, result.stderr + result.stdout)
                first = result.stdout.splitlines()[0]
                for word in (agent, MODELS[agent], "medium", "1 run", str(self.out),
                             "your own sign-in: this uses your plan's limits"):
                    self.assertIn(word, first)
                [log] = (json.loads(line) for line in (folder / "exam-log").read_text().splitlines())
                self.assertTrue(log["private_note_denied"])
                self.assertNotEqual(log["home"], str(self.home))
                self.assertFalse(Path(log["home"]).exists())
                argv = log["argv"]
                if agent == "claude":
                    self.assertIn("--no-session-persistence", argv)
                    self.assertIn("--strict-mcp-config", argv)
                    for key, value in (("--tools", "Read,Edit,Write,Bash"), ("--allowedTools", "Read,Edit,Write,Bash"),
                                       ("--setting-sources", "")):
                        self.assertEqual(argv[argv.index(key) + 1], value)
                else:
                    for flag in ("--ephemeral", "--ignore-user-config", "project_doc_max_bytes=0", "features.hooks=false"):
                        self.assertIn(flag, argv)
                [row] = [r for r in self.rows() if r["agent"] == agent]
                self.assertEqual((row["sign_in"], row["model"], row["reported_model"], row["effort"]),
                                 ("own sign-in", MODELS[agent], MODELS[agent], "medium"))

    def test_options_reach_agent_and_mismatch_is_invalid(self):
        for agent in CONFIG:
            with self.subTest(agent=agent):
                folder = self.home / ("." + agent)
                if agent == "codex":
                    override = self.home / "custom codex"
                    folder.rename(override)
                    folder = override
                    self.env["CODEX_HOME"] = str(folder)
                result = self.batch(agent, "--model", "exam-choice", "--effort", "high")
                self.assertEqual(result.returncode, 0, result.stderr)
                [row] = [r for r in self.rows() if r["agent"] == agent]
                argv = json.loads((folder / "exam-log").read_text())["argv"]
                self.assertIn('model_reasoning_effort="high"' if agent == "codex" else "high", argv)
                self.assertEqual((row["model"], row["reported_model"], row["effort"]), ("exam-choice", "exam-choice", "high"))
                (folder / "exam-fixture.json").write_text('{"model":"wrong"}')
                self.assertEqual(self.batch(agent).returncode, 2)
                [bad] = [r for r in self.rows() if r["agent"] == agent and r["status"] == "error"]
                self.assertEqual(bad["reported_model"], "wrong")
                self.assertIsNone(bad["score"])

    def test_first_plan_error_stops_reservations(self):
        for agent, error in (("claude", "rate_limit_error"), ("codex", "insufficient_quota")):
            folder = self.home / ("." + agent)
            (folder / "exam-fixture.json").write_text(json.dumps({"second_error": error}))
            result = self.batch(agent, runs=4)
            self.assertEqual(result.returncode, 2, result.stdout)
            name = "Claude Code" if agent == "claude" else "Codex"
            self.assertEqual(result.stdout.splitlines()[-1], f"{name} reached a plan limit after 1 attempt finished.")
            self.assertEqual(sorted(r["status"] for r in self.rows() if r["agent"] == agent), ["error", "scored"])
            self.assertEqual(len((folder / "exam-log").read_text().splitlines()), 2)
            self.assertEqual(len(list(self.out.iterdir())), len(self.rows()))

    def assert_setup_message(self, agent, command):
        result = self.batch(agent)
        self.assertEqual(result.returncode, 2)
        self.assertEqual(len((result.stdout + result.stderr).splitlines()), 1)
        self.assertIn(command, result.stderr)
        self.assertFalse(list(self.out.glob("*")))
        self.assertFalse((self.home / ("." + agent) / "exam-log").exists())

    def test_signin_lost_after_status_check(self):
        folder = self.home / ".codex"
        (folder / "exam-fixture.json").write_text('{"first_error":"not signed in"}')
        result = self.batch("codex", runs=3)
        self.assertEqual(result.returncode, 2)
        self.assertEqual(result.stdout.splitlines()[-1], "Codex needs you to sign in again after 0 attempts finished.")
        [row] = self.rows()
        self.assertEqual(row["status"], "error")
        self.assertEqual(list(self.out.iterdir()), [self.out / row["run_id"]])

    def test_signed_out_before_any_attempt(self):
        for agent, login in (("claude", "claude auth login"), ("codex", "codex login")):
            (self.home / ("." + agent) / "exam-fixture.json").write_text('{"signed_out":true}')
            self.assert_setup_message(agent, login)

    def test_missing_program_before_any_attempt(self):
        for agent, package in (("claude", "@anthropic-ai/claude-code"), ("codex", "@openai/codex")):
            (self.bin / agent).unlink()
            self.assert_setup_message(agent, "npm install -g " + package)

    def test_api_key_and_matching_rule(self):
        folder = self.home / ".codex"
        for options in ([], ["--model", "model-b"], ["--effort", "high"]):
            result = self.batch("codex", *options, arm="catchup")
            self.assertEqual(result.returncode, 0, result.stderr)
        self.env["OPENAI_API_KEY"] = "dummy-test-key"
        (folder / "exam-fixture.json").write_text('{"signed_out":true}')
        result = self.batch("codex")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("api key", result.stdout.splitlines()[0])
        self.assertEqual(len((folder / "exam-log").read_text().splitlines()), 3)
        self.assertEqual({r["sign_in"] for r in self.rows()}, {"api key", "own sign-in"})
        self.assertEqual({r["run"] for r in self.rows()}, {1})
        table = self.command("report", str(self.out))
        self.assertEqual(table.returncode, 0, table.stderr)
        self.assertEqual(table.stdout.count(" · build "), 4)
        self.assertIn(" · api key · ", table.stdout)
        self.assertIn(" · own sign-in · ", table.stdout)
        self.assertNotIn("stand-in pairs", table.stdout)
