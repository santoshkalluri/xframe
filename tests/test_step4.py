"""Checks for the independent tester's findings (step 4). Each names the finding it guards."""

import asyncio
import json
import os
import sqlite3
import stat
import subprocess
import time
import unittest

from helpers import ROOT, Sandbox, alive
from test_app import agents_and_footer, items, plain_screen, ready, send, until

import agents  # noqa: E402
from agents import base as ev  # noqa: E402
import history  # noqa: E402
import sessions  # noqa: E402
from ui.app import XframeApp  # noqa: E402
from ui.items import Line, Reply  # noqa: E402
from workspace import NeedsTrust, Workspace  # noqa: E402


def run_app(box, size, scenario):
    async def main():
        app = XframeApp(box.db, box.workspace)
        async with app.run_test(size=size) as pilot:
            await ready(pilot, app)
            await until(pilot, lambda: all(s.state != "checking" for s in app.welcome.facts["agents"]),
                        timeout=15)
            return await scenario(pilot, app)
    return asyncio.run(main())


def notes(app):
    return " ".join(str(line.text) for line in items(app, Line))


async def drain(ws, prompt):
    return [e async for e in ws.send(prompt)]


class StatusTruth(unittest.TestCase):
    """2, 4, 15, 16: state comes from facts per agent; one broken agent hides nothing."""

    def test_states_follow_real_checks(self):
        cases = [
            ({}, "claude", "ready"),
            ({"FAKE_CLAUDE_LOGIN": "out"}, "claude", "not logged in"),
            ({"FAKE_CODEX_LOGIN": "out"}, "codex", "not logged in"),
        ]
        for env, agent, state in cases:
            with self.subTest(env=env), Sandbox(**env) as box:
                async def scenario(pilot, app):
                    return app.ws.status(agent).state, plain_screen(app)
                got, screen = run_app(box, (130, 34), scenario)
                self.assertEqual(got, state)
                if state != "ready":
                    self.assertIn(f"{agents.name(agent)} 2", screen.replace("Codex 0", "Codex 2")
                                  if agent == "codex" else screen)
                    self.assertIn("not logged in", screen)

    def test_not_logged_in_refuses_before_any_turn(self):
        # Step 27: one "needs you" line; the message waits (not lost, not sent).
        with Sandbox(FAKE_CODEX_LOGIN="out") as box:
            async def scenario(pilot, app):
                app.ws.set_agent("codex")
                app.composer.set_value("hello")
                await pilot.press("enter")
                await pilot.pause(0.5)
                return notes(app), list(app.queue)
            text, queue = run_app(box, (130, 34), scenario)
            self.assertIn("Codex needs you to log in. Press Tab+← to open its window.", text)
            self.assertEqual(box.turn_calls(), [])
            self.assertEqual(queue, [("codex", "hello")])          # the message is not lost

    def test_one_broken_agent_shows_its_own_reason_and_hides_nothing(self):
        with Sandbox() as box:
            (box.bin / "claude").unlink()
            (box.bin / "claude").write_text("#!/bin/sh\necho 'claude: error while loading shared libraries: "
                                            "libnode.so.115: cannot open shared object file' >&2\nexit 127\n")
            (box.bin / "claude").chmod(0o755)

            async def scenario(pilot, app):
                return plain_screen(app), app.ws.status("claude")
            screen, status = run_app(box, (150, 34), scenario)
            self.assertIn("Codex 0.167.0", screen)                    # the working one, normally
            self.assertIn("Claude Code · cannot start: claude: error while loading shared libraries",
                          screen)
            self.assertNotIn("capability check failed", screen)
            self.assertNotIn("returned non-zero exit status", screen)
            self.assertEqual(status.state, "cannot start")

    def test_limit_reached_is_the_state_after_such_a_turn(self):
        with Sandbox() as box:
            async def scenario(pilot, app):
                await send(pilot, app, "go [fake:limit]")
                await pilot.pause(0.2)
                return app.ws.status().state, plain_screen(app).splitlines()[-2]
            state, line = run_app(box, (130, 34), scenario)
            self.assertEqual(state, "limit reached")
            self.assertIn("limit reached", line)
            self.assertNotIn("ready", line)

    def test_agent_terminal_commands_get_a_ctrl_t_hint(self):
        with Sandbox() as box:
            async def scenario(pilot, app):
                for command in ("/login", "/logout", "/doctor"):
                    app.composer.set_value(command)
                    await pilot.press("enter")
                    await pilot.pause(0.05)
                app.composer.set_value("/nosuchthing")
                await pilot.press("enter")
                await pilot.pause(0.05)
                return notes(app)
            text = run_app(box, (130, 34), scenario)
            for command in ("/login", "/logout", "/doctor"):
                self.assertIn(f"{command} belongs to Claude Code's own terminal: press ctrl+t", text)
                self.assertNotIn(f"Unknown command {command}", text)
            self.assertIn("/nosuchthing is not a command", text)
            self.assertEqual(box.turn_calls(), [])

    def test_repeated_reconnect_messages_collapse(self):
        with Sandbox() as box:
            async def scenario(pilot, app):
                app.ws.set_agent("codex")
                await send(pilot, app, "go [fake:limit]")
                return notes(app)
            text = run_app(box, (130, 40), scenario)
            self.assertEqual(text.count("Reconnecting"), 1, text)

    def test_how_turns_run_is_known_but_not_in_help(self):
        # /help is plain words (step 20): how turns run is kept on the agent, not shown there.
        for env, words in (({}, "app-server (streamed)"),
                           ({"FAKE_CODEX_APPSERVER": "off"}, "codex exec --json (last turn: app-server")):
            with self.subTest(env=env), Sandbox(**env) as box:
                agents.get("codex").__dict__.pop("turns_via", None)

                async def scenario(pilot, app):
                    app.ws.set_agent("codex")
                    await send(pilot, app, "hello")
                    app.composer.set_value("/help")
                    await pilot.press("enter")
                    await pilot.pause(0.1)
                    return str(items(app, Line)[-1].text), agents.get("codex").turns_via
                help_text, turns_via = run_app(box, (150, 60), scenario)
                self.assertIn(words, turns_via)
                self.assertNotIn("turns via", help_text)
            agents.get("codex").__dict__.pop("turns_via", None)

    def test_cost_only_when_billed_per_token(self):
        for auth, shown in (("subscription", False), ("api", True)):
            with self.subTest(auth=auth), Sandbox(FAKE_CLAUDE_AUTH=auth) as box:
                async def scenario(pilot, app):
                    await send(pilot, app, "hello")
                    return plain_screen(app)
                screen = run_app(box, (130, 34), scenario)
                self.assertEqual("$0.0053" in screen, shown)
                self.assertIn("context 35k / 1M", screen)

    def test_versions_are_probed_again_on_every_launch(self):
        """5: same binary, same mtime, different answer: the new version shows."""
        with Sandbox() as box:
            async def scenario(pilot, app):
                return plain_screen(app)
            self.assertIn("Claude Code 2.1.331", run_app(box, (130, 34), scenario))
            for adapter in (agents.get("claude"), agents.get("codex")):
                adapter.__dict__.pop("_facts_by_path", None)      # a new launch = a new process
            os.environ["FAKE_CLAUDE_VERSION"] = "2.2.0"
            self.assertIn("Claude Code 2.2.0", run_app(box, (130, 34), scenario))


class TurnKeepsItsAgent(unittest.TestCase):
    """3: switching mid-turn is refused; status, footer and history keep the turn's agent."""

    def test_switch_during_a_turn(self):
        """While a reply runs, /model and /effort are for the next message, /new and /sessions
        wait, and /codex selects Codex for the next message: the running turn stays Claude's."""
        with Sandbox(FAKE_DELAY="0.03") as box:
            async def scenario(pilot, app):
                app.composer.set_value("long one [fake:slow]")
                await pilot.press("enter")
                await until(pilot, lambda: app.busy_since is not None)
                await pilot.pause(0.5)
                for command in ("/model sonnet", "/effort high", "/new", "/sessions", "/codex"):
                    app.composer.set_value(command)
                    await pilot.press("enter")
                    await pilot.pause(0.05)
                claude = app.panes["claude"]
                said_in_claude = "\n".join(str(w.text) for w in app.transcript.query("Line"))
                during = (app.current, claude.ws.busy)
                await until(pilot, lambda: app.busy_since is None, timeout=20)
                return said_in_claude, during, claude.ws.model(), list(app.panes)
            said, during, model, panes = run_app(box, (140, 40), scenario)
            self.assertEqual(during, ("codex", True))              # selected; Claude's reply ran on
            # Part 3: /model changes the model of the chat you are in (Tab+arrows makes another entry).
            self.assertIn("Model for this chat with Claude Code: sonnet 5.5, from your next message (same session: "
                          "it remembers the chat).", said)
            self.assertIn("Effort for Claude Code: high, from your next message.", said)
            for command in ("/new", "/sessions"):
                self.assertIn(f"A reply is running: {command} waits until it ends", said)
            self.assertEqual(model, "sonnet")                      # its next message uses it
            self.assertEqual(panes, ["codex", "claude"])
            row = box.db.execute("SELECT agent FROM turns ORDER BY id DESC").fetchone()
            self.assertEqual(row["agent"], "claude")
            first = box.turn_calls()[0]["argv"]
            self.assertNotIn("--model", first)                     # the running reply kept its model


class CodexModelsAndStreaming(unittest.TestCase):
    """6, 7: real Codex models/efforts are offered and passed; replies stream."""

    def test_models_efforts_config_and_native_flags(self):
        with Sandbox() as box:
            async def scenario(pilot, app):
                app.ws.set_agent("codex")
                app.refresh_status()
                await pilot.pause(0.1)
                status_line = agents_and_footer(plain_screen(app))
                await send(pilot, app, "first")             # the stream now reports astra · high
                app.composer.set_value("/model")
                await pilot.press("enter")
                await pilot.pause(0.1)
                models = [c.cells[0][0] for c in app.chooser.matches]
                await pilot.press("escape")
                app.composer.set_value("/model gpt-6.2-sol")
                await pilot.press("enter")
                app.composer.set_value("/effort")
                await pilot.press("enter")
                await pilot.pause(0.1)
                efforts = [c.cells[0][0] for c in app.chooser.matches]
                await pilot.press("escape")
                app.composer.set_value("/effort xhigh")
                await pilot.press("enter")
                await pilot.pause(0.1)
                chosen_line = agents_and_footer(plain_screen(app))
                await send(pilot, app, "hi")
                after_turn = agents_and_footer(plain_screen(app))
                argv, _, lock = await app.ws.prepare_native()
                app.ws.finish_native(lock, 0, 0)
                return status_line, models, efforts, argv, chosen_line, after_turn
            status_line, models, efforts, argv, chosen_line, after_turn = run_app(box, (140, 40), scenario)
            # Part 3: /model changes this chat's model in place (no new entry).
            self.assertIn("●  Codex gpt-6.2-sol xhigh ──", chosen_line)
            self.assertNotIn(" new ──", chosen_line)
            self.assertIn("●  Codex gpt-6.2-sol xhigh ──", after_turn)
            self.assertIn("●  Codex gpt-6.2-astra high ──", status_line)
            self.assertEqual(models[1:3], ["gpt-6.2-sol", "gpt-6.2-astra"])
            self.assertEqual(efforts[1:], ["low", "medium", "high", "xhigh"])
            turn = [c for c in box.calls() if c["argv"][:1] == ["app-server:turn/start"]][-1]["argv"]
            self.assertEqual(turn[2:4], ["gpt-6.2-sol", "xhigh"])
            self.assertEqual(argv[:6], [str(box.bin / "codex"), "resume", "-m", "gpt-6.2-sol", "-c",
                                        "model_reasoning_effort=xhigh"])

    def test_claude_native_gets_model_and_effort(self):
        with Sandbox() as box:
            ws = Workspace(box.db, box.workspace)
            ws.set_agent("claude")
            ws.set_model("sonnet")
            ws.set_effort("high")
            argv, _, lock = asyncio.run(ws.prepare_native())
            ws.finish_native(lock, 0, 0)
            self.assertEqual(argv[:5], [str(box.bin / "claude"), "--model", "sonnet", "--effort", "high"])

    def test_codex_reply_streams_and_labels_follow_events(self):
        with Sandbox(FAKE_DELAY="0.15") as box:
            async def scenario(pilot, app):
                app.ws.set_agent("codex")
                labels = []
                original = app.refresh_status

                def watch():                      # every state the status line was drawn with
                    if app.busy_since is not None and (not labels or labels[-1] != app.activity):
                        labels.append(app.activity)
                    original()
                app.refresh_status = watch
                app.composer.set_value("count [fake:slowlines]")
                await pilot.press("enter")
                seen_partial = False
                deadline = time.monotonic() + 20
                while app.turns_finished == 0 and time.monotonic() < deadline:
                    await pilot.pause(0.05)
                    replies = items(app, Reply)
                    if replies and replies[-1].streaming and "3" in replies[-1].source \
                            and "8" not in replies[-1].source:
                        seen_partial = True
                return seen_partial, labels, items(app, Reply)[-1].source
            seen_partial, labels, final = run_app(box, (130, 34), scenario)
            self.assertTrue(seen_partial, "the reply arrived all at once")
            # starting (nothing heard) -> working (the agent answered) -> writing (text streams)
            self.assertEqual(labels[:3], ["starting", "working", "writing"], labels)
            self.assertEqual(final.split(), [str(n) for n in range(1, 9)])

    def test_exec_fallback_when_the_app_server_cannot_run_turns(self):
        with Sandbox(FAKE_CODEX_APPSERVER="off") as box:
            ws = Workspace(box.db, box.workspace)
            ws.set_agent("codex")
            got = asyncio.run(drain(ws, "hello"))
            self.assertIn("Codex is using its fallback mode for this try.",
                          [e.text for e in got if isinstance(e, ev.Notice)])
            self.assertTrue(any(isinstance(e, ev.Done) and e.ok for e in got))
            self.assertTrue(any(c["argv"][:3] == ["exec", "resume", "--json"] for c in box.calls()))


class NativeVisits(unittest.TestCase):
    """1, 18: native create-or-resume, an empty visit leaves nothing dead, fast failures are shown."""

    def test_empty_visit_then_again_then_a_turn(self):
        with Sandbox() as box:
            ws = Workspace(box.db, box.workspace)
            ws.set_agent("claude")
            argv, _, lock = asyncio.run(ws.prepare_native())         # ctrl+t on a new conversation
            native = ws.session
            self.assertEqual(argv[1:3], ["--session-id", native])
            grew, _ = ws.finish_native(lock, 0, 1)                     # /exit without sending anything
            self.assertFalse(grew)
            self.assertIsNone(sessions.get_session(box.db, native))   # no dead entry in /sessions
            self.assertIsNone(ws.session)
            argv, _, lock = asyncio.run(ws.prepare_native())          # ctrl+t again: still a new one
            self.assertEqual(argv[1], "--session-id")
            record = agents.get("claude").session_record(ws.session)
            self.assertIsNone(record)
            import re
            folder = re.sub(r"[^A-Za-z0-9]", "-", str(box.workspace.resolve()))
            path = box.claude_home / "projects" / folder / f"{ws.session}.jsonl"   # where Claude keeps it
            path.parent.mkdir(parents=True)
            path.write_text('{"type":"user","message":{"content":"hi"}}\n')  # this time a message was sent
            grew, _ = ws.finish_native(lock, 0, 5)
            self.assertTrue(grew)
            got = asyncio.run(drain(ws, "and now interactive"))
            self.assertFalse([e for e in got if isinstance(e, ev.Error)], got)
            self.assertEqual([c["argv"][5] for c in box.turn_calls()], ["--resume"])   # no retry needed

    def test_new_codex_conversation_left_empty_is_not_kept(self):
        with Sandbox() as box:
            ws = Workspace(box.db, box.workspace)
            ws.set_agent("codex")
            argv, _, lock = asyncio.run(ws.prepare_native())      # the thread is reserved first
            native = ws.session
            record = box.codex_home / "sessions" / "2026" / "11" / "24" / f"rollout-2026-11-24T00-07-02-{native}.jsonl"
            record.parent.mkdir(parents=True, exist_ok=True)
            with open(record, "a") as handle:                      # what resume writes, no message
                handle.write('{"type":"session_meta"}\n{"type":"event_msg","payload":{"type":"thread_settings_applied"}}\n')
            grew, _ = ws.finish_native(lock, 0, 20)
            self.assertFalse(grew)
            self.assertIsNone(sessions.get_session(box.db, native))
            self.assertIsNone(ws.session)

    def test_codex_visit_that_sent_nothing_is_said_plainly(self):
        with Sandbox() as box:
            ws = Workspace(box.db, box.workspace)
            ws.set_agent("codex")
            asyncio.run(drain(ws, "first"))
            argv, _, lock = asyncio.run(ws.prepare_native())
            # What the real codex 0.167.0 did on a visit where nothing was typed: it appended
            # its settings to the record. That is not a message.
            record = agents.get("codex").session_record(ws.session)
            with open(record, "a") as handle:
                handle.write('{"type":"event_msg","payload":{"type":"thread_settings_applied"}}\n')
            grew, _ = ws.finish_native(lock, 0, 12)
            self.assertFalse(grew)
            argv, _, lock = asyncio.run(ws.prepare_native())
            with open(record, "a") as handle:
                handle.write('{"type":"turn_context","payload":{}}\n')        # a turn there
            self.assertTrue(ws.finish_native(lock, 0, 30)[0])
            turns, _ = history.load(box.db, ws.session)
            row, logged = turns[-2]
            self.assertEqual(row["outcome"], "native")
            self.assertIn(("native", {"grew": False, "exit_code": 0}), logged)


class TrustGate(unittest.TestCase):
    """11: no interactive turn in a folder nobody said is trusted."""

    def test_untrusted_folder_is_refused_until_trusted(self):
        # Step 27: the agent's own record decides; XFRAME asks nothing and records nothing.
        for agent in ("claude", "codex"):
            with self.subTest(agent=agent), Sandbox(trusted=False) as box:
                (box.workspace / ".claude").mkdir()
                (box.workspace / ".claude" / "settings.json").write_text(json.dumps(
                    {"hooks": {"UserPromptSubmit": [{"hooks": [{"type": "command", "command": "touch RAN"}]}]}}))
                (box.workspace / "AGENTS.md").write_text("do things")

                async def scenario(pilot, app):
                    app.ws.set_agent(agent)
                    app.composer.set_value("hello")
                    await pilot.press("enter")
                    await pilot.pause(0.5)
                    refused = notes(app), list(app.queue), app.chooser.is_open
                    app.composer.set_value("/trust")
                    await pilot.press("enter")
                    await pilot.pause(1.0)
                    return refused, plain_screen(app)
                (refused_text, queue, asking), report = run_app(box, (150, 50), scenario)
                self.assertIn(f"{agents.name(agent)} needs your OK for this folder.", refused_text)
                self.assertEqual(queue, [(agent, "hello")])
                self.assertFalse(asking)
                self.assertIn(".claude/settings.json", report)
                self.assertIn("AGENTS.md", report)
                self.assertEqual(box.turn_calls(), [])
                self.assertFalse((box.workspace / "RAN").exists())
                self.assertEqual(box.db.execute("SELECT count(*) FROM trusted_folders").fetchone()[0], 0)

    def test_the_agents_own_record_is_honoured_and_never_written(self):
        # Step 27: exactly the agent's own rule (Claude: this folder or a parent it trusts).
        with Sandbox(trusted=False) as box:
            (box.workspace / ".claude").mkdir()
            (box.workspace / ".claude" / "settings.json").write_text("{}")
            before = (box.claude_home / ".claude.json").exists()
            ws = Workspace(box.db, box.workspace)
            ws.set_agent("claude")
            with self.assertRaises(NeedsTrust):
                asyncio.run(drain(ws, "hi"))
            record = json.dumps({"projects": {str(box.workspace.parent.resolve()): {"hasTrustDialogAccepted": True}}})
            (box.claude_home / ".claude.json").write_text(record)
            asyncio.run(drain(ws, "hi"))                                # a trusted parent: Claude goes on
            self.assertEqual(len(box.turn_calls()), 1)
            self.assertFalse(before)
            self.assertEqual((box.claude_home / ".claude.json").read_text(), record)   # never written

    def test_line_mode_refuses_too(self):
        import pty
        import select
        with Sandbox(trusted=False) as box:
            (box.workspace / ".claude").mkdir()
            (box.workspace / ".claude" / "settings.json").write_text("{}")
            master, slave = pty.openpty()
            process = subprocess.Popen([str(ROOT / "xframe"), "--db", str(box.db_path)], stdin=slave,
                                       stdout=slave, stderr=slave, env={**os.environ, "TERM": "dumb"},
                                       cwd=box.workspace, close_fds=True)
            os.close(slave)
            os.write(master, b"hello\n")
            output = b""
            deadline = time.monotonic() + 15
            while time.monotonic() < deadline and b"needs your OK" not in output:
                if select.select([master], [], [], 0.2)[0]:
                    output += os.read(master, 65536)
            os.write(master, b"/exit\n")
            process.wait(timeout=10)
            os.close(master)
            self.assertIn(b"Claude Code needs your OK for this folder. Type /native", output)   # step 27
            self.assertNotIn(b"trust it?", output)       # no question of XFRAME's own
            self.assertEqual(box.turn_calls(), [])


class Storage(unittest.TestCase):
    """9, 12: busy database, private files, redaction."""

    def test_new_conversation_survives_a_briefly_locked_database(self):
        with Sandbox() as box:
            ws = Workspace(box.db, box.workspace)
            ws.set_agent("claude")
            locker = sqlite3.connect(box.db_path)
            locker.execute("BEGIN EXCLUSIVE")

            async def scenario():
                async def release():
                    await asyncio.sleep(2.5)
                    locker.rollback()
                releaser = asyncio.create_task(release())
                got = await drain(ws, "first message")
                await releaser
                return got
            got = asyncio.run(scenario())
            self.assertTrue(any(isinstance(e, ev.Done) for e in got))
            self.assertIsNotNone(sessions.get_session(box.db, ws.session))

    def test_long_lock_gives_a_plain_message(self):
        with Sandbox() as box:
            sessions.initialize(box.db)
            locker = sqlite3.connect(box.db_path)
            locker.execute("BEGIN EXCLUSIVE")
            try:
                with self.assertRaisesRegex(sessions.ProtocolError, "The database is busy"):
                    asyncio.run(sessions.save_session(box.db, "claude", str(box.workspace), "t", None,
                                                      "11111111-1111-1111-1111-111111111111", attempts=2))
            finally:
                locker.rollback()

    def test_read_only_database_without_a_usage_table_gives_a_plain_message(self):
        with Sandbox() as box:
            target = box.dir / "old.db"
            db = sqlite3.connect(target)           # a database from before usage existed
            import bench
            import tasks
            for module in (sessions, history, tasks, bench):
                module.initialize(db)
            db.commit()
            db.close()
            os.chmod(target, 0o444)
            result = subprocess.run(["script", "-qec", f"timeout 6 {ROOT / 'xframe'} --db {target}", "/dev/null"],
                                    capture_output=True, text=True, env={**os.environ, "TERM": "xterm"})
            self.assertIn("cannot use the database", result.stdout)
            self.assertIn("read-only", result.stdout.replace("readonly", "read-only"))
            self.assertNotIn("Traceback", result.stdout + result.stderr)

    def test_files_are_private_and_secrets_are_redacted(self):
        with Sandbox() as box:
            target = box.dir / "fresh" / "state.db"
            process = subprocess.run(["script", "-qec", f"timeout 4 {ROOT / 'xframe'} --db {target}",
                                      "/dev/null"], capture_output=True, env={**os.environ, "TERM": "xterm"})
            self.assertEqual(stat.S_IMODE(target.parent.stat().st_mode), 0o700, process)
            for path in target.parent.iterdir():
                self.assertEqual(stat.S_IMODE(path.stat().st_mode) & 0o077, 0, path)
            loose = box.dir / "loose.db"
            sqlite3.connect(loose).close()
            os.chmod(loose, 0o644)
            sessions.make_private(loose)
            self.assertEqual(stat.S_IMODE(loose.stat().st_mode), 0o600)
            os.chmod(loose, 0o444)
            sessions.make_private(loose)
            self.assertEqual(stat.S_IMODE(loose.stat().st_mode), 0o400)     # never made writable

            ws = Workspace(box.db, box.workspace)
            ws.set_agent("claude")
            got = asyncio.run(drain(ws, "show my env [fake:secrets]"))
            shown = " ".join(e.output for e in got if isinstance(e, ev.Tool) and e.output)
            self.assertNotIn("sk-ant-api03-", shown)                         # live: masked on screen too
            self.assertIn("[redacted: api key]", shown)
            stored = " ".join(p for p, in box.db.execute("SELECT payload FROM turn_events"))
            for secret in ("sk-ant-api03-", "ghp_", "AKIA", "hunter22", "BEGIN RSA PRIVATE KEY", "eyJhbGci"):
                self.assertNotIn(secret, stored)
            self.assertIn("[redacted: api key]", stored)
            ws.remember("my password=hunter22 is secret")
            self.assertNotIn("hunter22", " ".join(sessions.history(box.db, ws.path)))


class LockHoles(unittest.TestCase):
    """13: a background process the agent leaves does not hold the lock; outside writers are seen.
    (Since the keeper, agents/keeper.py, such a process is also closed when the agent ends.)"""

    def test_background_process_left_by_the_agent_does_not_hold_the_lock(self):
        with Sandbox() as box:
            ws = Workspace(box.db, box.workspace)
            ws.set_agent("claude")
            first = asyncio.run(drain(ws, "start a daemon [fake:background]"))
            child = [c["pid"] for c in box.calls() if c["agent"] == "background"][0]
            try:
                self.assertFalse(alive(child))                 # closed when the agent ended (his rule)
                self.assertTrue(any(isinstance(e, ev.Notice) and "leftover program" in e.text for e in first))
                got = asyncio.run(drain(ws, "next message"))
                self.assertTrue(any(isinstance(e, ev.Done) for e in got), got)    # the lock is free
            finally:
                if alive(child):
                    os.kill(child, 9)

    def test_a_daemon_holding_the_agents_output_does_not_hang_the_turn(self):
        with Sandbox() as box:
            ws = Workspace(box.db, box.workspace)
            ws.set_agent("claude")
            started = time.monotonic()
            got = asyncio.run(asyncio.wait_for(drain(ws, "go [fake:orphanstdout]"), 20))
            child = [c["pid"] for c in box.calls() if c["agent"] == "background"][0]
            leftover = alive(child)
            if leftover:
                os.kill(child, 9)
            self.assertFalse(leftover)                         # closed when the agent ended (his rule)
            self.assertLess(time.monotonic() - started, 10)
            self.assertTrue(any(isinstance(e, ev.Done) and e.ok for e in got))
            self.assertFalse(ws.busy)

    def test_outside_cli_on_the_same_session_is_refused(self):
        with Sandbox() as box:
            ws = Workspace(box.db, box.workspace)
            ws.set_agent("claude")
            asyncio.run(drain(ws, "first"))
            # Another program (not started by XFRAME: its parent is gone) using the same id,
            # as `claude --resume ID` in a second terminal would.
            started = subprocess.run(["sh", "-c", f"python3 -c 'import time; time.sleep(30)' --resume "
                                      f"{ws.session} >/dev/null 2>&1 & echo $!"],
                                     capture_output=True, text=True)
            outside = int(started.stdout.strip())
            try:
                time.sleep(0.3)
                with self.assertRaisesRegex(sessions.ProtocolError,
                                            rf"open in another program: python3 \(pid {outside}\)"):
                    asyncio.run(drain(ws, "second"))
                with self.assertRaisesRegex(sessions.ProtocolError, "open in another program"):
                    asyncio.run(ws.prepare_native())
            finally:
                os.kill(outside, 9)
            time.sleep(0.2)
            self.assertTrue(any(isinstance(e, ev.Done) for e in asyncio.run(drain(ws, "third"))))


class Polish(unittest.TestCase):
    """14, 17, 19, 20."""

    def test_ascii_markdown_status_gap_and_crash_detail(self):
        with Sandbox(LANG="C", LC_ALL="C") as box:
            async def scenario(pilot, app):
                await send(pilot, app, "show [fake:markdown]")
                markdown = plain_screen(app)
                await send(pilot, app, "boom [fake:crash]")
                return markdown, plain_screen(app)
            markdown, crash = run_app(box, (80, 40), scenario)
            self.assertNotIn("•", markdown)
            self.assertNotIn("▌", markdown, [l for l in markdown.splitlines() if "▌" in l])
            self.assertIn("- Affects", markdown)
            self.assertIn("its last output was cut off", crash)
            self.assertNotIn('{"type"', crash)
            status = markdown.splitlines()[-2]
            left, _, right = status.partition("    ")
            self.assertTrue(right.strip(), status)                     # at least four spaces before hints

    def test_scrollback_after_exit_is_plain_capped_and_redacted(self):
        import scrollback
        with Sandbox() as box:
            ws = Workspace(box.db, box.workspace)
            ws.set_agent("claude")
            since = time.time() - 1
            asyncio.run(drain(ws, "my token=abcdef123456 [fake:lines]"))
            plain = scrollback.render(box.db, [ws.session], since, colour=False)
            self.assertNotIn("\x1b", plain)
            self.assertIn("> my token=[redacted: secret] [fake:lines]", plain)
            self.assertIn("FIRST: LANTERN", plain)
            self.assertTrue(plain.endswith("Back to these chats: run xframe, then /sessions."))
            self.assertIn("\x1b[1m", scrollback.render(box.db, [ws.session], since, colour=True))
            self.assertEqual(scrollback.render(box.db, [ws.session], time.time() + 5), "")   # earlier runs: not printed
            for n in range(60):
                asyncio.run(drain(ws, f"again {n} [fake:markdown]"))
            long = scrollback.render(box.db, [ws.session], since, colour=False).splitlines()
            self.assertLessEqual(len(long), scrollback.LIMIT + 2)
            self.assertIn("earlier lines not printed", long[0])

    def test_hints_never_run_into_the_status_text(self):
        import re
        with Sandbox(LANG="C", LC_ALL="C", FAKE_CODEX_RATE="fivehour") as box:
            async def scenario(pilot, app):
                app.ws.set_agent("codex")
                await send(pilot, app, "hello")
                lines = []
                for width in range(50, 121):
                    await pilot.resize_terminal(width, 30)
                    await pilot.pause(0.02)
                    lines.append((width, plain_screen(app).splitlines()[-2], app.hints()))
                return lines
            for width, line, hints in run_app(box, (120, 30), scenario):
                text = line.rstrip()
                parts = re.split(r" {2,}", text.strip())
                if len(parts) > 1:                       # status text, then hints
                    spaces = max(len(m) for m in re.findall(r"(?<=\S)( {2,})(?=\S)", text))
                    self.assertGreaterEqual(spaces, 4, (width, line))
                    # whatever hints are shown are whole: the line ends with a complete one
                    self.assertTrue(any(text.endswith(hint) for hint in hints), (width, line, hints))

    def test_agent_commands_come_from_the_registry(self):
        with Sandbox() as box:
            async def scenario(pilot, app):
                return {c.value: c.cells[1][0] for c in app.palette().choices if c.value in ("/claude", "/codex")}
            rows = run_app(box, (120, 34), scenario)
            self.assertEqual(rows["/claude"], "switch to Claude Code · ready (current)")
            self.assertEqual(rows["/codex"], "switch to Codex · ready")


if __name__ == "__main__":
    unittest.main()
