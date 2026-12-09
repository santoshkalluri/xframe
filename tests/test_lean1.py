"""Per-launch compaction limits. Compare the arguments received by the stand-ins."""
import asyncio
import os
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

from helpers import ROOT, Sandbox
from test_app import until
from test_phase2 import run_try
from test_step16 import run, send, to
from test_step17 import Window
from test_team import card, start_team, team_box

from agents import profiles
from agents.base import Exit
from controller.store import Store
import sessions
from workspace import SessionStarted, Workspace


CLAUDE = ["-p", "--verbose", "--output-format", "stream-json", "--include-partial-messages",
          "--input-format", "stream-json", "--replay-user-messages"]


def options(kind, limit):
    if not limit:
        return []
    if kind == "claude":
        return ["--autocompact", str(limit)]
    return ["-c", f"model_auto_compact_token_limit={limit}"]


def workspace(box, kind, limit=None):
    ws = Workspace(box.db, box.workspace)
    ws.set_agent(kind)
    if limit:
        sessions.set_setting(box.db, f"compact_at:{kind}", str(limit))
    return ws


def turn(ws, prompt):
    async def go():
        return [e async for e in ws.send(prompt)]
    events = asyncio.run(go())
    if not isinstance(events[-1], Exit) or events[-1].code != 0:
        raise AssertionError(events)
    return events


def launches(box, kind):
    # A stand-in also logs its protocol messages. Keep the actual launch once per process.
    calls = {}
    for call in box.calls():
        if call["agent"] == kind:
            calls.setdefault(call["pid"], call)
    return list(calls.values())


def line_mode(box, *commands):
    entry = """import cli, sys
from pathlib import Path
db, error = cli.open_workspace_db(Path(sys.argv[1]))
if error:
    sys.exit(error)
sys.exit(cli.interactive(db))
"""
    return subprocess.run([sys.executable, "-c", entry, str(box.db_path)],
                          cwd=box.workspace, input="\n".join((*commands, "/exit", "")),
                          env={**os.environ, "XFRAME_PLAIN": "1", "PYTHONPATH": str(ROOT)}, text=True,
                          capture_output=True, check=True, timeout=30).stdout


class CompactAt(unittest.TestCase):
    def test_first_and_resumed_turns_and_probes(self):
        for kind in ("claude", "codex"):
            for limit in (None, 150000):
                with self.subTest(kind=kind, limit=limit), Sandbox() as box:
                    ws = workspace(box, kind, limit)
                    turn(ws, "first")
                    sid = ws.session
                    turn(ws, "second")
                    self.assertEqual(ws.session, sid)
                    asyncio.run(ws.refresh_usage())
                    calls = launches(box, kind)
                    chats = [c["raw_argv"] for c in calls if c["cwd"] == str(box.workspace)]
                    flags = options(kind, limit)
                    if kind == "claude":
                        expected = [[*flags, *CLAUDE, flag, sid] for flag in ("--session-id", "--resume")]
                    else:
                        expected = [[*flags, "app-server"]] * 2
                    self.assertEqual(chats, expected)
                    probes = [c["raw_argv"] for c in calls if c["cwd"] != str(box.workspace)]
                    self.assertIn(["--help"], probes)
                    self.assertIn(["--version"], probes)
                    allowed = [["--version"], ["--help"], ["auth", "status"], ["app-server"],
                               ["exec", "resume", "--help"],
                               ["-p", "--input-format", "stream-json", "--output-format", "stream-json",
                                "--verbose", "--no-session-persistence"]]
                    self.assertTrue(all(p in allowed for p in probes), probes)

    def test_codex_exec_fallback(self):
        for limit in (None, 200000):
            with self.subTest(limit=limit), Sandbox(FAKE_CODEX_APPSERVER="off") as box:
                ws = workspace(box, "codex", limit)
                ws.set_model("gpt-6.2-sol")
                ws.set_effort("high")
                turn(ws, "fallback")
                args = [c["raw_argv"] for c in launches(box, "codex") if c["cwd"] == str(box.workspace)]
                flags = options("codex", limit)
                self.assertEqual(args, [[*flags, "app-server"], [*flags, "exec", "resume", "--json", "--model",
                                      "gpt-6.2-sol", "-c", "model_reasoning_effort=high", ws.session, "-"]])

    def test_claude_turn_keeps_its_checked_capabilities(self):
        with Sandbox() as box:
            ws = workspace(box, "claude", 150000)

            async def send_during_refresh():
                stream = ws.send("first")
                self.assertIsInstance(await anext(stream), SessionStarted)
                # A native-window recheck clears these facts until its new --help arrives.
                with patch.dict(ws.adapter._facts, clear=True):
                    events = [event async for event in stream]
                self.assertEqual(events[-1].code, 0)

            asyncio.run(send_during_refresh())
            call, = box.turn_calls()
            self.assertEqual(call["raw_argv"], [*options("claude", 150000), *CLAUDE, "--session-id", ws.session])

    def test_claude_retry(self):
        for limit in (None, 150000):
            with self.subTest(limit=limit), Sandbox() as box:
                ws = workspace(box, "claude", limit)
                # Force a stale resume decision. The stand-in rejects the unknown ID.
                with patch.object(ws.adapter, "fresh", return_value=False):
                    turn(ws, "retry")
                self.assertEqual([c["raw_argv"] for c in box.turn_calls()],
                                 [[*options("claude", limit), *CLAUDE, flag, ws.session]
                                  for flag in ("--resume", "--session-id")])

    def test_native_windows(self):
        for kind in ("claude", "codex"):
            for limit in (None, 150000):
                with self.subTest(kind=kind, limit=limit), tempfile.TemporaryDirectory() as folder:
                    window = Window(folder)
                    with Sandbox(**window.env()) as box:
                        workspace(box, kind, limit)

                        async def visit(pilot, app):
                            await to(pilot, app, kind)
                            def versions():
                                return sum(c["argv"] == ["--version"] for c in launches(box, kind))

                            before = versions()
                            await send(pilot, app, "/native")
                            await until(pilot, lambda: "INTERACTIVE" in window.screen(), timeout=20)
                            sid = app.ws.session
                            window.close()
                            await until(pilot, lambda: kind not in app.windows, timeout=20)
                            await until(pilot, lambda: versions() > before and not any(
                                w.group == "probe" for w in app.workers), timeout=20)
                            return sid

                        sid = run(box, visit)
                        calls = [c["raw_argv"] for c in launches(box, kind) if c["cwd"] == str(box.workspace)]
                        args = ["--session-id", sid] if kind == "claude" else [
                            "resume", "-m", "gpt-6.2-astra", "-c", "model_reasoning_effort=high", sid]
                        self.assertEqual(calls, [[*options(kind, limit), *args]])

    def test_team_worker(self):
        for kind, model in (("claude", "sonnet"), ("codex", "gpt-6.2-sol")):
            for limit in (None, 150000):
                with self.subTest(kind=kind, limit=limit), Sandbox() as box:
                    workspace(box, kind, limit)
                    store = Store(box.db)
                    job = store.create_job("notes", box.workspace,
                                           [{"description": "read the note", "agent": kind, "model": model}],
                                           team={"supervisor": ["codex", ""], "workers": "all"})
                    store.approve_job(job, by="owner")
                    runner, _ = run_try(store, store.tasks(job)[0]["id"])
                    self.assertEqual(runner.outcome, "ended")
                    sid = store.attempt(runner.attempt_id)["native_id"]
                    args = [*CLAUDE, "--model", model, "--session-id", sid] if kind == "claude" else ["app-server"]
                    call, = box.turn_calls()
                    self.assertEqual(call["raw_argv"], [*options(kind, limit), *args])
                    self.assertIn("read the note", call["argv"][-1])

    def test_review_uses_the_reviewers_limit(self):
        from test_review import plain_partner, plain_source

        with Sandbox() as box:
            ws = plain_source(box, "Read the note.")
            plain_partner(box, ws)
            output = line_mode(box, "/compact-at claude 175k", f"/resume {ws.session}", "/review claude")
            self.assertIn("Claude Code 175k · Codex off", output)
            reviewer = box.turn_calls()[-1]
            self.assertEqual(reviewer["agent"], "claude")
            self.assertIn("Review instructions", reviewer["argv"][-1])
            self.assertEqual(reviewer["raw_argv"][:2], options("claude", 175000))

    def test_full_screen_commands_and_supervisor_advice(self):
        with team_box({"build the login form": {"write": "form.html", "report": "yes,yes,yes"}}) as box:
            async def scenario(pilot, app):
                self.assertIn("/compact-at", [choice.value for choice in app.palette().choices])
                self.assertIn("/compact-at", app.help_text()[0].plain)
                await send(pilot, app, "/compact-at codex 175k")
                self.assertRegex(app.usage_report()[0].plain, r"compact at\s+Codex 175k")
                await start_team(pilot, app)
                await pilot.press("enter")
                await card(pilot, app, 1)
                await pilot.press("escape")
                await send(pilot, app, "/compact-at off")
                self.assertNotIn("compact at", app.usage_report()[0].plain)

            run(box, scenario, size=(146, 50))
            advice, = [c for c in box.turn_calls() if c["argv"][-1].startswith("Advise on this try.")]
            self.assertEqual(advice["raw_argv"], [*options("codex", 175000), "app-server"])

    def test_refusals_preserve_both_choices(self):
        with Sandbox() as box:
            ws = workspace(box, "claude")
            def apply(words):
                return asyncio.run(ws.compact_at(words))

            apply("100k")
            apply("codex 1000000")
            for words in ("99999", "1001k", "150m", "-150000", "150.5k", "claude", "other 150k",
                          "codex off extra", "150k more", "1" * 5000):
                with self.subTest(words=words[:30]):
                    self.assertEqual(apply(words), "Use off or a compact limit from 100,000 to 1,000,000 tokens.")
                    self.assertEqual(apply(""), "Claude Code 100k · Codex 1000k")

    def test_line_mode_restart_help_and_usage(self):
        with Sandbox() as box:
            first = line_mode(box, "/help", "/compact-at", "/compact-at 150k", "/compact-at codex 200001")
            self.assertIn("/compact-at ", first)
            self.assertIn("Claude Code off · Codex off", first)
            self.assertIn("Claude Code 150k · Codex 150k", first)
            again = line_mode(box, "/compact-at", "/usage", "/compact-at claude off", "/usage")
            self.assertIn("Claude Code 150k · Codex 200001", again)
            self.assertIn("compact at  Claude Code 150k · Codex 200001", again)
            self.assertIn("compact at  Codex 200001", again)
            off = line_mode(box, "/compact-at off", "/usage")
            self.assertIn("Claude Code off · Codex off", off)
            self.assertNotIn("compact at  ", off)
            self.assertFalse(box.turn_calls())

    def test_old_claude_help(self):
        with Sandbox(FAKE_CLAUDE_OLD_HELP="1") as box:
            ws = workspace(box, "claude")
            text = asyncio.run(ws.compact_at("150k"))
            self.assertIn("This Claude Code version has no --autocompact switch.", text.splitlines())
            turn(ws, "old help")
            self.assertEqual(box.turn_calls()[0]["raw_argv"], [*CLAUDE, "--session-id", ws.session])
            self.assertEqual([c["argv"] for c in box.calls()].count(["--help"]), 1)

    def test_provider_uses_its_runtime_limit(self):
        self.addCleanup(profiles.unload)
        for kind in ("claude", "codex"):
            for limit in (None, 150000):
                with self.subTest(kind=kind, limit=limit), Sandbox(LOCAL_TEST_KEY="fixture") as box:
                    ws = workspace(box, kind, limit)
                    other = "codex" if kind == "claude" else "claude"
                    sessions.set_setting(box.db, f"compact_at:{other}", "200000")
                    row, = profiles.manage(box.db, "add", "local", runtime=kind, model="demo",
                                           endpoint="http://127.0.0.1:1/v1", key_env="LOCAL_TEST_KEY")
                    profiles.enable_live(box.db, row["id"])
                    profiles.load(box.db)
                    ws.set_agent(row["id"])
                    # The profile strips unrelated environment variables. Give its fake the test log and state.
                    env = {**ws.adapter.process_env(), **{k: v for k, v in os.environ.items() if k.startswith("FAKE_")}}
                    with patch.object(ws.adapter, "process_env", return_value=env):
                        turn(ws, "profile")
                    call, = box.turn_calls()
                    flags = options(kind, limit)
                    if kind == "claude":
                        expected = [*flags, *CLAUDE, "--model", "demo", "--session-id", ws.session]
                    else:
                        expected = [*flags, *ws.adapter.provider_options(), "app-server"]
                    self.assertEqual(call["raw_argv"], expected)
                    if kind == "codex":
                        env["FAKE_CODEX_APPSERVER"] = "off"
                        with patch.object(ws.adapter, "process_env", return_value=env):
                            turn(ws, "provider fallback")
                        fallback = box.turn_calls()[-1]["raw_argv"]
                        self.assertEqual(fallback, [*flags, *ws.adapter.provider_options(), "exec", "resume",
                                                    "--json", "--model", "demo", ws.session, "-"])
                    profiles.unload()
