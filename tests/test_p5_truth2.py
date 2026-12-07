"""Catch-up coverage in generated chats, with stand-in agents."""
import json
import os
import subprocess
import sys
import time
import unittest

from helpers import ROOT, Sandbox

import catchup
import history
from test_app import until
from test_catchup import add_entry, literal, payload, talk
from test_p5_send import bands, last_prompt
from test_review import line_mode, plain_source
from test_step16 import run, send, settle, to
from test_team import start_team, team_box
from ui.items import Line

INTRO = "xframe catch-up: what happened in this chat that xframe has not sent you."
EMPTY = "Nothing to catch up: xframe has sent Claude Code every finished turn of this chat."
ORANGE = "ORANGE RULE: keep the title"


def shown_after_resume(output):
    return output.split("  resumed ", 1)[1].partition("\n")[2]


def saved(ws, words, **fields):
    turn = history.TurnLog(ws.db, ws.session, ws.agent)
    turn.event("user", text=words, **fields)
    turn.finish(0, "completed")
    return turn.turn_id


def generated_chat(box):
    codex = plain_source(box, "Turn 0000")
    claude = add_entry(box, codex, "claude")
    started = time.time()
    with box.db:
        box.db.executemany(
            "INSERT INTO turns(id, native_id, agent, started, finished, outcome, conversation) "
            "VALUES (?, ?, 'codex', ?, ?, 'completed', ?)",
            ((codex.turn_id + i, codex.session, started + i * 2, started + i * 2 + 1, codex.thread.id)
             for i in range(1, 2000)))
        box.db.executemany(
            "INSERT INTO turn_events(turn_id, seq, stamp, kind, payload) VALUES (?, 1, ?, 'user', ?)",
            ((codex.turn_id + i, started + i * 2, json.dumps({"text": f"Turn {i:04d}"}))
             for i in range(1, 2000)))
    return claude


class CatchupTruth(unittest.TestCase):
    def test_orange_rule_survives_an_unrelated_reply(self):
        with Sandbox() as box:
            codex = plain_source(box, ORANGE)
            claude = add_entry(box, codex, "claude")
            talk(claude, "Reply to this unrelated message.")
            self.assertNotIn(ORANGE, last_prompt(box))
            preview = line_mode(box, f"/resume {claude.session}", "/catchup show")
            self.assertIn(ORANGE, shown_after_resume(preview))
            self.assertIn(INTRO, preview)

    def test_cut_owner_words_are_disclosed_and_closed(self):
        with Sandbox() as box:
            words = "FIRST OWNER WORDS\n" + "generated filler\n" * 600 + "LAST OWNER WORDS"
            codex = plain_source(box, words)
            claude = add_entry(box, codex, "claude")
            output = line_mode(box, f"/resume {claude.session}", "/catchup send", "/catchup show")
            prompt = last_prompt(box)
            self.assertNotIn("FIRST OWNER WORDS", prompt)
            self.assertIn("cut here:", prompt)
            self.assertIn("LAST OWNER WORDS", prompt)
            short = next(line for line in output.splitlines() if line.startswith("catch-up sent"))
            self.assertIn("1 turn", short)
            self.assertTrue(short.endswith("· cut to fit"))
            self.assertEqual(output.splitlines()[-1], EMPTY)

    def test_entry_that_never_spoke_starts_at_the_beginning(self):
        with Sandbox() as box:
            codex = plain_source(box, "The start of this chat.")
            output = line_mode(box, f"/resume {codex.session}", "/claude", "/catchup show")
            self.assertIn("The start of this chat.", output)
            self.assertIn(INTRO, output)
            self.assertFalse(last_prompt(box))

    def test_first_and_latest_own_replies_leave_the_other_turn_pending(self):
        with Sandbox() as box:
            codex = plain_source(box, "Codex spoke first.")
            claude = add_entry(box, codex, "claude")
            talk(claude, "Claude did the work.")
            talk(codex, "Codex replied again.")
            output = line_mode(box, f"/resume {codex.session}", "/catchup show")
            preview = shown_after_resume(output)
            self.assertIn("Claude did the work.", preview)
            self.assertNotIn("Codex spoke first.", preview)
            self.assertNotIn("Codex replied again.", preview)

    def test_left_out_turns_close_only_after_a_completed_send(self):
        with Sandbox() as box:
            codex = plain_source(box, "Oldest turn")
            claude = add_entry(box, codex, "claude")
            # Each saved Codex line is 15 characters, so 125 lines fit in 2,000 characters.
            for i in range(1, 137):
                saved(codex, f"Generated turn {i}")
            os.environ["FAKE_GATE"] = str(box.dir / "hold")
            os.environ["FAKE_MODE"] = "gate"

            async def scenario(pilot, app):
                await app.resume_conversation(codex.thread.id)
                await to(pilot, app, "claude")
                await send(pilot, app, "/catchup show")
                await until(pilot, lambda: any("Generated turn 136" in line.text.plain for line in app.query(Line)))
                show = next(line.text.plain for line in app.query(Line) if "Generated turn 136" in line.text.plain)
                self.assertIn("12 older turns left out", show)
                self.assertNotIn("Oldest turn", show)
                self.assertNotIn("Generated turn 11\n", show)
                self.assertIn("Generated turn 12\n", show)
                await send(pilot, app, "/catchup send")
                await until(pilot, lambda: bool(last_prompt(box)))
                self.assertTrue(last_prompt(box).startswith(show + "\n\n"))
                self.assertTrue(any("· 12 older turns left out" in text for text in bands(app)))
                await pilot.press("escape")
                await settle(pilot, app, 1)
                self.assertEqual(box.db.execute("SELECT outcome FROM turns ORDER BY id DESC LIMIT 1").fetchone()[0],
                                 "interrupted")
                self.assertEqual(catchup.pack(catchup.load(box.db, claude.thread.id, claude.session, claude.name)),
                                 show)

            run(box, scenario)
            os.environ["FAKE_MODE"] = "normal"
            output = line_mode(box, f"/resume {claude.session}", "/catchup send", "/catchup show")
            self.assertIn("· 12 older turns left out", output)
            self.assertEqual(output.splitlines()[-1], EMPTY)

    def test_file_command_and_answer_cuts_are_disclosed(self):
        for section in ("file", "command", "answer"):
            with self.subTest(section=section), Sandbox() as box:
                codex = plain_source(box, "Start the generated chat.")
                if section == "file":
                    literal(box, codex, "printf 'file fragment\\n%.0s' $(seq 900) > large.txt")
                elif section == "command":
                    turn = talk(codex, "Generated work. [fake:book]")
                    payload(box, turn, "tool_end", "output", "output fragment\n" * 50)
                else:
                    payload(box, codex.turn_id, "text", "text", "answer fragment\n" * 500)
                claude = add_entry(box, codex, "claude")
                output = line_mode(box, f"/resume {claude.session}", "/catchup send")
                fragment = "output" if section == "command" else section
                self.assertIn(f"{fragment} fragment", last_prompt(box))
                self.assertIn("cut here:", last_prompt(box))
                self.assertIn("· cut to fit", output)

    def test_saved_catchup_turn_ids_keep_their_coverage(self):
        with Sandbox() as box:
            codex = plain_source(box, "Still pending from the beginning.")
            covered = saved(codex, "Already sent by the previous build.")
            claude = add_entry(box, codex, "claude")
            saved(claude, "catch-up sent to Claude Code: 1 turn · 0 files · 0 commands",
                  catchup_turns=[covered], catchup_prompt="Previous build pack")
            saved(claude, "Ordinary reply after the old catch-up.")
            output = line_mode(box, f"/resume {claude.session}", "/catchup show")
            self.assertIn("Still pending from the beginning.", shown_after_resume(output))
            self.assertNotIn("Already sent by the previous build.", output)

    def test_attachments_auto_relay_and_review_do_not_close_turns(self):
        with Sandbox() as box:
            codex = plain_source(box, ORANGE)
            claude = add_entry(box, codex, "claude")
            saved(claude, "An attachment", relay="Codex", relay_turn=codex.turn_id)
            saved(claude, "\n\n(xframe auto:)", relay="Codex", relay_turn=codex.turn_id)
            saved(claude, "A review request", review_turn=codex.turn_id)
            output = line_mode(box, f"/resume {claude.session}", "/catchup show")
            self.assertIn(ORANGE, shown_after_resume(output))

    def test_plain_send_typed_during_own_reply_still_sends_other_turns(self):
        with Sandbox(XFRAME_PLAIN="1") as box:
            codex = plain_source(box, ORANGE)
            gate = box.dir / "hold"
            os.environ["FAKE_GATE"] = str(gate)
            app = [sys.executable, "-c",
                   "import sys; from cli import open_workspace_db; import linemode; "
                   "db, error = open_workspace_db(__import__('pathlib').Path(sys.argv[1])); "
                   "assert not error, error; linemode.run(db)", str(box.db_path)]
            with subprocess.Popen(app, cwd=box.workspace, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                  stderr=subprocess.PIPE, text=True, env={**os.environ, "PYTHONPATH": str(ROOT)}) as proc:
                try:
                    proc.stdin.write(f"/resume {codex.session}\n/claude\nStill waiting. [fake:gate]\n")
                    proc.stdin.flush()
                    deadline = time.monotonic() + 15
                    while "Still waiting." not in last_prompt(box) and time.monotonic() < deadline:
                        time.sleep(.02)
                    self.assertIn("Still waiting.", last_prompt(box))
                    self.assertEqual(box.db.execute("SELECT outcome FROM turns ORDER BY id DESC LIMIT 1").fetchone()[0],
                                     "running")
                    proc.stdin.write("/catchup send\n/catchup show\n/exit\n")
                    proc.stdin.flush()
                    gate.touch()
                    output, error = proc.communicate(timeout=20)
                finally:
                    if proc.poll() is None:
                        proc.kill()
            self.assertEqual(proc.returncode, 0, error)
            self.assertIn(ORANGE, last_prompt(box))
            self.assertIn(EMPTY, output)

    def test_team_job_refuses_both_commands_like_terminal_mode(self):
        with team_box({"build the login form": {"mode": "gate"}}) as box:
            gate = box.dir / "hold"
            os.environ["FAKE_GATE"] = str(gate)
            original = plain_source(box, ORANGE)
            unrelated = plain_source(box, "Another chat.")

            async def scenario(pilot, app):
                await app.resume_conversation(original.thread.id)
                await to(pilot, app, "claude")
                app.set_terminal_mode(True)
                for command in ("/catchup show", "/catchup send"):
                    await send(pilot, app, command)
                app.set_terminal_mode(False)
                await start_team(pilot, app)
                await pilot.press("enter")
                await until(pilot, lambda: app.job_run and app.job_run.ws is not None)
                await to(pilot, app, "claude")
                lines = lambda: [row.text.plain for row in app.query(Line)]
                try:
                    for command in ("/catchup show", "/catchup send"):
                        before = lines().count(catchup.CHAT_ONLY)
                        await send(pilot, app, command)
                        self.assertEqual(lines().count(catchup.CHAT_ONLY), before + 1)
                    self.assertFalse(any("catch-up sent to" in text for text in bands(app)))
                    rows = line_mode(box, f"/resume {original.session}", "/catchup show", "/catchup send")
                    self.assertEqual(rows.splitlines()[-2:], [catchup.CHAT_ONLY, catchup.CHAT_ONLY])
                    rows = line_mode(box, f"/resume {unrelated.session}", "/claude", "/catchup show")
                    self.assertIn(INTRO, rows)
                finally:
                    gate.touch()

            run(box, scenario)

    def test_show_is_bounded_and_fast_for_two_thousand_turns(self):
        with Sandbox() as box:
            claude = generated_chat(box)
            times = []
            for _ in range(3):
                start = time.perf_counter()
                pack = catchup.pack(catchup.load(box.db, claude.thread.id, claude.session, claude.name))
                times.append(time.perf_counter() - start)
            print("Generated 2,000-turn show, seconds:", ", ".join(f"{t:.4f}" for t in times), flush=True)
            self.assertLess(max(times), 1.0)
            self.assertIn("1875 older turns left out", pack)
            self.assertIn("Turn 1999", pack)
            self.assertNotIn("Turn 0000", pack)
            queries = []
            box.db.set_trace_callback(queries.append)
            try:
                catchup.load(box.db, claude.thread.id, claude.session, claude.name)
            finally:
                box.db.set_trace_callback(None)
            prompts = [query for query in queries if query.startswith("SELECT stamp, payload FROM turn_events")]
            self.assertLessEqual(len(prompts), 126)


if __name__ == "__main__":
    unittest.main()
