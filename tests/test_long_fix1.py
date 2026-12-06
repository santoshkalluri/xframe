import asyncio
import sqlite3
import sys
import time
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
sys.path.insert(0, str(Path(__file__).resolve().parent))

import agents
import history
from agents import base as events
from agents.claude import Parser
from helpers import Sandbox
from test_app import plain_screen, until
from test_step16 import run, send, to
from workspace import Recorder, Workspace


def saved_text(db, turn_id):
    return [data for kind, data in history.turn_events(db, turn_id) if kind == "text"]


def script(box, scenario, stream):
    with patch.object(agents.get("claude"), "stream_events", stream):
        return run(box, scenario, size=(146, 38))


def working(app):
    return [line for line in plain_screen(app).splitlines() if "working" in line]


class LongReplyTest(unittest.TestCase):
    def test_database_failure_keeps_reply_visible_and_retries_after_exit(self):
        with Sandbox() as box:
            async def stream(_):
                box.db.execute("PRAGMA query_only=ON")
                yield events.Text("live reply after the write failed")
                yield events.Done(True)
                yield events.Exit(0, 1)

            async def scenario(pilot, app):
                await to(pilot, app, "claude")
                await send(pilot, app, "save this")
                await until(pilot, lambda: app.turns_finished > 0)
                screen = plain_screen(app)
                self.assertIn("live reply after the write failed", screen)
                self.assertEqual(screen.count("xframe could not save this reply:"), 1)
                self.assertIn("What you see is not in the saved chat.", screen)
                self.assertIn("reply not saved", screen.splitlines()[-2])
                turn_id = app.ws.turn_id
                self.assertEqual(saved_text(box.db, turn_id), [])
                self.assertEqual(box.db.execute("SELECT outcome FROM turns WHERE id=?", (turn_id,)).fetchone()[0],
                                 "running")
                box.db.execute("PRAGMA query_only=OFF")
                await until(pilot, lambda: "saving works again" in plain_screen(app), timeout=6)
                self.assertNotIn("reply not saved", plain_screen(app).splitlines()[-2])
                self.assertEqual([p["text"] for p in saved_text(box.db, turn_id)],
                                 ["live reply after the write failed"])
                self.assertEqual(box.db.execute("SELECT outcome FROM turns WHERE id=?", (turn_id,)).fetchone()[0],
                                 "completed")

            script(box, scenario, stream)

    def test_another_writer_for_a_moment_is_not_a_failed_save(self):
        with Sandbox() as box:
            path = box.db.execute("PRAGMA database_list").fetchone()[2]
            other = sqlite3.connect(path, isolation_level=None)
            self.addCleanup(other.close)

            async def stream(_):
                other.execute("BEGIN IMMEDIATE")        # another window is writing right now
                yield events.Text("reply while another window writes")
                await asyncio.sleep(.5)
                other.execute("COMMIT")
                await asyncio.sleep(.5)
                yield events.Done(True)
                yield events.Exit(0, 1)

            async def scenario(pilot, app):
                await to(pilot, app, "claude")
                await send(pilot, app, "save this")
                await until(pilot, lambda: app.turns_finished > 0)
                screen = plain_screen(app)
                self.assertIn("reply while another window writes", screen)
                self.assertNotIn("could not save", screen)
                self.assertNotIn("saving works again", screen)
                self.assertNotIn("reply not saved", screen)
                turn_id = app.ws.turn_id
                self.assertEqual([p["text"] for p in saved_text(box.db, turn_id)],
                                 ["reply while another window writes"])
                self.assertEqual(box.db.execute("SELECT outcome FROM turns WHERE id=?", (turn_id,)).fetchone()[0],
                                 "completed")

            script(box, scenario, stream)

    def test_streaming_segment_is_saved_before_it_ends_and_replaced_once(self):
        with Sandbox() as box:
            async def scenario(pilot, app):
                finish = asyncio.Event()

                async def stream(_):
                    yield events.TextDelta("first line\n")
                    yield events.TextDelta("second line\n")
                    await finish.wait()
                    yield events.Text("first line\nsecond line\nfinished\n")
                    yield events.Done(True)
                    yield events.Exit(0, 3)

                with patch.object(agents.get("claude"), "stream_events", stream):
                    await to(pilot, app, "claude")
                    await send(pilot, app, "write a segment")
                    await until(pilot, lambda: "second line" in plain_screen(app))
                    await until(pilot, lambda: saved_text(box.db, app.ws.turn_id), timeout=2.5)
                    partial, = saved_text(box.db, app.ws.turn_id)
                    self.assertEqual(partial["text"], "first line\nsecond line\n")
                    self.assertTrue(partial["partial"])
                    finish.set()
                    await until(pilot, lambda: app.turns_finished > 0)
                    final, = saved_text(box.db, app.ws.turn_id)
                    self.assertEqual(final["text"], "first line\nsecond line\nfinished\n")
                    self.assertFalse(final.get("partial", False))

            with patch.object(Recorder, "BACKGROUND_TEXT", 1, create=True):
                run(box, scenario)

    def test_truncated_segment_reports_characters_omitted_at_a_line_end(self):
        with Sandbox() as box:
            Workspace(box.db, box.workspace)
            log = history.TurnLog(box.db, "generated", "claude")
            recorder = Recorder(log)
            recorder.TEXT_LIMIT = 40
            kept = "line of generated data\nshort line\n"
            tail = "x" * 60
            recorder.add(events.Text(kept + tail))
            saved, = saved_text(box.db, log.turn_id)
            self.assertTrue(saved["truncated"])
            self.assertEqual(saved["text"], kept + "cut here: 60 more characters were not saved")

    def test_context_appears_only_after_this_turn_reports_usage(self):
        with Sandbox() as box:
            async def scenario(pilot, app):
                primer = True
                report = asyncio.Event()
                update = asyncio.Event()
                finish = asyncio.Event()
                model = "claude-haiku-5-5"

                async def stream(turn):
                    yield events.Model(model)
                    if primer:
                        yield events.ContextWindow(model, 200_000)
                        yield events.Context(1_000, 200_000)
                    else:
                        yield events.TextDelta("new reply starts here\n")
                        await report.wait()
                        parser = Parser(turn.session_id, turn.workspace)
                        message = {"usage": {"input_tokens": 13_800}, "content": []}
                        for event in parser._assistant({"message": message}):
                            yield event
                        await update.wait()
                        message["usage"]["input_tokens"] = 18_900
                        for event in parser._assistant({"message": message}):
                            yield event
                        await finish.wait()
                        yield events.Context(18_900, 200_000)
                    yield events.Done(True)
                    yield events.Exit(0, 1)

                with patch.object(agents.get("claude"), "stream_events", stream):
                    await to(pilot, app, "claude")
                    await send(pilot, app, "prime the old reading")
                    await until(pilot, lambda: app.turns_finished == 1)
                    primer = False
                    await send(pilot, app, "new context")
                    await until(pilot, lambda: "new reply starts here" in plain_screen(app))
                    self.assertTrue(working(app))
                    self.assertTrue(all("context" not in line for line in working(app)), working(app))
                    report.set()
                    await until(pilot, lambda: any("context 14k / 200k" in line for line in working(app)))
                    update.set()
                    await until(pilot, lambda: any("context 19k / 200k" in line for line in working(app)))
                    finish.set()
                    await until(pilot, lambda: app.turns_finished == 2)
                    self.assertIn("context 19k / 200k", plain_screen(app))

            run(box, scenario)

    def test_quiet_status_in_band_and_footer_clears_on_usage(self):
        with Sandbox() as box:
            async def scenario(pilot, app):
                wake = asyncio.Event()
                finish = asyncio.Event()

                async def stream(_):
                    yield events.TextDelta("waiting for the next event\n")
                    await wake.wait()
                    yield events.Usage([])
                    await finish.wait()
                    yield events.Done(True)
                    yield events.Exit(0, 1)

                with patch.object(agents.get("claude"), "stream_events", stream):
                    await to(pilot, app, "claude")
                    await send(pilot, app, "quiet reply")
                    await until(pilot, lambda: "waiting for the next event" in plain_screen(app))
                    app.pane.busy_since = time.monotonic() - 645
                    app.ws.last_event_at = time.monotonic() - 545
                    await pilot.pause(1.2)
                    self.assertEqual(sum("· quiet 9m" in line for line in working(app)), 2, working(app))
                    self.assertIn("· quiet 9m", plain_screen(app).splitlines()[-2])
                    wake.set()
                    await until(pilot, lambda: not any("· quiet" in line for line in working(app)))
                    finish.set()
                    await until(pilot, lambda: app.turns_finished > 0)

            run(box, scenario)


if __name__ == "__main__":
    unittest.main()
