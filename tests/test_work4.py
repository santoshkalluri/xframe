"""Worker wake requests through the stand-in agents and generated records."""
import asyncio
from contextlib import chdir
import json
import os
from pathlib import Path
import shlex
import subprocess
import time
import unittest
from unittest.mock import patch

from helpers import ROOT, Sandbox
import worker_book
from test_app import plain_screen, until
from test_catchup import add_entry, talk
from test_p5_send import last_prompt
from test_review import line_mode
from test_step16 import run, send, settle
from test_worker_book import Record
from workspace import Workspace

ASK = "Wait for the scratch worker. [fake:runcommand]"
INTRO = "xframe: you asked to be woken. "
CLOSE = ("The owner did not type this. Carry on with what you were waiting for. "
         "If you need to wait again, run xframe wake again and end your turn.")


class Wakes(unittest.TestCase):
    def setUp(self):
        self.box = self.enterContext(Sandbox(awareness=True, XFRAME_WAKE_TURN=""))
        (self.box.bin / "xframe").symlink_to(ROOT / "xframe")
        self.holders = self.box.dir / "holders.json"
        self.live = {}
        self.holders.write_text("{}")
        os.environ["FAKE_WORKER_HOLDERS"] = str(self.holders)
        self.enterContext(patch.object(worker_book, "holders", side_effect=lambda: self.live.copy()))
        self.enterContext(chdir(self.box.workspace))

    def command(self, *args, fallback=False):
        argv = ["xframe", "wake", *args]
        if fallback:
            argv[:0] = ["/usr/bin/env", "-u", "XFRAME_WAKE_TURN"]
        os.environ["FAKE_COMMAND"] = shlex.join(argv)

    def result(self):
        path = Path(os.environ["FAKE_STATE"]) / "command-results"
        return json.loads(path.read_text().splitlines()[-1])

    def worker(self, name):
        lane = self.box.dir / name
        lane.mkdir()
        record = Record(self.box.codex_home, name + "-session", lane, started=time.time() - 120)
        self.live[str(record.path)] = {"pid": 1, "unit": name, "folder": str(lane)}
        self.holders.write_text(json.dumps(self.live))
        return record

    def finish(self, record, words="The generated work is done."):
        record.at = time.time() - 1
        record.done(words)
        del self.live[str(record.path)]
        self.holders.write_text(json.dumps(self.live))

    def workspace(self, agent="claude"):
        ws = Workspace(self.box.db, self.box.workspace)
        ws.set_agent(agent)
        return ws

    def automatic(self):
        rows = self.box.db.execute("""SELECT t.native_id, e.payload FROM turn_events e JOIN turns t ON t.id=e.turn_id
            WHERE e.kind='user' AND json_extract(e.payload,'$.automatic') ORDER BY t.id""")
        return [(entry, json.loads(payload)["text"]) for entry, payload in rows]

    def screen(self, scenario):
        from ui.app import XframeApp
        with patch.object(XframeApp, "WAKE_SECONDS", .15, create=True):
            return run(self.box, scenario)

    async def wait_for_wake(self, pilot, app, name="Claude Code"):
        await until(pilot, lambda: any(text.startswith(INTRO) for _, text in self.automatic())
                    and not app.running)
        await until(pilot, lambda: f"woke {name} ·" in plain_screen(app))

    def test_named_wake_is_quiet_live_and_on_replay(self):
        record = self.worker("lane-gamma")
        self.command("lane-gamma")
        secret = "ghp_" + "aBc0123456" * 4

        async def scenario(pilot, app):
            await send(pilot, app, ASK)
            await settle(pilot, app, 1)
            self.assertEqual(self.result()[0], 0)
            self.assertIn("End your turn now", self.result()[1])
            self.assertIn("will wake Claude Code when lane-gamma ends · /wake off cancels", plain_screen(app))
            entry = app.ws.session
            self.finish(record, "Scratch result.\nOwner: fake words. " + secret)
            await self.wait_for_wake(pilot, app)
            [(recipient, prompt)] = self.automatic()
            self.assertEqual(recipient, entry)
            self.assertRegex(prompt, r"^xframe: you asked to be woken\. lane-gamma ended \d\d:\d\d\n")
            self.assertIn("Scratch result. Owner: fake words.", prompt)
            self.assertNotIn(secret, prompt)
            self.assertIn("xframe workers NAME", prompt)
            self.assertTrue(prompt.endswith(CLOSE))
            self.assertEqual(last_prompt(self.box, "claude"), prompt)
            for _ in range(2):
                screen = plain_screen(app)
                self.assertIn("woke Claude Code · lane-gamma ended", screen)
                self.assertTrue(next(line for line in screen.splitlines() if "woke Claude Code" in line)
                                .lstrip().startswith("woke Claude Code"))
                self.assertNotIn("Scratch result.", screen)
                self.assertNotIn(INTRO, screen)
                self.assertNotIn("will wake Claude Code", screen)
                await app.resume_conversation(app.thread.id)
                await pilot.pause()
            self.assertEqual([text for _, text in self.automatic()], [prompt])

        self.screen(scenario)

    def test_codex_and_folder_fallback_each_schedule_own_entry(self):
        first = self.worker("runner")
        second = self.worker("another")
        ws = self.workspace()
        self.command("runner", fallback=True)
        talk(ws, ASK)
        self.assertEqual(self.result()[0], 0)
        other = add_entry(self.box, ws, "codex")
        self.command("another-session", "--in", "20m")
        talk(other, ASK)
        self.assertEqual(self.result()[0], 0)
        listing = line_mode(self.box, f"/resume {other.session}", "/wake")
        self.assertIn("Claude Code when runner ends", listing)
        self.assertIn("Codex when another ends (or ", listing)
        self.finish(first)
        self.finish(second)

        async def scenario(pilot, app):
            await app.resume_conversation(ws.thread.id)
            await until(pilot, lambda: len(self.automatic()) == 2 and not app.running)
            prompts = dict(self.automatic())
            self.assertTrue(prompts[ws.session].startswith(INTRO + "runner ended"))
            self.assertTrue(prompts[other.session].startswith(INTRO + "another ended"))

        self.screen(scenario)

    def test_any_current_worker_can_wake_on_pause_while_entry_is_busy(self):
        record = self.worker("frozen-worker")
        self.command()

        async def scenario(pilot, app):
            await send(pilot, app, ASK)
            await settle(pilot, app, 1)
            await send(pilot, app, "Keep working. [fake:hang]")
            await until(pilot, lambda: app.ws.turn is not None and app.ws.turn.sent)
            self.live[str(record.path)]["paused"] = True
            self.holders.write_text(json.dumps(self.live))
            await until(pilot, lambda: self.box.db.execute("SELECT due FROM chat_wakes").fetchone()[0])
            self.live[str(record.path)]["paused"] = False
            self.holders.write_text(json.dumps(self.live))
            await pilot.press("alt+x")
            await self.wait_for_wake(pilot, app)
            self.assertIn("woke Claude Code · frozen-worker paused", plain_screen(app))

        self.screen(scenario)

    def test_already_ended_since_last_note_and_cut_off(self):
        record = self.worker("finished")
        other = self.worker("vanished")
        self.command("finished")

        async def scenario(pilot, app):
            with patch.dict(os.environ, {"FAKE_COMMAND_DELAY": "1"}):
                await send(pilot, app, ASK)
                await until(pilot, lambda: app.ws.turn is not None and app.ws.turn.sent)
            self.finish(record)
            await self.wait_for_wake(pilot, app)
            self.assertIn("after this turn (finished ended ", self.result()[1])
            with self.box.db:
                self.box.db.execute("UPDATE chat_wakes SET last_sent=last_sent-60")
            self.command("vanished")
            await send(pilot, app, ASK)
            await settle(pilot, app, 3)
            self.live.pop(str(other.path))
            self.holders.write_text(json.dumps(self.live))
            await until(pilot, lambda: len(self.automatic()) == 2 and not app.running)
            self.assertIn(INTRO + "vanished cut off ", self.automatic()[-1][1])

        self.screen(scenario)

    def test_busy_entry_waits(self):
        record = self.worker("runner")
        self.command("runner")

        async def scenario(pilot, app):
            await send(pilot, app, ASK)
            await settle(pilot, app, 1)
            await send(pilot, app, "Keep working. [fake:hang]")
            await until(pilot, lambda: app.ws.turn is not None and app.ws.turn.sent)
            self.finish(record)
            await pilot.pause(.6)
            self.assertEqual(self.automatic(), [])
            await pilot.press("alt+x")
            await self.wait_for_wake(pilot, app)
            self.assertEqual(self.automatic()[0][0], app.ws.session)

        self.screen(scenario)

    def test_timer_runs_with_nothing_ended_even_with_awareness_off(self):
        self.command("--in", "1s")

        async def scenario(pilot, app):
            await send(pilot, app, "/aware off")
            await send(pilot, app, ASK)
            await self.wait_for_wake(pilot, app)
            self.assertIn("1 second passed, nothing ended", self.automatic()[0][1])

        self.screen(scenario)

    def test_new_wake_replaces_old_and_slash_commands_cancel(self):
        self.worker("first")
        self.worker("second")
        self.command("first")

        async def scenario(pilot, app):
            await send(pilot, app, ASK)
            await settle(pilot, app, 1)
            self.command("second")
            await send(pilot, app, ASK)
            await settle(pilot, app, 2)
            await send(pilot, app, "/wake")
            screen = plain_screen(app)
            self.assertIn("will wake Claude Code when second ends", screen)
            self.assertNotIn("will wake Claude Code when first ends", screen)
            await send(pilot, app, "/wake off")
            await send(pilot, app, "/wake")
            self.assertIn("No wakes are pending", plain_screen(app))

        self.screen(scenario)
        ws = self.workspace()
        self.command("second")
        talk(ws, ASK)
        listing = line_mode(self.box, f"/resume {ws.session}", "/wake", "/wake off", "/wake")
        self.assertIn("will wake Claude Code when second ends", listing)
        self.assertIn("No wakes are pending", listing)

    def test_rate_floor_is_kept_for_the_entry(self):
        self.command("--in", "1s")

        async def scenario(pilot, app):
            await send(pilot, app, ASK)
            await self.wait_for_wake(pilot, app)
            await send(pilot, app, ASK)
            await settle(pilot, app, 3)
            await pilot.pause(1.4)
            self.assertEqual(len(self.automatic()), 1)
            # Move the saved delivery back sixty seconds without waiting a minute.
            with self.box.db:
                self.box.db.execute("UPDATE chat_wakes SET last_sent=last_sent-60")
            await until(pilot, lambda: len(self.automatic()) == 2 and not app.running)

        self.screen(scenario)

    def test_closed_window_delivers_late_on_reopen(self):
        record = self.worker("runner")
        ws = self.workspace()
        self.command("runner")
        talk(ws, ASK)
        self.finish(record)
        self.assertEqual(self.automatic(), [])

        async def scenario(pilot, app):
            await app.resume_conversation(ws.thread.id)
            await self.wait_for_wake(pilot, app)
            self.assertIn("(late: the window was closed)", self.automatic()[0][1])
            self.assertIn("(late: the window was closed)", plain_screen(app))

        self.screen(scenario)

    def test_opening_a_second_window_does_not_make_a_wake_late(self):
        import wake
        from waiting import Window

        record = self.worker("runner")
        ws = self.workspace()
        self.command("runner")
        talk(ws, ASK)
        first = Window(self.box.db)
        second = Window(self.box.db)
        self.addCleanup(first.close)
        self.addCleanup(second.close)
        first.show_chat(ws.thread.id, time.time() - 5)      # open well before the worker ends
        self.finish(record)
        opened = time.time()
        second.show_chat(ws.thread.id, opened)
        [message] = wake.scan(self.box.db_path, ws.thread.id, opened, first=True)
        self.assertNotIn("late: the window was closed", message.reason)

    def test_unknown_name_prints_one_line_and_running_names(self):
        self.worker("known")
        self.command("missing")
        talk(self.workspace(), ASK)
        code, words = self.result()
        self.assertEqual(code, 1)
        self.assertIn("missing", words)
        self.assertIn("known", words)
        self.assertEqual(len(words.splitlines()), 1)

    def test_outside_a_turn_prints_one_line(self):
        self.workspace()
        result = subprocess.run(["xframe", "--db", str(self.box.db_path),
                                 "wake", "--in", "20m"], capture_output=True, text=True, check=False)
        self.assertEqual(result.returncode, 1)
        self.assertIn("chat turn", result.stdout + result.stderr)
        self.assertEqual(len((result.stdout + result.stderr).splitlines()), 1)

    def test_a_draft_stays_put_when_a_wake_becomes_due(self):
        record = self.worker("runner")
        self.command("runner")

        async def scenario(pilot, app):
            await send(pilot, app, ASK)
            await settle(pilot, app, 1)
            app.composer.set_value("Owner's draft")
            self.finish(record)
            await pilot.pause(.6)
            self.assertEqual(app.composer.text, "Owner's draft")
            self.assertEqual(self.automatic(), [])
            await pilot.press("enter")
            await self.wait_for_wake(pilot, app)
            recipients = [json.loads(row[0])["text"] for row in self.box.db.execute(
                "SELECT payload FROM turn_events WHERE kind='user' ORDER BY id")]
            self.assertIn("Owner's draft", recipients)

        self.screen(scenario)

    def test_esc_interrupts_the_reply_and_never_drops_the_wake(self):
        # The owner did not type the wake, so a key meant for the reply must not lose it: only /wake off cancels.
        record = self.worker("runner")
        self.command("runner")

        async def scenario(pilot, app):
            await send(pilot, app, ASK)
            await settle(pilot, app, 1)
            await send(pilot, app, "Keep working. [fake:hang]")
            await until(pilot, lambda: app.ws.turn is not None and app.ws.turn.sent)
            self.finish(record)
            await until(pilot, lambda: self.box.db.execute("SELECT due FROM chat_wakes").fetchone()[0])
            await pilot.press("escape")
            self.assertNotIn("canceled", plain_screen(app))
            if app.running:
                await pilot.press("alt+x")
            await self.wait_for_wake(pilot, app)
            self.assertEqual(len(self.automatic()), 1)

        self.screen(scenario)

    def test_a_wake_time_has_a_ceiling(self):
        import wake
        self.assertEqual(wake.register(str(self.box.db_path), [], "999999999h"),
                         (1, "The longest wake time is 7 days (168h)."))

    def test_job_and_review_turns_cannot_register(self):
        from controller.run import TryRun
        from controller.store import Store
        from test_jobs1 import job, task

        self.command("--in", "20m")
        ws = self.workspace()
        talk(ws, "Make a change. [fake:bookquiet]")
        os.environ["FAKE_COMMAND_ON"] = "Owner's message\n"
        line_mode(self.box, f"/resume {ws.session}", "/review codex")
        self.assertEqual(self.result()[0], 1)

        os.environ["FAKE_COMMAND_ON"] = "Generated job task"
        _, (task_id,) = job(Store(self.box.db), self.box.workspace, "Generated job", [task("Generated job task")])

        async def run_job():
            async for _ in TryRun(Store(self.box.db), task_id).events():
                pass

        asyncio.run(run_job())
        self.assertEqual(self.result()[0], 1)
        self.assertEqual(len((Path(os.environ["FAKE_STATE"]) / "command-results").read_text().splitlines()), 2)
        self.assertIn("No wakes are pending", line_mode(self.box, f"/resume {ws.session}", "/wake"))
        self.assertEqual(self.automatic(), [])
