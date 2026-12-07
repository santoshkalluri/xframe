"""Fresh hand-overs and catch-up delivery through the chat UI."""
import asyncio
from contextlib import closing
from copy import copy
import os
import re
import sqlite3
import unittest
from unittest.mock import patch

from helpers import Sandbox

import catchup
import fresh
import history
from agents.base import Turn
from test_app import plain_screen, until
from test_catchup import add_entry
from test_p5_send import last_prompt
from test_review import line_mode, plain_source
from test_step16 import run, send, settle, to
from test_team import start_team, team_box
from ui.app import render_turn
from ui.items import Line, UserMessage
from ui.theme import Glyphs


EMPTY = "Nothing to catch up: xframe has sent Claude Code every finished turn of this chat."
WORDS = "carry on " + "with the notes " * 20 + "OWNER-END"


def saved(ws, words):
    turn = history.TurnLog(ws.db, ws.session, ws.agent)
    turn.event("user", text=words)
    turn.finish(0, "completed")


def shown_after_resume(output):
    return output.split("  resumed ", 1)[1].partition("\n")[2]


def long_chat(box, *, own_turn=False):
    codex = plain_source(box, "OLDEST-TURN")
    claude = add_entry(box, codex, "claude")
    for number in range(1, 150 - int(own_turn)):
        saved(codex, f"Turn {number:03}: " + "saved owner words " * 20)
    if own_turn:
        saved(claude, "MY-OLD-SESSION")
    return codex, claude


class FreshMerge(unittest.TestCase):
    def test_fresh_discloses_and_closes_older_turns_only_on_completion(self):
        with Sandbox() as box:
            codex, claude = long_chat(box, own_turn=True)
            resume = f"/resume {claude.session}"
            preview = shown_after_resume(line_mode(box, resume, "/fresh show"))
            notice = re.search(r"\d+ older turns left out", preview)
            self.assertIsNotNone(notice, preview[:200])
            self.assertNotIn("OLDEST-TURN", preview)
            self.assertIn("MY-OLD-SESSION", preview)
            with patch.dict(os.environ, FAKE_MODE="fable"):
                failed = line_mode(box, resume, "/fresh failed attempt")
            self.assertIn("will continue on its previous session", failed)
            pending = shown_after_resume(line_mode(box, resume, "/catchup show"))
            self.assertIn("Turns you missed", pending)
            self.assertIn("older turns left out", pending)
            preview = shown_after_resume(line_mode(box, resume, "/fresh show"))
            output = line_mode(box, resume, "/fresh carry on")
            notice = re.search(r"\d+ older turns left out", preview)[0]
            self.assertIn(notice, last_prompt(box))
            self.assertIn(notice, output)
            self.assertIn(EMPTY, line_mode(box, resume, "/catchup show"))
            saved(codex, "A TURN THAT FINISHED LATER")
            after = line_mode(box, resume, "/catchup show")
            self.assertIn("A TURN THAT FINISHED LATER", after)
            self.assertNotIn("older turns left out", shown_after_resume(after))

    def test_fresh_discloses_trimmed_content_separately_from_omitted_turns(self):
        with Sandbox() as box:
            codex = plain_source(box, "Short owner words.")
            saved(codex, "Keep the end " * 900 + "NEWEST-END")
            claude = add_entry(box, codex, "claude")
            output = line_mode(box, f"/resume {claude.session}", "/fresh")
            self.assertIn("NEWEST-END", last_prompt(box))
            self.assertIn("cut here:", last_prompt(box))
            self.assertIn("· cut to fit", output)
            self.assertNotIn("older turns left out", output)

    def test_fresh_refuses_a_team_job_in_this_chat(self):
        with team_box({"build the login form": {"mode": "gate"}}) as box:
            gate = box.dir / "hold"
            os.environ["FAKE_GATE"] = str(gate)
            codex = plain_source(box, "Start the chat.")
            add_entry(box, codex, "claude")

            def plain_refusal():
                plain_box = copy(box)
                with closing(sqlite3.connect(box.db_path)) as db:
                    db.row_factory = sqlite3.Row
                    plain_box.db = db
                    return line_mode(plain_box, f"/resume {codex.session}", "/claude", "/fresh show", "/fresh carry on")

            async def scenario(pilot, app):
                await app.resume_conversation(codex.thread.id)
                await start_team(pilot, app)
                await pilot.press("enter")
                await until(pilot, lambda: app.job_run and app.job_run.ws is not None)
                await to(pilot, app, "claude")
                lines = lambda: [line.text.plain for line in app.query(Line)]
                try:
                    for command in ("/fresh show", "/fresh carry on"):
                        before = lines().count(fresh.TEAM_ONLY)
                        await send(pilot, app, command)
                        self.assertEqual(lines().count(fresh.TEAM_ONLY), before + 1)
                    plain = await asyncio.to_thread(plain_refusal)
                    self.assertEqual(plain.splitlines()[-2:], [fresh.TEAM_ONLY, fresh.TEAM_ONLY])
                finally:
                    gate.touch()

            run(box, scenario)

    def check_notices(self, command):
        for size in ((90, 24), (146, 32)):
            with self.subTest(size=size), Sandbox() as box:
                codex, claude = long_chat(box, own_turn=True)
                gate = box.dir / "hold"
                os.environ["FAKE_GATE"] = str(gate)

                def summary(app):
                    label = "catch-up" if command.startswith("/catchup") else "fresh"
                    return next((row for row in plain_screen(app).splitlines() if "❯" in row and label in row), "")

                async def visible_summary(pilot, app):
                    await pilot.pause(.3)
                    if not summary(app):
                        await pilot.press("pageup")
                        await pilot.pause(.3)
                    return summary(app).strip()

                async def scenario(pilot, app):
                    await app.resume_conversation(codex.thread.id)
                    await to(pilot, app, "codex")
                    with patch.dict(os.environ, FAKE_MODE="gate"):
                        await send(pilot, app, "This reply is still running.")
                        await until(pilot, lambda: "still running" in last_prompt(box, "codex"))
                    try:
                        await to(pilot, app, "claude")
                        await send(pilot, app, command + " " + WORDS)
                        await until(pilot, lambda: app.turns_finished == 1)
                        row = await visible_summary(pilot, app)
                        self.assertRegex(row, r"\d+ ?t(?:urns)?\b")
                        self.assertRegex(row, r"\d+ ?f(?:iles)?\b")
                        self.assertRegex(row, r"\d+ ?c(?:ommands)?\b")
                        self.assertRegex(row, r"\d+ older turns left out")
                        self.assertIn("cut to fit", row)
                        self.assertIn("Codex still replying", row)
                        self.assertLess(row.index("left out"), row.index("cut to fit"))
                        self.assertLess(row.index("cut to fit"), row.index("Codex still replying"))
                        self.assertNotIn("OWNER-END", row)
                        self.assertTrue(row.rstrip().endswith("…") or "carry on" not in row)
                    finally:
                        gate.touch()
                    await settle(pilot, app, 2)
                    await app.resume_conversation(codex.thread.id)
                    self.assertEqual(await visible_summary(pilot, app), row)

                run(box, scenario, size=size)

    def test_catchup_notices_fit_live_and_reopened(self):
        self.check_notices("/catchup send")

    def test_fresh_notices_fit_live_and_reopened(self):
        self.check_notices("/fresh")

    def test_two_running_entries_leave_room_for_the_counts_and_limits(self):
        pack = catchup.Pack("Example", "Claude Code", left_out=tuple(range(145)),
                            running=("Codex gpt-6.2-sol", "Codex gpt-6.2-astra"),
                            counts=(125, 10, 22), cut=True)
        request = catchup.Request(pack, WORDS)
        band = UserMessage(request.shown, Glyphs(True), single=True)
        narrow, = band.lines(90)
        wide, = band.lines(146)
        for line in (narrow.plain, wide.plain):
            self.assertIn("145 older turns left out · cut to fit", line)
            self.assertRegex(line, r"125 ?t")
            self.assertRegex(line, r"10 ?f")
            self.assertRegex(line, r"22 ?c")
            self.assertLess(line.index("cut to fit"), line.index("still replying"))
            self.assertNotIn("OWNER-END", line)
        self.assertIn("2 still replying", narrow.plain)
        self.assertIn("Codex gpt-6.2-sol,", wide.plain)
        self.assertIn("Codex gpt-6.2-astra still replying", wide.plain)

    def test_reopen_a_stop_saved_by_the_older_build(self):
        row = dict(agent="claude", outcome="interrupted", model="", started=1, finished=2)
        asked = dict(text="catch-up sent to Claude Code: 125 turns · 10 files · 22 commands · "
                          "Codex is still replying, that turn is not included · "
                          "145 older turns left out · cut to fit · carry on",
                     catchup_words="carry on", catchup_turns=[123])
        notice = dict(level="xframe", text="Stopped before Claude Code had your message: nothing was sent.")
        logged = [("user", asked), ("notice", notice), ("exit", {"interrupted": True})]
        band, = [item for item in render_turn(Glyphs(True), row, logged) if isinstance(item, UserMessage)]
        narrow, = band.lines(90)
        self.assertIn("not sent", narrow.plain)
        self.assertIn("145 older turns left out · cut to fit", narrow.plain)
        self.assertNotIn("sent to", narrow.plain)

    def check_stopped_before_delivery(self, command, label):
        with Sandbox() as box:
            codex = plain_source(box, "Source owner words.")
            claude = add_entry(box, codex, "claude")
            feed = Turn._feed_stdin
            calls = box.turn_calls()

            async def held(turn, text, keep_open=False):
                await turn._stop.wait()
                await feed(turn, text, keep_open)

            async def scenario(pilot, app):
                await app.resume_conversation(codex.thread.id)
                await to(pilot, app, "claude")
                with patch.object(Turn, "_feed_stdin", held):
                    await send(pilot, app, command + " carry on")
                    await until(pilot, lambda: app.pane.ws.turn is not None
                                and app.pane.ws.turn.process is not None)
                    self.assertNotIn("catch-up sent to", plain_screen(app))
                    await pilot.press("escape")
                    await settle(pilot, app, 1)
                self.assertIn(label, plain_screen(app))
                self.assertEqual(box.turn_calls(), calls)
                self.assertEqual(app.pane.ws.session, claude.session)
                await app.resume_conversation(codex.thread.id)
                await pilot.pause(.3)
                self.assertIn(label, plain_screen(app))
                self.assertNotIn("catch-up sent to", plain_screen(app))

            run(box, scenario)

    def test_catchup_stopped_before_delivery_live_and_reopened(self):
        self.check_stopped_before_delivery("/catchup send", "catch-up to Claude Code, not sent:")

    def test_fresh_stopped_before_delivery_live_and_reopened(self):
        self.check_stopped_before_delivery("/fresh", "fresh hand-over to Claude Code, not sent:")
