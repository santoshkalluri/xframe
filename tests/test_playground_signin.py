"""Exercise the public batch command with generated homes and offline agent programs."""
import json
import os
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

    def test_tools_that_could_not_start_make_the_attempt_invalid(self):
        folder = self.home / ".codex"
        for number, kind in enumerate(("helper", "sandbox"), 1):
            (folder / "exam-fixture.json").write_text(json.dumps({"tools_blocked": kind}))
            result = self.batch("codex", runs=3)
            self.assertEqual(result.returncode, 2, result.stdout)
            self.assertIn("the agent's tools could not start inside the exam folder", result.stdout)
            self.assertEqual([r["status"] for r in self.rows()], ["error"] * number)   # not scored as a failed task
            self.assertEqual(len((folder / "exam-log").read_text().splitlines()), number)   # and the batch stopped
        # A complaint on the error stream while the commands ran is not a blocked attempt.
        (folder / "exam-fixture.json").write_text(json.dumps({"noisy": True}))
        result = self.batch("codex", arm="catchup")
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertEqual(sorted(r["status"] for r in self.rows()), ["error", "error", "scored"])

    def test_codex_commands_are_fenced_by_the_exam_only(self):
        folder = self.home / ".codex"
        self.assertEqual(self.batch("codex").returncode, 0)
        argv = json.loads((folder / "exam-log").read_text().splitlines()[-1])["argv"]
        self.assertEqual(argv[argv.index("--sandbox") + 1], "danger-full-access")

    def test_claude_leaves_no_empty_project_folder_behind(self):
        folder = self.home / ".claude"
        self.assertEqual(self.batch("claude", runs=2).returncode, 0)
        self.assertEqual(list((folder / "projects").iterdir()), [])
        # A folder that holds something is not xframe's to remove.
        (folder / "exam-fixture.json").write_text(json.dumps({"keeps_notes": True}))
        self.assertEqual(self.batch("claude", arm="catchup").returncode, 0)
        kept = list((folder / "projects").iterdir())
        self.assertEqual([path.name for path in kept[0].rglob("*") if path.is_file()], ["note.md"])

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


class InstalledPrograms(unittest.TestCase):
    """The program the runner starts for a real batch, for the ways the agents are really installed."""

    def setUp(self):
        import tempfile
        self.scratch = tempfile.TemporaryDirectory(prefix="xframe-programs-")
        self.addCleanup(self.scratch.cleanup)
        self.root = Path(self.scratch.name)
        self.native = Path("/usr/bin/true").resolve().read_bytes()

    def put(self, path, data, mode=0o755):
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(data)
        path.chmod(mode)
        return path

    def pick(self, *folders):
        from unittest.mock import patch
        root = str(Path(__file__).resolve().parents[1])
        if root not in sys.path:
            sys.path.insert(0, root)
        from playground import experiments
        with patch.dict(os.environ, {"PATH": os.pathsep.join(str(folder) for folder in folders)}):
            return experiments._program("codex")

    def test_npm_install_personal_wrapper_and_native_program(self):
        package = self.root / "lib/node_modules/@openai/codex"
        self.put(package / "package.json", b"{}", 0o644)
        script = self.put(package / "bin/codex.js", b"#!/usr/bin/env node\n")
        shipped = self.put(package / "node_modules/@openai/codex-linux-x64/vendor/x86_64-unknown-linux-musl/bin/codex",
                           self.native)
        (self.root / "npm-bin").mkdir()
        (self.root / "npm-bin/codex").symlink_to(script)
        wrapper = self.put(self.root / "own-bin/codex", b"#!/usr/bin/env python3\nimport my_guard\n")
        direct = self.put(self.root / "direct-bin/codex", self.native)

        self.assertEqual(self.pick(self.root / "npm-bin"), (shipped.resolve(), None))
        # A personal wrapper first on PATH is passed over for the real install behind it.
        self.assertEqual(self.pick(self.root / "own-bin", self.root / "npm-bin"), (shipped.resolve(), None))
        self.assertEqual(self.pick(self.root / "direct-bin"), (direct.resolve(), None))
        # Only a script: nothing is started, and the message can name it.
        self.assertEqual(self.pick(self.root / "own-bin"), (None, wrapper))
        self.assertEqual(self.pick(self.root / "empty"), (None, None))
        shipped.unlink()
        self.assertEqual(self.pick(self.root / "npm-bin"), (None, self.root / "npm-bin/codex"))
