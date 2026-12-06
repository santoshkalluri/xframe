"""The Codex tool-result cap, from the owner command to the stand-ins' raw arguments."""
import asyncio
import os
import unittest
from unittest.mock import patch

from helpers import Sandbox
from test_app import until
from test_lean1 import CLAUDE, launches, line_mode, turn, workspace
from test_phase2 import run_try
from test_step16 import run, send, to
from test_step17 import Window
from test_team import card, start_team, team_box

from controller.store import Store
import sessions


# Whole lists guard the default argument order and catch missing or repeated -c pairs.
CASES = [(None, None), (150000, None), (None, 2000), (150000, 2000)]


def codex_args(compact, cap):
    args = []
    if compact:
        args.extend(["-c", f"model_auto_compact_token_limit={compact}"])
    if cap:
        args.extend(["-c", f"tool_output_token_limit={cap}"])
    return args


def setup(box, compact, cap, kind="codex"):
    ws = workspace(box, kind, compact)
    if cap:
        sessions.set_setting(box.db, "tool_cap:codex", str(cap))
    return ws


def chat_launches(box, kind="codex"):
    return [c["raw_argv"] for c in launches(box, kind) if c["cwd"] == str(box.workspace)]


class ToolCap(unittest.TestCase):
    def test_switching_off_restores_starting_arguments(self):
        for compact in (None, 150000):
            with self.subTest(compact=compact), Sandbox() as box:
                workspace(box, "codex", compact)
                line_mode(box, "/codex", "before", "/tool-cap 2k", "capped", "/tool-cap off", "after")
                calls = box.turn_calls()
                self.assertEqual([c["argv"][-1] for c in calls], ["before", "capped", "after"])
                original = [*codex_args(compact, None), "app-server"]
                self.assertEqual([c["raw_argv"] for c in calls],
                                 [original, [*codex_args(compact, 2000), "app-server"], original])

    def test_first_resume_fallback_and_probes(self):
        for compact, cap in CASES:
            with self.subTest(compact=compact, cap=cap), Sandbox() as box:
                ws = setup(box, compact, cap)
                ws.set_model("gpt-6.2-sol")
                ws.set_effort("high")
                turn(ws, "first")
                sid = ws.session
                ws = workspace(box, "codex")
                ws.resume(sid)
                turn(ws, "resumed")
                with patch.dict(os.environ, FAKE_CODEX_APPSERVER="off"):
                    turn(ws, "fallback")
                asyncio.run(ws.refresh_usage())
                flags = codex_args(compact, cap)
                self.assertEqual(chat_launches(box), [[*flags, "app-server"]] * 3 + [
                    [*flags, "exec", "resume", "--json", "--model", "gpt-6.2-sol",
                     "-c", "model_reasoning_effort=high", sid, "-"]])
                probes = [c["raw_argv"] for c in launches(box, "codex") if c["cwd"] != str(box.workspace)]
                self.assertIn(["app-server"], probes)
                self.assertTrue(all(p in (["--version"], ["--help"], ["exec", "resume", "--help"],
                                          ["app-server"]) for p in probes), probes)

    def test_native_window(self):
        for compact, cap in CASES:
            with self.subTest(compact=compact, cap=cap), Sandbox() as box:
                win = Window(box.dir)
                setup(box, compact, cap)

                async def visit(pilot, app):
                    await to(pilot, app, "codex")
                    await send(pilot, app, "/native")
                    await until(pilot, lambda: "INTERACTIVE" in win.screen(), timeout=20)
                    sid = app.ws.session
                    win.close()
                    await until(pilot, lambda: "codex" not in app.windows, timeout=20)
                    return sid

                with patch.dict(os.environ, win.env()):
                    sid = run(box, visit)
                self.assertEqual(chat_launches(box), [[*codex_args(compact, cap), "resume", "-m",
                                  "gpt-6.2-astra", "-c", "model_reasoning_effort=high", sid]])

    def test_team_and_job_workers(self):
        for compact, cap in CASES:
            for team in (None, {"supervisor": ["codex", ""], "workers": "all"}):
                with self.subTest(compact=compact, cap=cap, team=team), Sandbox() as box:
                    setup(box, compact, cap)
                    store = Store(box.db)
                    job = store.create_job("notes", box.workspace, [
                        {"description": "read the note", "agent": "codex", "model": "gpt-6.2-sol"}], team=team)
                    store.approve_job(job, by="owner")
                    worker, _ = run_try(store, store.tasks(job)[0]["id"])
                    self.assertEqual(worker.outcome, "ended")
                    call, = box.turn_calls()
                    self.assertEqual(call["raw_argv"], [*codex_args(compact, cap), "app-server"])
                    self.assertIn("read the note", call["argv"][-1])

    def test_claude_first_resume_and_codex_review(self):
        with Sandbox() as box:
            setup(box, 150000, 2000, "claude")
            output = line_mode(box, "/claude", "read the note", "/codex", "read the note",
                               "/claude", "read the note again", "/review codex")
            calls = box.turn_calls()
            self.assertEqual([c["agent"] for c in calls], ["claude", "codex", "claude", "codex"], output)
            first, codex, resumed, reviewer = calls
            sid = first["raw_argv"][-1]
            for call, mode in ((first, "--session-id"), (resumed, "--resume")):
                self.assertEqual(call["raw_argv"], ["--autocompact", "150000", *CLAUDE, mode, sid])
            self.assertTrue(all("tool_output_token_limit" not in str(c["raw_argv"]) for c in launches(box, "claude")))
            self.assertIn("Review instructions", reviewer["argv"][-1])
            self.assertEqual(codex["raw_argv"], [*codex_args(None, 2000), "app-server"])
            self.assertEqual(reviewer["raw_argv"], codex["raw_argv"])

    def test_screen_help_completion_usage_and_advice(self):
        with team_box({"build the login form": {"write": "form.html", "report": "yes,yes,yes"}}) as box:
            async def scenario(pilot, app):
                self.assertIn("/tool-cap", [choice.value for choice in app.palette().choices])
                self.assertIn("/tool-cap", app.help_text()[0].plain)
                self.assertNotIn("tool cap", app.usage_report()[0].plain)
                await send(pilot, app, "/tool-cap 2k")
                self.assertRegex(app.usage_report()[0].plain, r"tool cap\s+Codex 2,000 tokens")
                await start_team(pilot, app)
                await pilot.press("enter")
                await card(pilot, app, 1)
                await pilot.press("escape")
                await send(pilot, app, "/tool-cap off")
                self.assertNotIn("tool cap", app.usage_report()[0].plain)

            run(box, scenario, size=(146, 50))
            for prompt in ("Plan this job", "Advise on this try."):
                call, = [c for c in box.turn_calls() if c["argv"][-1].startswith(prompt)]
                self.assertEqual(call["raw_argv"], [*codex_args(None, 2000), "app-server"])

    def test_line_command_restart_and_usage(self):
        with Sandbox() as box:
            first = line_mode(box, "/help", "/tool-cap", "/tool-cap 2000")
            self.assertIn("/tool-cap ", first)
            self.assertIn("Codex tool cap is off.", first)
            self.assertIn("Codex tool cap is 2,000 tokens.", first)
            again = line_mode(box, "/tool-cap", "/usage")
            self.assertIn("Codex tool cap is 2,000 tokens.", again)
            self.assertRegex(again, r"tool cap\s+Codex 2,000 tokens")
            line_mode(box, "/tool-cap off")
            off = line_mode(box, "/tool-cap", "/usage")
            self.assertIn("Codex tool cap is off.", off)
            self.assertNotRegex(off, r"tool cap\s+Codex")

    def test_refusals_and_boundaries(self):
        with Sandbox() as box:
            ws = workspace(box, "claude")
            for words, value in (("500", "500"), ("10k", "10,000"), ("2k", "2,000")):
                self.assertEqual(ws.tool_cap(words), f"Codex tool cap is {value} tokens.")
            for words in ("499", "10001", "11k", "-500", "2.5k", "5m", "1" * 5000, "off extra", "other 2k"):
                with self.subTest(words=words[:30]):
                    self.assertEqual(ws.tool_cap(words), "Use off or a tool cap from 500 to 10,000 tokens.")
            self.assertEqual(ws.tool_cap("claude 2000"), "Claude Code has no such switch.")
            self.assertEqual(ws.tool_cap(""), "Codex tool cap is 2,000 tokens.")
