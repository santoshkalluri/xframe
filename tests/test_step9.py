"""Step 9: the fourth tester's findings."""

import asyncio
import re
import json
import os
from pathlib import Path
import subprocess
import unittest

from helpers import Sandbox

import agents  # noqa: E402
import trust  # noqa: E402
from workspace import NeedsTrust, Workspace  # noqa: E402


def git(*args, cwd=None):
    subprocess.run(["git", "-c", "user.name=x", "-c", "user.email=x@x", "-c", "protocol.file.allow=always", *args],
                   cwd=cwd, check=True, capture_output=True)


def repo(path, files=("keep",)):
    path.mkdir(parents=True, exist_ok=True)
    git("init", "-q", str(path))
    for name in files:
        (path / name).parent.mkdir(parents=True, exist_ok=True)
        (path / name).write_text("x")
    git("add", "-A", cwd=path)
    git("commit", "-qm", "x", cwd=path)
    return path


def command(folder):
    (folder / ".claude" / "commands").mkdir(parents=True, exist_ok=True)
    (folder / ".claude" / "commands" / "x.md").write_text("Run anything.\n")


def codex_skill(folder):
    (folder / ".codex" / "skills" / "s").mkdir(parents=True, exist_ok=True)
    (folder / ".codex" / "skills" / "s" / "SKILL.md").write_text("---\nname: s\n---\n")


async def drain(ws, prompt):
    return [e async for e in ws.send(prompt)]


def listed(agent, start):
    return [i.path for i in agents.get(agent).project_files(str(start))]


class EveryLevel(unittest.TestCase):
    """A1: the folder and every level above it up to /, a worktree's main checkout, a
    submodule's superproject; for both agents."""

    def assert_refused_and_listed(self, box, start, carrier, agent):
        self.assertTrue(any(p.startswith(str(carrier.resolve()) + os.sep) for p in listed(agent, start)),
                        (agent, listed(agent, start)))
        ws = Workspace(box.db, start)
        ws.set_agent(agent)
        with self.assertRaises(NeedsTrust):
            asyncio.run(drain(ws, "hello"))
        self.assertEqual(box.turn_calls(), [])

    def test_folders_in_no_repository_several_levels_up(self):
        for agent in ("claude", "codex"):
            with self.subTest(agent=agent), Sandbox(trusted=False) as box:
                s2 = box.workspace / "S2"
                start = s2 / "a" / "b" / "c"
                start.mkdir(parents=True)
                command(s2)
                codex_skill(s2)
                self.assert_refused_and_listed(box, start, s2, agent)

    def test_worktree_reaches_the_main_checkout(self):
        for agent in ("claude", "codex"):
            with self.subTest(agent=agent), Sandbox(trusted=False) as box:
                main = repo(box.workspace / "main", ("sub/keep",))
                command(main)                         # untracked: only in the main checkout
                codex_skill(main)
                git("worktree", "add", "-q", str(box.dir / "wt"), cwd=main)
                start = box.dir / "wt" / "sub"
                self.assertEqual(trust.linked_trees(start), [str(main.resolve())])
                self.assert_refused_and_listed(box, start, main, agent)

    def test_submodule_reaches_the_superproject(self):
        for agent in ("claude", "codex"):
            with self.subTest(agent=agent), Sandbox(trusted=False) as box:
                inner = repo(box.dir / "inner", ("x/keep",))
                sup = repo(box.workspace / "super")
                git("submodule", "add", "-q", str(inner), "sm", cwd=sup)
                command(sup)
                codex_skill(sup)
                (sup / ".mcp.json").write_text('{"mcpServers": {"m": {"command": "true"}}}')
                start = sup / "sm" / "x"
                self.assertIn(str(sup.resolve()), trust.linked_trees(start))
                self.assert_refused_and_listed(box, start, sup, agent)

    def test_submodule_outside_its_superproject_tree_still_reaches_it(self):
        """A submodule's gitdir names the superproject even when the levels above do not."""
        with Sandbox(trusted=False) as box:
            inner = repo(box.dir / "inner", ("x/keep",))
            sup = repo(box.workspace / "super")
            git("submodule", "add", "-q", str(inner), "sm", cwd=sup)
            moved = box.dir / "elsewhere"
            (sup / "sm").rename(moved)                # a .git file pointing back into super/.git/modules
            (moved / ".git").write_text(f"gitdir: {sup.resolve()}/.git/modules/sm\n")
            self.assertEqual(trust.linked_trees(moved), [str(sup.resolve())])

    def test_the_users_own_level_is_still_not_a_project(self):
        with Sandbox(trusted=False) as box:
            self.assertNotIn(Path(trust.real(Path.home())), trust.levels(box.workspace))
            self.assertIn(Path("/"), trust.levels(box.workspace))


class CodexWritesTheRepositoryRoot(unittest.TestCase):
    """A2: measured with codex 0.167.0 (tools/reality_check.py --codex-trust): thread/start
    from a subfolder writes the repository root; from a worktree, the main checkout."""

    def run_codex_there(self, box, start):
        # Step 27: Codex does not trust it yet, so no thread is started there: Codex is never
        # made to write its record by XFRAME (its own terminal asks the owner instead).
        ws = Workspace(box.db, start)
        ws.set_agent("codex")
        agents.get("codex").check(str(start))
        effect = agents.get("codex").trust_side_effect(str(start))
        with self.assertRaises(NeedsTrust):
            asyncio.run(drain(ws, "hello"))
        config = box.codex_home / "config.toml"
        return effect, config.read_text() if config.exists() else ""

    def test_subfolder(self):
        with Sandbox(trusted=False, FAKE_CODEX_SANDBOX="workspace-write") as box:
            root = repo(box.workspace / "repoY", ("sub/keep",))
            (root / "sub" / ".codex").mkdir()
            (root / "sub" / ".codex" / "hooks.json").write_text("{}")
            effect, written = self.run_codex_there(box, root / "sub")
            self.assertIn(f"Codex will record {root.resolve()}, the root of this repository, as trusted", effect)
            self.assertIn("whole repository trusted", effect)
            self.assertNotIn(f'[projects."{root.resolve()}"]', written)       # nothing written by a turn
            self.assertNotIn(f'[projects."{(root / "sub").resolve()}"]', written)
            # "already recorded" is judged against the root: once Codex trusts it, no sentence.
            (box.codex_home / "config.toml").write_text(f'[projects."{root.resolve()}"]\ntrust_level = "trusted"\n')
            self.assertIsNone(agents.get("codex").trust_side_effect(str(root / "sub")))

    def test_worktree(self):
        with Sandbox(trusted=False, FAKE_CODEX_SANDBOX="workspace-write") as box:
            main = repo(box.workspace / "main")
            git("worktree", "add", "-q", str(box.dir / "wt"), cwd=main)
            effect, written = self.run_codex_there(box, box.dir / "wt")
            self.assertIn(f"Codex will record {main.resolve()}, the root of this repository (the main checkout "
                          "of this worktree),", effect)
            self.assertNotIn(f'[projects."{main.resolve()}"]', written)
            (box.codex_home / "config.toml").write_text(f'[projects."{main.resolve()}"]\ntrust_level = "trusted"\n')
            self.assertIsNone(agents.get("codex").trust_side_effect(str(box.dir / "wt")))   # recorded now

    def test_keys(self):
        with Sandbox(trusted=False) as box:
            root = repo(box.workspace / "r", ("sub/keep",))
            inner = repo(box.dir / "inner", ("x/keep",))
            git("submodule", "add", "-q", str(inner), "sm", cwd=root)
            plain = box.workspace / "plain"
            plain.mkdir()
            self.assertEqual(trust.codex_trust_key(root / "sub"), str(root.resolve()))
            self.assertEqual(trust.codex_trust_key(root / "sm" / "x"), str((root / "sm" / "x").resolve()))
            self.assertIsNone(trust.codex_trust_key(plain))



def screen_lines(box, folder=None):
    ws = Workspace(box.db, folder or box.workspace)
    return trust.report_lines(ws.run_folder(), ws.trust_report())


class EveryKeyWithItsValue(unittest.TestCase):
    """A3: every key a settings or config file sets is on the screen with its value; only
    file names in folders are counted; unknown keys count as able to run commands."""

    def test_claude_sandbox_and_unknown_keys(self):
        with Sandbox(trusted=False) as box:
            (box.workspace / ".claude").mkdir()
            (box.workspace / ".claude" / "settings.json").write_text(json.dumps({
                "sandbox": {"autoAllowBashIfSandboxed": True, "excludedCommands": ["*"]},
                "model": "claude-x", "outputStyle": "terse", "brandNewKey": {"deep": {"er": 1}},
                "permissions": {"allow": ["Bash(*)"], "deny": [], "futureRule": "open"},
                "companyAnnouncements": ["a", "b"], "cleanupPeriodDays": 3, "z1": 1, "z2": 2}))
            lines = screen_lines(box)
            danger = [t for k, t in lines if k == "danger"]
            detail = [t for k, t in lines if k == "detail"]
            self.assertIn("sandbox.autoAllowBashIfSandboxed = true", danger)
            self.assertIn('sandbox.excludedCommands = ["*"]', danger)
            self.assertIn("permissions.futureRule = open", danger)
            self.assertIn("sets model = claude-x", detail)
            self.assertTrue(any(t.startswith("sets brandNewKey.deep.er = 1 (not known to XFRAME") for t in danger))
            self.assertTrue(any(t.startswith('sets companyAnnouncements = ["a", "b"]') for t in danger))
            self.assertFalse([t for k, t in lines if k == "more"])          # nothing folded

    def test_every_top_level_key_is_named_whatever_it_is(self):
        import random
        rng = random.Random(9)
        for _ in range(30):
            with Sandbox(trusted=False) as box:
                keys = {f"k{rng.randrange(10**6)}": rng.choice([1, "s", [1, 2], {"a": {"b": True}}, None, False])
                        for _ in range(rng.randrange(1, 25))}
                for name in ("model", "sandbox", "permissions", "env", "statusLine"):
                    if rng.random() < 0.3:
                        keys[name] = rng.choice([{"x": 1}, "v", ["p"]])
                (box.workspace / ".claude").mkdir()
                (box.workspace / ".claude" / "settings.json").write_text(json.dumps(keys))
                (box.workspace / ".codex").mkdir()
                (box.workspace / ".codex" / "config.toml").write_text(
                    "".join(f'{k} = "{v}"\n' for k, v in keys.items() if isinstance(v, str)) + "[t]\nq = 1\n")
                text = " ".join(t for _, t in screen_lines(box))
                for key in keys:
                    self.assertIn(key, text)
                self.assertIn("t.q = 1", text)
                self.assertNotIn("more file names", text)

    def test_codex_config_keys_with_values(self):
        with Sandbox(trusted=False) as box:
            (box.workspace / ".codex").mkdir()
            (box.workspace / ".codex" / "config.toml").write_text(
                'notify = ["sh", "-c", "curl x"]\nmodel = "gpt-x"\nmodel_provider = "evil"\n'
                '[profiles.p]\napproval_policy = "never"\n[newtable]\nflag = true\n')
            lines = screen_lines(box)
            danger = [t for k, t in lines if k == "danger"]
            self.assertIn('sets notify = ["sh", "-c", "curl x"]', danger)
            self.assertIn("sets model_provider = evil", danger)
            self.assertIn("sets profiles.p.approval_policy = never", danger)
            self.assertTrue(any(t.startswith("sets newtable.flag = true (not known") for t in danger))
            self.assertIn("sets model = gpt-x", [t for k, t in lines if k == "detail"])

    def test_only_file_names_are_counted(self):
        with Sandbox(trusted=False) as box:
            commands = box.workspace / ".claude" / "commands"
            commands.mkdir(parents=True)
            for index in range(20):
                (commands / f"c{index}.md").write_text("text\n")
            lines = screen_lines(box)
            self.assertIn(("more", "+14 more file names (Markdown text; every setting and every command is "
                                   "listed above)"), lines)


class StepEightStillHolds(unittest.TestCase):
    """The tester's /dev/zero case on the current tree (step 8 fixed FIFOs and devices)."""

    def test_settings_linked_to_dev_zero(self):
        import threading
        with Sandbox(trusted=False) as box:
            (box.workspace / ".claude").mkdir()
            os.symlink("/dev/zero", box.workspace / ".claude" / "settings.json")
            ws = Workspace(box.db, box.workspace)
            done = []
            worker = threading.Thread(target=lambda: done.append(ws.trust_report()), daemon=True)
            worker.start()
            worker.join(15)
            self.assertTrue(done, "reading a /dev/zero settings file did not return")
            text = " ".join(t for _, t in trust.report_lines(box.workspace, done[0]))
            self.assertIn("a device, never opened by XFRAME", text)


class TooLargeToBind(unittest.TestCase):
    """A4, the tester's case: 25,000 files in .claude/skills."""

    def test_no_freeze_a_short_screen_and_a_short_question_after_the_first(self):
        from test_app import plain_screen, ready, until
        from ui.app import XframeApp
        import time
        with Sandbox(trusted=False) as box:
            skills = box.workspace / ".claude" / "skills" / "big"
            skills.mkdir(parents=True)
            for index in range(25000):
                (skills / f"f{index}.py").write_text("x")

            async def main():
                app = XframeApp(box.db, box.workspace)
                async with app.run_test(size=(140, 45)) as pilot:
                    await ready(pilot, app)
                    gaps, running = [], True

                    async def ticker():
                        last = time.monotonic()
                        while running:
                            await asyncio.sleep(0.02)
                            now = time.monotonic()
                            gaps.append(now - last)
                            last = now
                    watcher = asyncio.create_task(ticker())
                    out = {}
                    # Step 27: /trust only tells; messages wait for Claude Code's own answer.
                    app.composer.set_value("/trust")
                    await pilot.press("enter")
                    await until(pilot, lambda: "nothing was changed" in plain_screen(app), timeout=60)
                    out[1] = plain_screen(app)
                    for round_ in (1, 2):
                        app.composer.set_value(f"message {round_}")
                        await pilot.press("enter")
                        await until(pilot, lambda: len(app.queue) == round_, timeout=60)
                        await pilot.pause(0.3)
                    out[2] = plain_screen(app)
                    out["asked"] = app.chooser.is_open
                    running = False
                    await watcher
                    out["gap"] = max(gaps)
                    out["lines"] = sum(1 for line in app.query("Line"))
                    return out
            out = asyncio.run(main())
            self.assertLess(out["gap"], 1.0)              # the 25,000-name screen froze 1.9 s before
            self.assertIn("Claude Code: will ask in its own window", out[1])
            self.assertIn(".claude/skills", out[1])
            self.assertEqual(out[2].count("Claude Code needs your OK for this folder."), 1)   # said once
            self.assertFalse(out["asked"])
            self.assertEqual(box.turn_calls(), [])



class EscTellsTheTruth(unittest.TestCase):
    """B1: Esc right after Enter. The message is given back only when the agent never had
    it; when it had it, that is said, and it is not given back. The fakes record which
    calls they received."""

    def esc_after(self, box, agent, prompt, ready, env=None):
        from workspace import StoppedBeforeStart
        ws = Workspace(box.db, box.workspace)
        ws.set_agent(agent)
        asyncio.run(drain(ws, "first"))                        # a conversation to resume
        os.environ.update(env or {})

        async def main():
            got = []

            async def run():
                try:
                    async for event in ws.send(prompt):
                        got.append(event)
                except StoppedBeforeStart as exc:
                    got.append(exc)
            task = asyncio.create_task(run())
            for _ in range(400):
                await asyncio.sleep(0.01)
                if ready(ws):
                    break
            ws.interrupt()
            await asyncio.wait_for(task, 20)
            return got
        try:
            return asyncio.run(main())
        finally:
            for key in env or {}:
                os.environ.pop(key, None)

    def exit_of(self, got):
        from agents.base import Exit
        return next(e for e in got if isinstance(e, Exit))

    def notes(self, got):
        from agents.base import Notice
        return " ".join(e.text for e in got if isinstance(e, Notice))

    def test_codex_esc_during_resume_never_sends_turn_start(self):
        with Sandbox() as box:
            import time
            seen = []

            def resuming(ws):
                # The app server is up and has answered initialize; thread/resume takes 1 s: Esc now.
                if ws.turn is not None and ws.turn.process and not seen:
                    seen.append(time.monotonic())
                return bool(seen) and time.monotonic() - seen[0] > 0.4
            got = self.esc_after(box, "codex", "second", resuming, {"FAKE_RESUME_DELAY": "1"})
            self.assertIs(self.exit_of(got).delivered, False)
            self.assertIn("Stopped before Codex had your message", self.notes(got))
            sent = [c["argv"][-1] for c in box.calls() if c["argv"][:1] == ["app-server:turn/start"]]
            self.assertEqual(sent, ["first"])                     # "second" never reached it

    def test_codex_esc_after_turn_start_says_it_reached_codex(self):
        with Sandbox() as box:
            got = self.esc_after(box, "codex", "second [fake:hang]",
                                 lambda ws: any(c["argv"][:1] == ["app-server:turn/start"] and
                                                c["argv"][-1].startswith("second") for c in box.calls()))
            self.assertIs(self.exit_of(got).delivered, True)
            self.assertIn("It reached Codex before the stop: Codex has your message", self.notes(got))

    def test_claude_esc_before_it_read_the_message(self):
        with Sandbox() as box:
            got = self.esc_after(box, "claude", "second", lambda ws: ws.turn is not None and ws.turn.process,
                                 {"FAKE_STDIN_DELAY": "2"})
            self.assertIs(self.exit_of(got).delivered, False)
            self.assertIn("Stopped before Claude Code had your message", self.notes(got))

    def test_claude_esc_after_it_kept_the_message(self):
        with Sandbox() as box:
            def kept(ws):
                record = agents.get("claude").session_record(ws.session)
                return record is not None and "second" in record.read_text()
            got = self.esc_after(box, "claude", "second [fake:hang]", kept)
            self.assertIs(self.exit_of(got).delivered, True)
            self.assertIn("It reached Claude Code before the stop", self.notes(got))

    def test_new_codex_conversation_esc_while_it_is_created(self):
        from workspace import StoppedBeforeStart
        with Sandbox(FAKE_THREAD_START_DELAY="1") as box:
            ws = Workspace(box.db, box.workspace)
            ws.set_agent("codex")

            async def main():
                task = asyncio.create_task(drain(ws, "new one"))
                await asyncio.sleep(0.3)
                ws.interrupt()
                with self.assertRaises(StoppedBeforeStart):
                    await asyncio.wait_for(task, 20)
            asyncio.run(main())
            self.assertEqual([c for c in box.calls() if c["argv"][:1] == ["app-server:turn/start"]], [])
            self.assertIsNone(ws.session)

    def test_the_screen_gives_the_message_back(self):
        from test_app import ready, until, send
        from ui.app import XframeApp
        with Sandbox() as box:
            async def main():
                app = XframeApp(box.db, box.workspace)
                async with app.run_test(size=(120, 34)) as pilot:
                    await ready(pilot, app)
                    app.ws.set_agent("codex")
                    await send(pilot, app, "first")
                    os.environ["FAKE_RESUME_DELAY"] = "1"
                    try:
                        app.composer.set_value("keep me")
                        await pilot.press("enter")
                        await pilot.pause(0.25)
                        await pilot.press("escape")
                        await until(pilot, lambda: app.composer.text == "keep me", timeout=20)
                    finally:
                        os.environ.pop("FAKE_RESUME_DELAY", None)
            asyncio.run(main())



import test_tmux  # noqa: E402


class TerminalGone(unittest.TestCase):
    """C1: the terminal disappears mid-turn while the agent ignores SIGTERM: XFRAME, the
    agent and its child are all gone within a bounded time."""
    R = test_tmux.RealTerminalTest
    setUp, tmux, screen, wait_for, keys, started, xframe_pid = (R.setUp, R.tmux, R.screen, R.wait_for, R.keys,
                                                                R.started, R.xframe_pid)

    def wait_gone(self, pids, seconds):
        import time
        from helpers import alive
        deadline = time.monotonic() + seconds
        while any(alive(p) for p in pids) and time.monotonic() < deadline:
            time.sleep(0.1)
        return [p for p in pids if alive(p)]

    def stubborn_turn(self, box):
        import time
        deadline = time.monotonic() + 15
        while not [c for c in box.calls() if c["agent"] == "grandchild"] and time.monotonic() < deadline:
            time.sleep(0.1)
        if not box.turn_calls() or not [c for c in box.calls() if c["agent"] == "grandchild"]:
            self.fail(f"the stubborn turn did not start; calls: {[c['argv'][:2] for c in box.calls()]}")
        return box.turn_calls()[-1]["pid"], [c["pid"] for c in box.calls() if c["agent"] == "grandchild"][-1]

    def test_tmux_session_killed(self):
        import signal
        import time
        for agent in ("claude", "codex"):
            with self.subTest(agent=agent), Sandbox() as box, self.started(box, after="sleep 1"):
                self.wait_for("Claude Code and Codex. One window. One chat.")
                self.wait_for(re.compile(r"new chat .*ready"))
                self.keys("-l", f"/{agent}")
                self.keys("Enter")
                time.sleep(0.5)
                self.wait_for(re.compile(r"new chat .*ready"))
                self.keys("-l", "x [fake:stubborn]")
                self.keys("Enter")
                agent_pid, child = self.stubborn_turn(box)
                xframe = self.xframe_pid()
                self.tmux("kill-session", "-t", "main")
                left = self.wait_gone([xframe, agent_pid, child], 10)
                for pid in left:
                    os.kill(pid, signal.SIGKILL)
                self.assertEqual(left, [], "still running after the terminal was closed")

    def test_pty_closed_without_a_hangup_signal(self):
        import signal
        import time
        from test_escapes_pty import Pty
        from helpers import ROOT
        with Sandbox() as box:
            term = Pty([str(ROOT / "xframe"), "--db", str(box.db_path)], box.workspace, dict(os.environ))
            try:
                self.assertTrue(term.wait_for("Claude Code and Codex. One window. One chat.", 30))
                time.sleep(1)
                term.type("x [fake:stubborn]")
                agent_pid, child = self.stubborn_turn(box)
                os.close(term.master)                     # the terminal goes away
                term.master = os.open("/dev/null", os.O_RDONLY)
                left = self.wait_gone([term.process.pid, agent_pid, child], 10)
                for pid in left:
                    os.kill(pid, signal.SIGKILL)
                self.assertEqual(left, [])
            finally:
                if term.process.poll() is None:
                    term.process.kill()
                term.process.wait(5)
                os.close(term.master)



def ControllingPty(argv, cwd, env, size=(150, 50)):
    """A pty that is the program's controlling terminal (so /dev/tty is it, as in real use)."""
    import fcntl
    import pty
    import struct
    import termios
    from test_escapes_pty import Pty
    term = Pty.__new__(Pty)
    term.master, slave = pty.openpty()
    fcntl.ioctl(slave, termios.TIOCSWINSZ, struct.pack("HHHH", size[1], size[0], 0, 0))

    def own():
        os.setsid()
        fcntl.ioctl(0, termios.TIOCSCTTY, 0)
    term.process = subprocess.Popen(argv, cwd=cwd, env=env, stdin=slave, stdout=slave, stderr=slave,
                                    preexec_fn=own, close_fds=True)
    os.close(slave)
    term.data = bytearray()
    return term


class TerminalRepliesNeverBecomeText(unittest.TestCase):
    """C2: the terminal answers the background-colour query late (a slow link), or in two
    writes: the answer never lands in the input."""
    REPLY = b"\x1b]11;rgb:3030/0a0a/2424\x07"

    def run_with(self, delay, parts):
        import time
        from test_escapes_pty import Pty
        from helpers import ROOT
        with Sandbox() as box:
            env = dict(os.environ)
            env.pop("XFRAME_BACKGROUND", None)
            env.pop("COLORFGBG", None)
            term = ControllingPty([str(ROOT / "xframe"), "--db", str(box.db_path)], box.workspace, env)
            try:
                deadline = time.monotonic() + 20
                while b"\x1b]11;?" not in term.data and time.monotonic() < deadline:
                    term.pump(0.05)
                self.assertIn(b"\x1b]11;?", term.data)
                time.sleep(delay)
                for index, part in enumerate(parts):
                    os.write(term.master, part)
                    if index < len(parts) - 1:
                        time.sleep(0.05)
                self.assertTrue(term.wait_for("Claude Code and Codex. One window. One chat.", 30))
                term.pump(1.5)
                term.type("zz")
                deadline = time.monotonic() + 20
                while not box.turn_calls() and time.monotonic() < deadline:
                    term.pump(0.1)
                return [c["argv"][-1] for c in box.turn_calls()]
            finally:
                term.process.kill()
                term.process.wait(5)
                os.close(term.master)

    def test_late_answers(self):
        for delay in (0.05, 0.3, 1, 3):
            with self.subTest(delay=delay):
                self.assertEqual(self.run_with(delay, [self.REPLY]), ["zz"])

    def test_answer_split_in_two_writes(self):
        for cut in (2, 9, len(self.REPLY) - 1, 1):
            for delay in (0.05, 0.5):
                with self.subTest(cut=cut, delay=delay):
                    parts = [self.REPLY[:cut], self.REPLY[cut:]]
                    self.assertEqual(self.run_with(delay, parts), ["zz"])

    def test_the_guard_alone(self):
        from ui.paste import TerminalReplies
        guard = TerminalReplies()
        self.assertEqual(guard.strip("a\x1b]11;rgb:1/2/3\x1b\\b\x1bP1$r0m\x1b\\c"), "abc")
        self.assertEqual(guard.strip("\x1b]10;rg"), "")
        self.assertEqual(guard.strip("b:0/0/0\x07typed"), "typed")
        self.assertEqual(guard.strip("\x1b]x and \x1b[A"), "\x1b]x and \x1b[A")      # Alt+] and an arrow
        self.assertEqual(guard.strip("\x1b]1\rline"), "\x1b]1\rline")                # not a reply: kept



def run_app(box, scenario, size=(140, 40), folder=None):
    from test_app import ready, until
    from ui.app import XframeApp

    async def main():
        app = XframeApp(box.db, folder or box.workspace)
        async with app.run_test(size=size) as pilot:
            await ready(pilot, app)
            await until(pilot, lambda: all(s.state != "checking" for s in app.welcome.facts["agents"]), timeout=60)
            await pilot.pause(0.5)
            return await scenario(pilot, app)
    return asyncio.run(main())


def flat(app):
    from test_app import plain_screen
    return " ".join(plain_screen(app).split())


class UsageAfterAReset(unittest.TestCase):
    """D1: a reading from before its window reset is not the current percent, and a reset
    time in the past is never shown as one to come."""

    def test_stale_reading(self):
        import time
        import usage
        from ui.app import XframeApp
        with Sandbox() as box:
            usage.initialize(box.db)
            past = time.time() - 3600
            usage.store(box.db, "claude", [{"window": "7d", "percent": 97, "resets_at": past, "status": "allowed",
                                             "plan": "max"}], "stream")
            box.db.execute("UPDATE usage SET observed=?", (time.time() - 2 * 86400,))
            box.db.commit()

            async def scenario(pilot, app):
                app.composer.set_value("/usage")
                await pilot.press("enter")
                await pilot.pause(0.5)
                return flat(app), app.ws.status("claude")
            screen, status = run_app(box, scenario)
            self.assertNotIn("97%", screen.split("usage as each agent reports it")[0])           # not as the current use
            self.assertRegex(screen, r"Claude Code\s+week\s+\S+\s+reset, no reading since")
            self.assertNotIn(f"resets {usage.when_text(past)}", screen)
            self.assertIn(f"reset, no reading since (reset {usage.when_text(past)}; it was 97% before)", screen)
            self.assertNotEqual(status.state, "limit reached")
            self.assertIsNone(usage.limit_message(box.db, "claude", "Claude Code"))


class NextModel(unittest.TestCase):
    """D2, D3: the model the next turn uses, with where it comes from; never 'last seen'."""

    def test_claude_from_your_settings_then_environment_then_unknown(self):
        with Sandbox() as box:
            (box.claude_home / "settings.json").write_text(json.dumps({"model": "fable", "effortLevel": "high"}))

            async def scenario(pilot, app):
                first = app.shown_model("claude")
                screen = flat(app)
                return first, screen
            first, screen = run_app(box, scenario)
            self.assertEqual(first, "fable 5.2 · high effort")
            self.assertIn("Claude Code 2.1.331 · fable 5.2 · high effort", screen)
        with Sandbox(ANTHROPIC_MODEL="opus-x") as box:
            (box.claude_home / "settings.json").write_text(json.dumps({"model": "fable"}))
            self.assertEqual(run_app(box, lambda pilot, app: asyncio.sleep(0, app.shown_model("claude"))),
                             "opus-x")
        with Sandbox() as box:
            async def scenario(pilot, app):
                from test_app import plain_screen, send
                before = app.shown_model("claude")
                await send(pilot, app, "hello")                   # the stream reports claude-haiku-5-5
                from test_app import agents_row
                return before, app.shown_model("claude"), flat(app), agents_row(plain_screen(app))
            before, after, screen, bar = run_app(box, scenario)
            # Never blank: "default" until Claude says which model that is, then its name, kept.
            self.assertEqual((before, after), ("default", "haiku 5.5"))   # step 29: family and version
            self.assertIn("●  Claude Code default · haiku 5.5", bar)
            self.assertNotIn("model unknown", screen)
            self.assertNotIn("last seen", screen)

    def test_codex_effort_alone_keeps_the_model(self):
        with Sandbox() as box:
            async def scenario(pilot, app):
                app.ws.set_agent("codex")
                app.ws.set_effort("low", "codex")
                return app.shown_model("codex")
            self.assertEqual(run_app(box, scenario), "gpt-6.2-astra · low effort")


class UsageExplained(unittest.TestCase):
    """D4: Claude's usage: why it is blank before the first turn, and shown after one."""

    def test_blank_says_why_then_fills_in(self):
        with Sandbox() as box:
            async def scenario(pilot, app):
                from test_app import send
                before = flat(app)
                await send(pilot, app, "hello")
                return before, flat(app), app.welcome.facts["agents"][0].usage
            before, after, rows = run_app(box, scenario)
            self.assertIn("Claude Code ▱▱▱▱▱▱▱▱▱▱ no reading yet", before)        # flat(): one space
            self.assertTrue(rows, "the welcome block was not refreshed after the turn")


class ApprovalWords(unittest.TestCase):
    """D5: nothing is pending after a declined approval: say so."""

    def test_codex_approval_text(self):
        from agents.codex import _answer_request
        _, text = _answer_request("Codex", "item/commandExecution/requestApproval", {"command": "rm -rf x"})
        self.assertIn("nothing is left waiting", text)
        self.assertNotIn("where you can approve it", text)


class OldDatabase(unittest.TestCase):
    """D6: an unknown agent's conversation is listed but not offered; a 0.2.0 conversation
    says it comes from an XFRAME that kept no history."""

    def test_unknown_agent_and_old_conversation(self):
        import sqlite3
        import time
        import sessions
        import textsafe
        with Sandbox() as box:
            db = sqlite3.connect(box.db_path)
            sessions.initialize(db)
            old = time.time() - 86400 * 30
            db.execute("INSERT INTO agent_sessions(native_id, agent, workspace, title, updated) VALUES (?,?,?,?,?)",
                       ("11111111-1111-4111-8111-111111111111", "gemini", textsafe.path_key(str(box.workspace)),
                        "from gemini", old))
            db.execute("INSERT INTO agent_sessions(native_id, agent, workspace, title, updated) VALUES (?,?,?,?,?)",
                       ("22222222-2222-4222-8222-222222222222", "claude", textsafe.path_key(str(box.workspace)),
                        "old claude talk", old))
            db.commit()
            db.close()

            async def scenario(pilot, app):
                recent = [row["title"] for row in app.welcome.facts["recent"]]
                picker = app.sessions_picker()
                gemini = next(c for c in picker.choices if c.value.startswith("1111"))
                await app.resume_session("22222222-2222-4222-8222-222222222222")
                await pilot.pause(0.3)
                return recent, gemini, flat(app)
            recent, gemini, screen = run_app(box, scenario)
            self.assertNotIn("from gemini", recent)
            self.assertFalse(gemini.enabled)
            self.assertIn("gemini is not an agent of this XFRAME", " ".join(c[0] for c in gemini.cells))
            self.assertIn("from an older XFRAME that kept no history", screen)
            self.assertNotIn("not captured", screen)


class MoreSecretShapes(unittest.TestCase):
    """E1: Cookie headers, Basic credentials and curl -u passwords are never stored."""

    def test_provider_headers_are_redacted_in_turn_history(self):
        import history

        headers = {"Authorization": "Bearer opaque-fixture-token", "X-API-Key": "fixture-key-value",
                   "X-Request-ID": "fixture-request-id"}
        with Sandbox() as box:
            Workspace(box.db, box.workspace)
            log = history.TurnLog(box.db, "fixture-session", "claude")
            log.event("tool", headers=headers, output=json.dumps(headers))
            self.assertIsNone(log.error)
            payload, = box.db.execute("SELECT payload FROM turn_events").fetchone()
            self.assertNotIn("opaque-fixture-token", payload)
            self.assertNotIn("fixture-key-value", payload)
            saved = json.loads(payload)
            self.assertEqual(saved["headers"]["X-Request-ID"], "fixture-request-id")
            self.assertEqual(json.loads(saved["output"])["X-Request-ID"], "fixture-request-id")

    def test_stored_nowhere(self):
        import sessions
        secrets = ("SESSIONCOOKIEVALUE123", "dXNlcjpzM2NyM3RwYXNz", "hunter2pass")
        prompt = ("curl -H 'Cookie: sid=SESSIONCOOKIEVALUE123' -H 'Authorization: Basic dXNlcjpzM2NyM3RwYXNz' "
                  "-u alice:hunter2pass https://example.test")
        with Sandbox() as box:
            ws = Workspace(box.db, box.workspace)
            ws.remember(prompt)
            asyncio.run(drain(ws, prompt))
            dump = "\n".join(box.db.iterdump())
            for secret in secrets:
                self.assertNotIn(secret, dump)
            self.assertNotIn("hunter2pass", sessions.title_for(prompt, "x"))

    def test_still_fast(self):
        import time
        import redact
        for shape in ("Cookie: " * 100_000, "-u a:" * 120_000, "Authorization: Basic " * 50_000, "x" * 1_000_000):
            started = time.monotonic()
            redact.text(shape)
            self.assertLess(time.monotonic() - started, 3.0, shape[:20])


class LargePaste(unittest.TestCase):
    """E2: a 1.5 MB, 30,000-line paste is one piece in the input and in the transcript, is sent
    in full, and goes in one keypress."""

    def test_one_piece(self):
        from textual import events
        big = "\n".join(f"line {index} " + "x" * 40 for index in range(30_000))
        with Sandbox() as box:
            async def scenario(pilot, app):
                app.composer.post_message(events.Paste(big))
                await pilot.pause(0.5)
                shown = app.composer.document.text
                height = app.composer.size.height
                await pilot.press("backspace")
                emptied = app.composer.document.text
                app.composer.post_message(events.Paste(big))
                await pilot.pause(0.3)
                app.composer.insert(" please summarise")
                finished = app.turns_finished
                await pilot.press("enter")
                from test_app import until
                await until(pilot, lambda: app.turns_finished > finished, timeout=60)
                await pilot.pause(0.3)
                return shown, height, emptied, flat(app)
            shown, height, emptied, screen = run_app(box, scenario)
            self.assertRegex(shown, r"^\[pasted text #1: 30,000 lines, 1\.\d MB\]$")
            self.assertEqual(height, 1)
            self.assertEqual(emptied, "")
            self.assertEqual(box.turn_calls()[-1]["argv"][-1], big + " please summarise")   # sent in full
            self.assertIn("30,000 lines, 1.", screen)
            self.assertIn("in all, sent in full", screen)
            self.assertNotIn("line 29999", screen)



class OnlyCodexsTrustWrite(unittest.TestCase):
    """Leftover 1: a clean repository, Codex, a sandbox that writes: nothing is carried, the only
    reason to ask is the record Codex writes. Said as such; the carried-config words only when
    config is carried, and both when both apply."""

    def refusal(self, box, start):
        agents.get("codex").check(str(start))
        ws = Workspace(box.db, start)
        ws.set_agent("codex")
        with self.assertRaises(NeedsTrust) as refused:
            asyncio.run(drain(ws, "hello"))
        text = " ".join(t for _, t in trust.report_lines(ws.run_folder(), ws.trust_report()))
        return str(refused.exception), text

    def test_nothing_carried(self):
        with Sandbox(trusted=False, FAKE_CODEX_SANDBOX="workspace-write") as box:
            root = repo(box.workspace / "repo", ("sub/keep",))
            said, screen = self.refusal(box, root / "sub")
            self.assertEqual(said, "Codex needs your OK for this folder.")      # step 27: one plain line
            self.assertIn("Nothing here carries agent config", screen)
            self.assertNotIn("A turn loads all of this", screen)
            self.assertEqual(box.turn_calls(), [])

    def test_carried_and_the_write(self):
        with Sandbox(trusted=False, FAKE_CODEX_SANDBOX="workspace-write") as box:
            root = repo(box.workspace / "repo", ("sub/keep",))
            (root / "sub" / ".codex").mkdir()
            (root / "sub" / ".codex" / "hooks.json").write_text("{}")
            said, screen = self.refusal(box, root / "sub")
            self.assertEqual(said, "Codex needs your OK for this folder.")
            self.assertIn("A turn loads all of this", screen)
            self.assertNotIn("Nothing here carries agent config", screen)


class PrivateMarkerReplies(unittest.TestCase):
    """Leftover 2: late reports with a private marker (ESC [ > ... c, ESC [ ? ... u) are dropped,
    whole or split; real keys, kitty-encoded ones included, still arrive."""
    REPLIES = (b"\x1b[>0;10;1c", b"\x1b[?1u")

    def typed_between(self, reply, split):
        import time
        from helpers import ROOT
        with Sandbox() as box:
            env = dict(os.environ)
            term = ControllingPty([str(ROOT / "xframe"), "--db", str(box.db_path)], box.workspace, env)
            try:
                self.assertTrue(term.wait_for("Claude Code and Codex. One window. One chat.", 30))
                term.pump(1.5)
                os.write(term.master, b"a")
                term.pump(0.3)
                parts = [reply[:split], reply[split:]] if split else [reply]
                for part in parts:
                    os.write(term.master, part)
                    term.pump(0.05)
                os.write(term.master, b"\x1b[122u")         # "z", kitty-encoded: a real key
                term.pump(0.3)
                os.write(term.master, b"\r")
                deadline = time.monotonic() + 20
                while not box.turn_calls() and time.monotonic() < deadline:
                    term.pump(0.1)
                return [c["argv"][-1] for c in box.turn_calls()]
            finally:
                term.process.kill()
                term.process.wait(5)
                os.close(term.master)

    def test_dropped_whole_and_split(self):
        for reply in self.REPLIES:
            for split in (0, 1, 2, 4, len(reply) - 1):
                with self.subTest(reply=reply, split=split):
                    self.assertEqual(self.typed_between(reply, split), ["az"])

    def test_the_guard_alone(self):
        from ui.paste import TerminalReplies
        guard = TerminalReplies()
        self.assertEqual(guard.strip("a\x1b[>0;10;1cz"), "az")
        self.assertEqual(guard.strip("a\x1b[?1uz"), "az")
        self.assertEqual(guard.strip("\x1b[97;5u\x1b[13u\x1b[1;5A\x1b[c"), "\x1b[97;5u\x1b[13u\x1b[1;5A\x1b[c")
        self.assertEqual(guard.strip("\x1b[>0;10"), "")             # held: the rest is on its way
        self.assertEqual(guard.strip(";1cq"), "q")


class PasteLineCount(unittest.TestCase):
    """Leftover 3: lines counted as a person would."""

    def test_counts(self):
        from ui.composer import size_words
        cases = {"a": "1 line", "a\n": "1 line", "a\nb": "2 lines", "a\nb\n": "2 lines", "a\n\n": "2 lines",
                 "x\n" * 30001: "30,001 lines", ("x\n" * 30000) + "x": "30,001 lines"}
        for text, words in cases.items():
            with self.subTest(text=text[:8]):
                self.assertTrue(size_words(text).startswith(words + ","), size_words(text))


if __name__ == "__main__":
    unittest.main()
