"""Build changes through private launchers, with the stand-in agents."""

from contextlib import contextmanager
import json
import os
import shlex
import subprocess
import sys
import time
import unittest

from helpers import ROOT, Sandbox
from test_route1 import TMUX, Terminal, received, turns


NOTICE = "xframe was updated at "
RESTARTED = "restarted · now on the installed build"
BUSY = "xframe is busy here (a reply, a waiting message or a job) · /restart when it is done"
FAILED = "could not restart xframe"


class Launchers(unittest.TestCase):
    def setUp(self):
        self.box = self.enterContext(Sandbox(XFRAME_NO_NOTICE="1", PYTHONDONTWRITEBYTECODE="1"))
        self.launcher = self.box.bin / "xframe"
        self.trace = self.box.dir / "launcher.log"
        self.new_build = self.box.dir / "new build"
        self.new_build.mkdir()
        self.script(self.new_build / "xframe", f'printf "%s\\n" {shlex.quote(str(self.new_build))}')
        os.environ["XFRAME_LAUNCHER"] = str(self.launcher)

    @staticmethod
    def script(path, body):
        temporary = path.with_suffix(".tmp")
        temporary.write_text("#!/bin/sh\n" + body + "\n")
        temporary.chmod(0o700)
        temporary.replace(path)

    def install(self, label, *, other_build=False):
        program = (self.new_build if other_build else ROOT) / "xframe"
        command = shlex.join([str(program), "--db", str(self.box.db_path)])
        self.script(self.launcher, f'printf "%s\\n" "{label} $*" >> {shlex.quote(str(self.trace))}\n'
                                   f'exec {command} "$@"')

    def calls(self):
        return self.trace.read_text().splitlines() if self.trace.exists() else []

    def test_where_does_not_touch_db(self):
        path = self.box.dir / "missing" / "never-open.sqlite"
        run = subprocess.run([str(ROOT / "xframe"), "--db", str(path), "where"],
                             cwd=self.box.workspace, capture_output=True, text=True, timeout=10)
        self.assertEqual((run.returncode, run.stdout, run.stderr), (0, f"{ROOT}\n", ""))
        self.assertFalse(path.parent.exists())

    @contextmanager
    def terminal(self, *, launch=True, plain=False, args=()):
        socket = "plain.sock" if plain else "screen.sock"
        app = Terminal(self.box, self.box.dir / socket, plain)
        entry = [str(self.launcher)] if launch else [str(ROOT / "xframe"), "--db", str(self.box.db_path)]
        env = {key: value for key, value in os.environ.items() if key.startswith(("FAKE_", "XFRAME_"))
               or key in ("HOME", "PATH", "PYTHONPATH", "PYTHONDONTWRITEBYTECODE", "XDG_RUNTIME_DIR",
                          "CLAUDE_CONFIG_DIR", "CODEX_HOME", "TZ")}
        env.update(TERM="xterm-256color", LANG="C.UTF-8")
        env.pop("XFRAME_PLAIN", None)
        if plain:
            env["XFRAME_PLAIN"] = "1"
        command = "exec " + shlex.join(["env", "-i", *(f"{k}={v}" for k, v in env.items()), *entry, *args])
        try:
            app.tmux("-u", "-f", "/dev/null", "new-session", "-d", "-s", "chat", "-x", "146", "-y", "32",
                     "-c", str(self.box.workspace), command, ";", "set-option", "remain-on-exit", "on",
                     ";", "set-option", "status", "off")
            app.wait_screen("\n>\n" if plain else "Message ")
            yield app
        finally:
            app.close()

    def finish(self, app, words):
        before = max((row["id"] for row in turns(self.box)), default=0)
        app.send(words)
        call = received(app, words)
        app.wait(lambda: any(row["id"] > before and row["outcome"] == "completed"
                             for row in turns(self.box)), "completed reply")
        if not app.plain:
            app.wait(lambda: any(" · ready" in line for line in app.screen().splitlines()[-4:]), "ready footer")
        return call

    @unittest.skipUnless(TMUX, "requires tmux")
    def test_development_window_does_not_follow_launcher(self):
        self.install("elsewhere", other_build=True)
        with self.terminal(launch=False) as app:
            app.wait(lambda: "elsewhere where" in self.calls(), "the startup launcher check", timeout=5)
            self.install("own")
            self.finish(app, "A direct run [fake:lines]")
            self.install("elsewhere-again", other_build=True)
            self.finish(app, "Still a direct run [fake:lines]")
            self.assertEqual(self.calls(), ["elsewhere where"])
            self.assertNotIn(NOTICE, app.screen())

    @unittest.skipUnless(TMUX, "requires tmux")
    def test_unchanged_build_is_silent_then_an_update_is_shown_once_per_chat(self):
        self.install("old")
        with self.terminal() as app:
            app.wait(lambda: "old where" in self.calls(), "the startup launcher check", timeout=5)
            self.install("same")
            self.finish(app, "Same build [fake:lines]")
            app.wait(lambda: "same where" in self.calls(), "the check after the reply", timeout=5)
            self.assertNotIn(NOTICE, app.screen())
            self.install("new", other_build=True)
            self.finish(app, "New build [fake:lines]")
            stamp = time.strftime("%H:%M", time.localtime(self.launcher.stat().st_mtime))
            note = f"{NOTICE}{stamp} · /restart loads it here, your chat stays"
            self.assertEqual(app.wait_screen(note).count(note), 1)
            self.finish(app, "One more [fake:lines]")
            self.assertEqual(app.screen().count(note), 1)
            self.assertEqual([line for line in self.calls() if line.endswith(" where")],
                             ["old where", "same where", "new where"])
            app.send("/new")
            app.wait_screen("new chat")
            self.assertEqual(app.wait_screen(note).count(note), 1)

    @unittest.skipUnless(TMUX, "requires tmux")
    def test_private_state_never_uses_path_launcher(self):
        self.install("path")  # PATH would otherwise agree, then report the new build.
        os.environ.pop("XFRAME_LAUNCHER")
        with self.terminal(launch=False) as app:
            self.finish(app, "Private first reply [fake:lines]")
            self.install("new", other_build=True)
            self.finish(app, "Private second reply [fake:lines]")
            self.assertEqual(self.calls(), [])
            self.assertNotIn(NOTICE, app.screen())
            app.send("/restart")
            app.wait_screen(RESTARTED)
            self.assertEqual(self.calls(), [])

    def refuse_restart_during_reply(self, *, plain):
        self.install("old")
        gate = self.box.dir / "gate"
        os.environ["FAKE_GATE"] = str(gate)
        with self.terminal(plain=plain) as app:
            prompt = "Keep replying [fake:gate]"
            app.send(prompt)
            received(app, prompt)
            app.send("/restart")
            app.wait_screen(BUSY)
            self.assertNotIn(RESTARTED, app.screen())
            gate.touch()
            self.finish(app, "Continue here [fake:lines]")

    @unittest.skipUnless(TMUX, "requires tmux")
    def test_restart_during_a_reply_is_refused(self):
        self.refuse_restart_during_reply(plain=False)

    @unittest.skipUnless(TMUX, "requires tmux")
    def test_plain_restart_during_a_reply_is_refused(self):
        self.refuse_restart_during_reply(plain=True)

    @unittest.skipUnless(TMUX, "requires tmux")
    def test_restart_reopens_the_same_chat_and_selection(self):
        self.install("old")
        with self.terminal(args=("--db", str(self.box.db_path))) as app:
            app.wait(lambda: "old where" in self.calls(), "the startup launcher check", timeout=5)
            self.finish(app, "The first entry [fake:lines]")
            app.send("/codex")
            app.wait_screen("Message Codex")
            self.finish(app, "The second entry [fake:lines]")
            convo, target = self.box.db.execute(
                "SELECT key, value FROM settings WHERE key LIKE 'chat.target:%'").fetchone()
            expected_session = json.loads(target)[0]
            before = app.pid
            self.install("fresh")  # The replacement runs the actual startup code again.
            app.send("/restart")
            app.wait_screen(RESTARTED)
            view = app.wait_screen("The second entry")
            self.assertEqual(app.pid, before)
            self.assertIn(f"fresh --db {self.box.db_path}", self.calls())
            self.assertIn("❯ The first entry", view)
            self.assertIn("The second entry", view)
            self.assertIn("Message Codex", view)
            self.assertEqual(self.finish(app, "Across restart [fake:lines]")["agent"], "codex")
            row = self.box.db.execute("SELECT conversation, native_id FROM turns ORDER BY id DESC LIMIT 1").fetchone()
            self.assertEqual(tuple(row), (convo.removeprefix("chat.target:"), expected_session))

    @unittest.skipUnless(TMUX, "requires tmux")
    def test_failed_exec_keeps_the_window_usable(self):
        self.install("old")
        with self.terminal() as app:
            app.wait(lambda: "old where" in self.calls(), "the startup launcher check", timeout=5)
            self.finish(app, "Before the failure [fake:lines]")
            self.launcher.unlink()
            app.send("/restart")
            app.wait_screen(FAILED)
            self.finish(app, "Still usable [fake:lines]")
            time.sleep(1.5)                  # the check after a reply has run by now
            self.assertNotIn(NOTICE, app.screen())      # a launcher that is gone is not an update

    def test_restart_data_from_another_build_is_taken_only_in_the_exact_shape(self):
        import build_update
        entry = ["session", "choice", "claude", "model", "high"]
        good = ({"chat": "c1", "entry": entry},
                {"chat": "c1", "selected": "claude", "entries": [["claude", *entry]]},
                {"chat": None, "selected": "claude", "entries": [["claude", *entry]]})
        bad = ("garbage", "[]", '"words"', json.dumps({"chat": "c1"}),
               json.dumps({"chat": "nonexistent", "entries": [["claude"]], "selected": "claude"}),
               json.dumps({"chat": "c1", "entries": [], "selected": "claude"}),
               json.dumps({"chat": "c1", "entries": "claude", "selected": "claude"}),
               json.dumps({"chat": "c1", "entry": ["too", "short"]}),
               json.dumps({"chat": "x" * 99000, "selected": "claude", "entries": [["claude", *entry]]}),
               json.dumps({"chat": {"a": 1}, "entry": entry}))
        for state in good:
            os.environ[build_update.RESUME] = json.dumps(state)
            self.assertEqual(build_update.take_restart(), state)
            self.assertNotIn(build_update.RESUME, os.environ)
        for value in bad:
            with self.subTest(value=value[:60]):
                os.environ[build_update.RESUME] = value
                self.assertIsNone(build_update.take_restart())
                self.assertNotIn(build_update.RESUME, os.environ)

    @unittest.skipUnless(TMUX, "requires tmux")
    def test_plain_terminal_shows_the_notice_once(self):
        self.install("old")
        with self.terminal(plain=True) as app:
            app.wait(lambda: "old where" in self.calls(), "the startup launcher check", timeout=5)
            self.install("new", other_build=True)
            self.finish(app, "Plain update [fake:lines]")
            self.assertEqual(app.wait_screen(NOTICE).count(NOTICE), 1)
            self.finish(app, "Plain follow-up [fake:lines]")
            self.assertEqual(app.screen().count(NOTICE), 1)

    def test_commands_only_prints_the_notice_while_waiting_for_input(self):
        self.install("old")
        env = dict(os.environ, XFRAME_PLAIN="1")
        output = self.box.dir / "output.txt"

        def wait_for(check):
            deadline = time.monotonic() + 8
            while not check() and time.monotonic() < deadline:
                time.sleep(.025)
            self.assertTrue(check(), output.read_text())

        with output.open("w") as log, subprocess.Popen(
                [str(self.launcher)], cwd=self.box.workspace, env=env, text=True,
                stdin=subprocess.PIPE, stdout=log, stderr=subprocess.STDOUT) as running:
            try:
                wait_for(lambda: "old where" in self.calls())
                self.install("new", other_build=True)
                running.stdin.write("Commands update [fake:lines]\n")
                running.stdin.flush()
                wait_for(lambda: NOTICE in output.read_text())
                running.communicate("/new\n/exit\n", timeout=8)
                self.assertEqual(running.returncode, 0)
                self.assertEqual(output.read_text().count(NOTICE), 1)
            finally:
                if running.poll() is None:
                    running.kill()

    def test_watch_exits_successfully_after_a_change_but_once_skips_the_check(self):
        self.install("old")
        readings = self.box.dir / "readings.json"
        readings.write_text("{}")
        env = dict(os.environ, XFRAME_MACHINE_READINGS=str(readings))
        argv = ["--db", str(self.box.db_path), "watch"]
        once = subprocess.run([str(self.launcher), *argv, "--once"], cwd=self.box.workspace, env=env,
                              capture_output=True, text=True, timeout=10)
        self.assertEqual(once.returncode, 0)
        self.assertFalse(any(line.endswith(" where") for line in self.calls()))
        watch = [sys.executable, "-c", f"import sys; sys.path.insert(0, {str(ROOT)!r}); "
                 "import build_update; build_update.INTERVAL = .1; import cli; cli.main()", *argv]
        with subprocess.Popen(watch, cwd=self.box.workspace, env=env, stdout=subprocess.PIPE,
                              stderr=subprocess.PIPE, text=True) as running:
            try:
                deadline = time.monotonic() + 5
                while "old where" not in self.calls() and running.poll() is None and time.monotonic() < deadline:
                    time.sleep(.02)
                self.assertIn("old where", self.calls())
                self.install("fresh", other_build=True)
                output, error = running.communicate(timeout=5)
                self.assertEqual((running.returncode, error), (0, ""))
                self.assertRegex(output, rf"^{NOTICE}\d\d:\d\d.*\n$")
            finally:
                if running.poll() is None:
                    running.kill()
