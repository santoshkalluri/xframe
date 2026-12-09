"""Phase 2 features: event-log history and replay, tasks, benchmark, model/effort, queue, aliases."""

import argparse
import asyncio
import json
import subprocess
import unittest

from helpers import ROOT, Sandbox
from test_app import agents_and_footer, items, plain_screen, ready, send, until

import bench  # noqa: E402
import history  # noqa: E402
import sessions  # noqa: E402
import tasks  # noqa: E402
from ui.app import XframeApp  # noqa: E402
from ui.items import Line, ToolRow, UserMessage  # noqa: E402
from workspace import Workspace  # noqa: E402


def run_app(box, size, scenario):
    async def main():
        app = XframeApp(box.db, box.workspace)
        async with app.run_test(size=size) as pilot:
            await ready(pilot, app)
            return await scenario(pilot, app)
    return asyncio.run(main())


class HistoryTest(unittest.TestCase):
    def test_turns_are_logged_as_events_with_honest_outcomes(self):
        with Sandbox() as box:
            ws = Workspace(box.db, box.workspace)
            ws.set_agent("claude")

            async def drain(prompt, interrupt=False):
                task = asyncio.create_task(self._drain(ws, prompt))
                if interrupt:
                    while not [c for c in box.calls() if c["agent"] == "grandchild"]:
                        await asyncio.sleep(0.05)
                    ws.interrupt()
                return await task
            asyncio.run(drain("ok [fake:normal]"))
            asyncio.run(drain("boom [fake:crash]"))
            asyncio.run(drain("wait [fake:hang]", interrupt=True))
            asyncio.run(drain("bad [fake:exit]"))
            rows = box.db.execute("SELECT * FROM turns ORDER BY id").fetchall()
            self.assertEqual([r["outcome"] for r in rows], ["completed", "crashed", "interrupted", "crashed"])
            self.assertEqual(rows[0]["model"], "claude-haiku-5-5")      # reported by the stream
            self.assertTrue(all(r["finished"] >= r["started"] for r in rows))
            kinds = [k for k, in box.db.execute(
                "SELECT kind FROM turn_events WHERE turn_id=? ORDER BY seq", (rows[0]["id"],))]
            self.assertEqual(kinds[0], "user")
            self.assertIn("tool_start", kinds)
            self.assertIn("tool_end", kinds)
            # The go-back point of an edit (native_checkpoint) is saved between the two; exit stays last.
            self.assertEqual([k for k in kinds if k != "native_checkpoint"][-2:], ["result", "exit"])
            self.assertEqual(kinds[-1], "exit")
            ends = [json.loads(p) for p, in box.db.execute(
                "SELECT payload FROM turn_events WHERE turn_id=? AND kind='tool_end'", (rows[0]["id"],))]
            self.assertEqual(sorted(e["state"] for e in ends), ["error", "ok"])
            self.assertTrue(any("File does not exist" in e["output"] for e in ends))

    async def _drain(self, ws, prompt):
        return [e async for e in ws.send(prompt)]

    def test_replay_after_restart_native_marker_and_old_history(self):
        with Sandbox() as box:
            async def first(pilot, app):
                await send(pilot, app, "remember the word MAPLE [fake:toolfail]")
                await send(pilot, app, "second turn [fake:normal]")
                return app.ws.session
            session = run_app(box, (120, 40), first)
            # a native run in between, and a turn that never finished (XFRAME died)
            log = history.TurnLog(box.db, session, "claude", kind="native")
            log.event("native", grew=True, exit_code=0)
            log.finish(0, "native")
            history.TurnLog(box.db, session, "claude").event("user", text="lost turn")

            async def second(pilot, app):
                app.composer.set_value("/sessions")
                await pilot.press("enter")
                await pilot.press(*session[:8], "enter")
                await pilot.pause(0.4)
                screen = plain_screen(app)
                users, tools = list(items(app, UserMessage)), list(items(app, ToolRow))
                app.transcript.scroll_home(animate=False)
                await pilot.pause(0.4)
                notes = " ".join(str(line.text) for line in items(app, Line))
                users = list(dict.fromkeys([w.text for w in users + list(items(app, UserMessage))]))
                return screen + plain_screen(app) + notes, users, tools + list(items(app, ToolRow))
            screen, users, rows = run_app(box, (120, 60), second)
            self.assertIn("remember the word MAPLE", screen)
            self.assertRegex(screen, r"Claude Code( \([^)]+\))? window closed\.")   # a visit, in short
            self.assertIn("never finished", screen)
            self.assertIn("●  Claude Code  ", screen)    # the last line rebuilt from the logged result
            self.assertEqual(len(users), 3)
            self.assertIn("error", [r.state for r in rows])
            # Older turns are still reachable after the saved chat grows past forty turns.
            for number in range(45):
                history.TurnLog(box.db, session, "claude").event("user", text=f"old {number}")
            screen, users, _ = run_app(box, (120, 60), second)
            self.assertIn("old 44", screen)
            self.assertIn("remember the word MAPLE", screen)


class TaskTest(unittest.TestCase):
    def test_create_note_open_finish_survive_restart(self):
        with Sandbox() as box:
            async def scenario(pilot, app):
                app.composer.set_value("/task")
                await pilot.press("enter")
                await pilot.press(*"Fix the parser", "enter")
                await pilot.pause(0.2)
                self.assertEqual(app.chooser.picker.kind, "task-actions")
                await pilot.press("down", "enter")                       # add a note
                await pilot.press(*"repro in tests", "enter")
                await pilot.pause(0.2)
                await pilot.press("enter")                                # open in Claude Code: it sends
                await until(pilot, lambda: app.turns_finished > 0, timeout=60)
                status = plain_screen(app).splitlines()[-2]
                return box.turn_calls()[-1]["argv"][-1], status, app.ws.session
            draft, status, session = run_app(box, (120, 40), scenario)
            self.assertEqual(draft, "Fix the parser\n\nrepro in tests")         # the task text, sent first
            self.assertIn("task #1", status)
            self.assertEqual(sessions.get_session(box.db, session)["task_id"], 1)
            events = [e["message"] for e in tasks.events(box.db, 1)]
            self.assertEqual(events[:3], ["Task created", "Note: repro in tests", "Opened in Claude Code"])
            self.assertTrue(events[3].startswith("Started Claude Code session"))

            async def later(pilot, app):                                  # a new app: restart
                app.composer.set_value("/tasks")
                await pilot.press("enter")
                await pilot.press("down", "enter")                        # task view (after "+ new task")
                await pilot.pause(0.2)
                view = plain_screen(app)
                await pilot.press("enter")                                # open: reuses the session
                await pilot.pause(0.3)
                reused = app.ws.session
                app.composer.set_value("/tasks")
                await pilot.press("enter", "down", "enter")
                await pilot.press("down", "down", "enter")                # finish
                await pilot.press(*"works now", "enter")
                await pilot.pause(0.2)
                return view, reused, plain_screen(app)
            view, reused, finished = run_app(box, (120, 40), later)
            self.assertIn("Fix the parser", view)
            self.assertIn("Note: repro in tests", view)
            self.assertEqual(reused, session)
            self.assertIn("Review: works now", finished)
            self.assertEqual(tasks.get(box.db, 1)["state"], "closed")

    def test_unknown_future_state_is_shown_as_stored(self):
        with Sandbox() as box:
            tasks.initialize(box.db)
            task_id = tasks.create(box.db, "Later lifecycle", str(box.workspace), "codex")
            with box.db:
                box.db.execute("UPDATE tasks SET state='AWAITING_REVIEW' WHERE id=?", (task_id,))

            async def scenario(pilot, app):
                app.composer.set_value("/tasks")
                await pilot.press("enter")
                await pilot.pause(0.2)
                return plain_screen(app)
            screen = run_app(box, (120, 34), scenario)
            self.assertIn("awaiting review", screen)
            self.assertIn("1 old card", screen)              # the welcome's jobs line


class BenchmarkTest(unittest.TestCase):
    def test_ui_trial_matches_the_cli_rules(self):
        with Sandbox() as box:
            async def scenario(pilot, app):
                app.composer.set_value("/benchmark")
                await pilot.press("enter")
                await pilot.press("down", "enter")                        # new trial, case B
                await pilot.pause(0.3)
                packet = plain_screen(app)
                await pilot.press("enter")                                # predict blue
                await until(pilot, lambda: app.chooser.is_open and app.chooser.picker.kind == "bench-answer")
                await pilot.press("enter")                                # answer blue
                await pilot.pause(0.2)
                await pilot.press("down", "down", "enter")                # cite worker.after=blue
                await pilot.pause(0.4)
                return packet, plain_screen(app)
            packet, scored = run_app(box, (120, 60), scenario)
            self.assertIn("worker.py", packet)
            self.assertIn("Predict blue or green", packet)
            run = box.db.execute("SELECT * FROM runs").fetchone()
            self.assertEqual((run["case_id"], run["stage"], run["prediction"], run["answer"], run["quote"]),
                             ("b", "scored", "blue", "blue", "worker.after=blue"))
            self.assertEqual(json.loads(run["scores"]), {"prediction_correct": True,
                                                         "observed_answer_correct": True,
                                                         "citation_supports_answer": True})
            self.assertIn("prediction    correct  —  said blue, the worker returned blue", scored)
            self.assertIn("final answer  correct", scored)
            self.assertIn('citation      supports the answer  —  cited "worker.after=blue"', scored)
            # the CLI reads the same row the same way
            out = subprocess.run([str(ROOT / "xframe"), "--json", "--db", str(box.db_path), "show", run["id"]],
                                 capture_output=True, text=True, timeout=30)
            self.assertEqual(json.loads(out.stdout)["scores"], json.loads(run["scores"]))

    def test_stage_guard_refuses_a_stale_step(self):
        with Sandbox() as box:
            bench.initialize(box.db)
            with box.db:
                run_id = bench.start(box.db, argparse.Namespace(case="a", agent="m", config="c"))["run_id"]
            observe = argparse.Namespace(prediction="blue")
            self.assertIsNotNone(bench.step(box.db, run_id, "predict", bench.observe, observe))
            self.assertIsNone(bench.step(box.db, run_id, "predict", bench.observe, observe))


class ModelTest(unittest.TestCase):
    def test_model_and_effort_reach_the_cli_only_when_set(self):
        with Sandbox() as box:
            async def scenario(pilot, app):
                await send(pilot, app, "default")
                default_status = agents_and_footer(plain_screen(app))
                app.composer.set_value("/models")                          # the document's name
                await pilot.press("enter")
                await pilot.pause(0.1)
                labels = [c.cells[0][0] for c in app.chooser.matches]
                await pilot.press(*"sonnet", "enter")
                app.composer.set_value("/effort high")
                await pilot.press("enter")
                await send(pilot, app, "with model")
                app.ws.set_agent("codex")
                app.composer.set_value("/effort")
                await pilot.press("enter")
                await pilot.pause(0.1)
                codex_effort = [c.cells[0][0] for c in app.chooser.matches]
                await pilot.press("escape")
                app.composer.set_value("/model gpt-6.2-astra")
                await pilot.press("enter")
                await send(pilot, app, "codex with model")
                codex_status = agents_and_footer(plain_screen(app))
                self.assertEqual(app.current, "codex")
                return labels, default_status, codex_effort, codex_status
            labels, default_status, codex_effort, codex_status = run_app(box, (130, 40), scenario)
            self.assertEqual(labels, ["Default", "opus 5.5", "fable 5.2", "sonnet 5.5", "haiku 5.5",
                                      "fable 5.1", "haiku 4.5", "sonnet 5", "opus 5", "fable 5", "opus 4.8",
                                      "opus 4.7", "opus 4.6", "sonnet 4.6", "mythos 5.2", "mythos 5.1",
                                      "other…"])
            # The default, once Claude has said which model it is, is shown by that name (step 20).
            self.assertIn("●  Claude Code default · haiku 5.5", default_status)   # step 29
            self.assertNotIn("last seen", default_status)
            calls = box.turn_calls()
            self.assertNotIn("--model", calls[0]["argv"])
            self.assertEqual(calls[1]["argv"][5:9], ["--model", "sonnet", "--effort", "high"])
            # Codex: model/list offers the efforts; only the model was chosen, so only it is passed.
            self.assertEqual(codex_effort, ["Default", "low", "medium", "high"])    # gpt-6.2-astra (config)
            self.assertEqual(calls[2]["argv"][:1], ["app-server:turn/start"])
            self.assertEqual(calls[2]["argv"][2:4], ["gpt-6.2-astra", ""])          # "" = no effort sent
            self.assertIn("gpt-6.2-astra", codex_status)                      # set by the user


class MarkdownTest(unittest.TestCase):
    def test_single_newlines_stay_line_breaks(self):
        from ui.items import parser
        children = parser().parse("FIRST: A\nSECOND: B")[1].children
        self.assertEqual([c.type for c in children], ["text", "hardbreak", "text"])
        with Sandbox() as box:
            async def scenario(pilot, app):
                await send(pilot, app, "show [fake:lines]")
                return plain_screen(app)
            screen = run_app(box, (140, 40), scenario)
            self.assertRegex(screen, r"(?m)^▎ +FIRST: LANTERN")       # inside the reply, under its bar
            lines = [line.replace("▎", "").strip() for line in screen.splitlines()]
            self.assertIn("FIRST: LANTERN", lines)
            self.assertIn("SECOND: COBALT", lines)


    def test_one_blank_line_between_items_and_between_blocks(self):
        with Sandbox() as box:
            async def scenario(pilot, app):
                await send(pilot, app, "spacing [fake:showcase]")
                return plain_screen(app)
            screen = run_app(box, (120, 60), scenario).splitlines()
            # The agent's bar runs down the whole reply block, blank lines included.
            self.assertTrue(all(line.startswith("▎") for line in screen
                                if "Plan for the parser fix" in line or "must stay visible" in line))
            lines = [line.replace("▎", "", 1) if line.startswith("▎") else line for line in screen]
            user = next(i for i, line in enumerate(lines) if line.startswith("❯ spacing"))
            plan = next(i for i, line in enumerate(lines) if "Plan for the parser fix" in line)
            steps = next(i for i, line in enumerate(lines) if "The bug is in how" in line)
            listing = next(i for i, line in enumerate(lines) if "1. Keep the unfinished" in line)
            footer = next(i for i, line in enumerate(lines) if line.strip().startswith("●  Claude Code  "))
            final = next(i for i, line in enumerate(lines) if "must stay visible" in line)
            self.assertEqual(lines[user + 1].strip(), "")          # one gap, then the tool rows
            self.assertTrue(lines[user + 2].strip())
            self.assertEqual(lines[plan - 1].strip(), "")
            self.assertTrue(lines[plan - 2].strip())                # not two blank lines above the reply
            self.assertEqual(steps, plan + 2)                       # one gap after a heading too
            self.assertEqual(listing, steps + 2)                    # one gap between blocks
            self.assertEqual(footer, final + 2)                     # one gap before the footer


class AliasTest(unittest.TestCase):
    def test_open_and_models_from_the_document(self):
        with Sandbox() as box:
            async def scenario(pilot, app):
                await pilot.press(*"/open", "enter")
                await until(pilot, lambda: "No terminal window could be opened" in plain_screen(app))
                return True
            self.assertTrue(run_app(box, (120, 34), scenario))

    def test_untrusted_codex_folder_says_what_to_do(self):
        # codex exec (the fallback path) refuses folders it does not trust by itself.
        with Sandbox(FAKE_CODEX_APPSERVER="off") as box:
            async def scenario(pilot, app):
                app.ws.set_agent("codex")
                await send(pilot, app, "hi [fake:untrusted]")
                return plain_screen(app)
            screen = run_app(box, (140, 34), scenario)
            self.assertIn("not trusted", screen)
            self.assertIn("ctrl+t opens Codex's own terminal", screen)
            self.assertNotIn("exited with status", screen)


if __name__ == "__main__":
    unittest.main()
