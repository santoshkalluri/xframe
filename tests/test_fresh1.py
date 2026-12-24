"""Fresh sessions through the chat commands, with stand-in agents and private state."""
import json
import os
import signal
import subprocess
import sys
import time
import unittest
from unittest.mock import patch

from helpers import ROOT, Sandbox
import history
import sessions
from test_app import plain_screen, until
from test_catchup import add_entry, talk
from test_p5_send import bands
from ui.items import Line, UserMessage
from test_review import line_mode, pack_in, plain_source
from test_step16 import run, send, settle, to, turns

INTRO = "This is a fresh session continuing this chat, built by xframe from its own records."
ENDING = "Read this hand-over, answer in two or three lines what you understood and what is unfinished, and change nothing."
WORDS = "carry on with the note"
DIVIDER = "Claude Code started a fresh session here"
ROLLBACK = "Claude Code will continue on its previous session."


def fresh_show(box, ws):
    output = line_mode(box, f"/resume {ws.session}", "/fresh show")
    if INTRO not in output:
        raise AssertionError(output.splitlines()[-1])
    return output[output.index(INTRO):].rstrip()


def saved(db):
    return tuple(db.iterdump())


def conversation(box):
    codex = plain_source(box, "Keep the generated note.")
    claude = add_entry(box, codex, "claude")
    talk(claude, "Check the generated note.")
    return codex, claude


class FreshSession(unittest.TestCase):
    def test_show_is_read_only_and_matches_the_first_prompt(self):
        for words in ("", WORDS):
            with self.subTest(words=words), Sandbox() as box:
                _, claude = conversation(box)
                original = claude.session
                sessions.set_setting(box.db, "simple", "on")
                os.environ.pop("XFRAME_NO_SIMPLE")
                line_mode(box, f"/resume {original}")
                before = saved(box.db)
                calls = box.turn_calls()
                preview = fresh_show(box, claude)
                self.assertEqual(box.turn_calls(), calls)
                self.assertEqual(saved(box.db), before)
                output = line_mode(box, f"/resume {original}", f"/fresh {words}".rstrip())
                _, new, prompt = turns(box)[-1]
                self.assertNotEqual(new, original)
                ending = "What to do now\n" + words if words else ENDING
                self.assertEqual(prompt, preview + "\n\n" + ending)
                self.assertIn("fresh session for Claude Code:", output)

    def test_new_id_is_used_for_the_next_turn_and_after_restart(self):
        for key in ("codex", "claude"):
            with self.subTest(agent=key), Sandbox() as box:
                codex, claude = conversation(box)
                old = {"codex": codex, "claude": claude}[key].session
                line_mode(box, f"/resume {old}", "/fresh", "Same window follow-up.")
                first, following = turns(box)[-2:]
                self.assertEqual(first[0], key)
                self.assertTrue(first[2].startswith(INTRO))
                self.assertNotEqual(first[1], old)
                self.assertEqual(following, (key, first[1], "Same window follow-up."))
                line_mode(box, f"/resume {old}", "Reopened follow-up.")
                self.assertEqual(turns(box)[-1], (key, first[1], "Reopened follow-up."))

    def test_pack_distinguishes_owner_evidence_accounts_and_unfinished_work(self):
        with Sandbox() as box:
            codex, claude = conversation(box)
            secret = "sk-proj-" + "q" * 48
            command = f"printf 'agent edit\\n' > note.txt; printf 'failed {secret}\\n'; exit 7"
            with patch.dict(os.environ, FAKE_MODE="review", FAKE_REVIEW_COMMAND=command,
                            FAKE_REVIEW_FIRST="Updated the generated note."):
                talk(codex, f"Change the note without exposing {secret}.")
            with patch.dict(os.environ, FAKE_REVIEW_FIRST="verdict: needs revision"):
                line_mode(box, f"/resume {codex.session}", "/review claude")
            (box.workspace / "note.txt").write_text("current note\n")
            preview = fresh_show(box, codex)
            headings = ("Owner · The owner's messages", "Seen · What xframe saw", "Claim · The agents' accounts (not checked)",
                        "Open · What is unfinished")
            sections = [preview.index("\n\n" + heading + "\n") for heading in headings]
            self.assertEqual(sections, sorted(sections))
            self.assertLess(preview.index("Keep the generated note."), preview.index("Check the generated note."))
            evidence = preview[sections[1]:sections[2]]
            self.assertIn("Untracked content:\ncurrent note", evidence)
            self.assertIn("exit 7", evidence)
            self.assertIn("Saved failure output:\nfailed [redacted: api key]", evidence)
            self.assertIn("needs revision", evidence)
            self.assertIn("needs revision", preview[sections[3]:])
            accounts = preview[sections[2]:sections[3]]
            self.assertIn("Codex\n", accounts)
            self.assertIn("Claude Code\n", accounts)
            self.assertIn("verdict: needs revision\nI read the saved changes.", accounts)
            self.assertIn("Updated the generated note.\nI read the saved changes.", accounts)
            self.assertNotIn(secret, preview)

            talk(codex, "OLD-LIMIT-MARKER\n" + ("long owner message\n" * 900))
            talk(claude, "NEW-LIMIT-MARKER")
            preview = fresh_show(box, codex)
            self.assertNotIn("OLD-LIMIT-MARKER", preview)
            self.assertIn("NEW-LIMIT-MARKER", preview)
            self.assertRegex(preview, r"cut here: \d+ more lines")
            line_mode(box, f"/resume {codex.session}", "/fresh " + "z" * 42000)
            prompt = turns(box)[-1][2]
            self.assertLessEqual(len(prompt), 40000)
            self.assertRegex(prompt.partition("What to do now\n")[2], r"cut here: \d+ more characters")

    def test_divider_short_line_and_full_saved_prompt_live_and_reopened(self):
        with Sandbox() as box:
            codex, claude = conversation(box)
            sessions.store_context(box.db, claude.session, "claude", 125000, 200000)

            async def scenario(pilot, app):
                await app.resume_conversation(codex.thread.id)
                await to(pilot, app, "claude")
                await send(pilot, app, "/fresh " + WORDS)
                await settle(pilot, app, 1)
                prompt = turns(box)[-1][2]
                label = "fresh session for Claude Code: 2 turns · 0 files · 2 commands · " + WORDS
                self.assertIn(label, bands(app))
                screen = plain_screen(app)
                self.assertLess(screen.index(DIVIDER), screen.index(label))
                self.assertRegex(screen, r"125[,.]?0?k")
                self.assertNotIn(INTRO, screen)
                turn_id = app.pane.ws.turn_id
                [(_, event)] = list(history.user_messages(box.db, turn_id))
                self.assertEqual(event["text"], label)
                self.assertIn(prompt, event.values())
                await app.resume_conversation(codex.thread.id)
                await pilot.pause(.3)
                screen = plain_screen(app)
                self.assertLess(screen.index(DIVIDER), screen.index(label))
                self.assertNotIn(INTRO, screen)

            run(box, scenario)

    def test_show_names_failed_and_running_turns_and_waiting_messages(self):
        with Sandbox() as box:
            codex, claude = conversation(box)
            with patch.dict(os.environ, FAKE_MODE="fable"):
                talk(claude, "The last Claude turn will fail.")
            gate = box.dir / "hold"

            async def scenario(pilot, app):
                await app.resume_conversation(codex.thread.id)
                await to(pilot, app, "codex")
                with patch.dict(os.environ, FAKE_MODE="gate", FAKE_GATE=str(gate)):
                    await send(pilot, app, "This reply will wait.")
                    await until(pilot, lambda: turns(box)[-1][2] == "This reply will wait.")
                    await send(pilot, app, "This owner message is queued.")
                    await to(pilot, app, "claude")
                    await send(pilot, app, "/fresh show")
                    packs = lambda: [line.text.plain for line in app.query(Line) if line.text.plain.startswith(INTRO)]
                    await until(pilot, packs)
                    unfinished = packs()[-1].split("\n\nOpen · What is unfinished\n", 1)[1]
                    self.assertIn("Claude Code's last turn failed.", unfinished)
                    self.assertIn("Codex's last turn still replying.", unfinished)
                    self.assertIn("Waiting for Codex\nThis owner message is queued.", unfinished)
                    self.assertEqual(turns(box)[-1][2], "This reply will wait.")
                    gate.touch()
                    await settle(pilot, app, 2)

            run(box, scenario)

    def test_old_turns_and_native_record_stay_in_place(self):
        with Sandbox() as box:
            codex, claude = conversation(box)
            rows = [row["id"] for row in history.conversation_turns(box.db, codex.thread.id)]
            events = [history.turn_events(box.db, turn_id) for turn_id in rows]
            old = claude.adapter.session_record(claude.session)
            content = old.read_bytes()
            line_mode(box, f"/resume {claude.session}", "/fresh")
            self.assertNotEqual(turns(box)[-1][1], claude.session)
            self.assertEqual(old.read_bytes(), content)
            self.assertEqual([history.turn_events(box.db, turn_id) for turn_id in rows], events)

            async def scenario(pilot, app):
                await app.resume_conversation(codex.thread.id)
                await pilot.pause(.3)
                bands_in_order = [row.make() for row in app.transcript.rows.entries
                                  if getattr(row.make, "func", None) is UserMessage]
                self.assertEqual([band.text for band in bands_in_order[:2]],
                                 ["Keep the generated note.", "Check the generated note."])
                self.assertIn(DIVIDER, bands_in_order[2].divider)
                self.assertEqual(set(app.panes), {"codex", "claude"})

            run(box, scenario)

    def test_fresh_keeps_overlap_and_does_not_mark_late_work_seen(self):
        with Sandbox() as box:
            codex, _ = conversation(box)
            gate = box.dir / "hold"
            hand_over = box.dir / "hand-over"

            async def scenario(pilot, app):
                await app.resume_conversation(codex.thread.id)
                await to(pilot, app, "codex")
                with patch.dict(os.environ, FAKE_MODE="gate", FAKE_GATE=str(gate)):
                    await send(pilot, app, "Keep Codex working.")
                    await until(pilot, lambda: turns(box)[-1][2] == "Keep Codex working.")
                await to(pilot, app, "claude")
                with patch.dict(os.environ, FAKE_MODE="gate", FAKE_GATE=str(hand_over)):
                    await send(pilot, app, "/fresh")
                    await until(pilot, lambda: turns(box)[-1][2].startswith(INTRO))
                    gate.touch()
                    await until(pilot, lambda: app.turns_finished == 1)
                    hand_over.touch()
                    await settle(pilot, app, 2)
                book = history.reply_evidence(box.db, app.pane.ws.turn_id)
                self.assertIn(history.OVERLAP_NOTE, book["notes"])
                await send(pilot, app, "/catchup show")
                await until(pilot, lambda: "Seen · Turns you missed" in plain_screen(app))
                self.assertIn("Codex: finished", plain_screen(app))

            run(box, scenario)

    def test_failure_and_escape_keep_the_old_id_and_allow_retry(self):
        for mode in ("fable", "gate"):
            with self.subTest(mode=mode), Sandbox() as box:
                codex, claude = conversation(box)
                os.environ["FAKE_GATE"] = str(box.dir / "hold")

                async def scenario(pilot, app):
                    await app.resume_conversation(codex.thread.id)
                    await to(pilot, app, "claude")
                    with patch.dict(os.environ, FAKE_MODE=mode):
                        await send(pilot, app, "/fresh")
                        await until(pilot, lambda: len(turns(box)) == 3)
                        self.assertNotEqual(turns(box)[-1][1], claude.session)
                        if mode == "gate":
                            await pilot.press("escape")
                        await settle(pilot, app, 1)
                    self.assertIn(ROLLBACK, plain_screen(app))
                    self.assertEqual(app.pane.ws.session, claude.session)
                    await send(pilot, app, "Carry on using the old session.")
                    await settle(pilot, app, 2)
                    self.assertEqual(turns(box)[-1][1], claude.session)
                    await send(pilot, app, "/fresh")
                    await settle(pilot, app, 3)
                    self.assertNotEqual(app.pane.ws.session, claude.session)
                    self.assertEqual(turns(box)[-1][1], app.pane.ws.session)

                run(box, scenario)

    def test_cut_handover_recovers_old_id_in_a_new_process(self):
        with Sandbox() as box:
            codex, claude = conversation(box)
            env = {**os.environ, "XFRAME_PLAIN": "1",
                   "FAKE_MODE": "gate", "FAKE_GATE": str(box.dir / "hold")}
            entry = ("import sys; from pathlib import Path; from cli import interactive, open_workspace_db; "
                     "db, error = open_workspace_db(Path(sys.argv[1])); "
                     "assert db is not None, error; interactive(db)")
            env["PYTHONPATH"] = str(ROOT)
            log = box.dir / "xframe.log"
            with log.open("w") as output, subprocess.Popen(
                    [sys.executable, "-u", "-c", entry, str(box.db_path)], cwd=box.workspace,
                    env=env, stdin=subprocess.PIPE, stdout=output, stderr=subprocess.STDOUT,
                    text=True) as process:
                try:
                    process.stdin.write(f"/resume {claude.session}\n/fresh\n")
                    process.stdin.flush()
                    deadline = time.monotonic() + 10
                    while len(turns(box)) < 3 and process.poll() is None and time.monotonic() < deadline:
                        time.sleep(.05)
                    self.assertGreater(len(turns(box)), 2, log.read_text())
                    pending = turns(box)[-1]
                    self.assertNotEqual(pending[1], claude.session)
                    process.send_signal(signal.SIGKILL)
                    process.wait(5)
                finally:
                    if process.poll() is None:
                        process.kill()
                        process.wait(5)
            output = line_mode(box, f"/resume {pending[1]}", "After closing mid-reply.")
            self.assertIn(ROLLBACK, output)
            self.assertEqual(turns(box)[-1], ("claude", claude.session, "After closing mid-reply."))

            async def scenario(pilot, app):
                await app.resume_conversation(codex.thread.id)
                await pilot.pause(.3)
                self.assertIn(ROLLBACK, plain_screen(app))

            run(box, scenario)

    def test_refusals_leave_selection_session_and_queue_unchanged(self):
        with Sandbox() as box:
            os.environ["FAKE_GATE"] = str(box.dir / "hold")

            async def scenario(pilot, app):
                await to(pilot, app, "claude")
                await send(pilot, app, "/fresh")
                self.assertIn("Claude Code has no session in this chat yet.", plain_screen(app))
                await send(pilot, app, "First reply.")
                await settle(pilot, app, 1)
                pane = app.pane
                old = pane.ws.session
                app.set_terminal_mode(True)
                await send(pilot, app, "/fresh show")
                self.assertIn("/fresh is only available in chat.", plain_screen(app))
                app.set_terminal_mode(False)
                pane.ws.task = 123
                await send(pilot, app, "/fresh")
                self.assertIn("/fresh is only available in chat.", plain_screen(app))
                pane.ws.task = None
                with patch.dict(os.environ, FAKE_MODE="gate"):
                    await send(pilot, app, "Hold this reply.")
                    await until(pilot, lambda: len(turns(box)) == 2)
                    await send(pilot, app, "Keep this waiting.")
                    await send(pilot, app, "/fresh")
                    self.assertIn("Claude Code is replying or has messages waiting.", plain_screen(app))
                    self.assertEqual([str(text) for _, text in app.queue], ["Keep this waiting."])
                    (box.dir / "hold").touch()
                    await settle(pilot, app, 3)
                self.assertEqual({sid for _, sid, _ in turns(box)}, {old})

            run(box, scenario)

    def test_context_catchup_review_evidence_and_model_follow_the_active_session(self):
        with Sandbox(FAKE_CODEX_APPSERVER="on") as box:
            codex, claude = conversation(box)
            sessions.store_context(box.db, codex.session, "codex", 900000, 1000000)
            os.environ["FAKE_BOOK_LITERAL"] = json.dumps([
                ("printf 'fresh work\\n' > fresh-note.txt", str(box.workspace))
            ])
            with patch.dict(os.environ, FAKE_MODE="bookliteral"):
                line_mode(box, f"/resume {codex.session}", "/fresh " + WORDS)
            new = turns(box)[-1][1]
            self.assertNotEqual(new, codex.session)
            self.assertNotEqual(sessions.context_of(box.db, new), sessions.context_of(box.db, codex.session))
            self.assertIsNotNone(sessions.context_of(box.db, new))
            resume = f"/resume {new}"
            own = line_mode(box, f"/resume {codex.session}", "/catchup show")
            self.assertIn("Nothing to catch up: xframe has sent Codex every finished turn of this chat.", own)
            other = line_mode(box, f"/resume {claude.session}", "/catchup show")
            for expected in ("fresh session for Codex: finished", WORDS, "fresh-note.txt", "exit 0"):
                self.assertIn(expected, other)
            self.assertNotIn(INTRO, other)
            evidence = line_mode(box, resume, "/evidence")
            self.assertIn("exit 0  cat note.txt", evidence)
            self.assertNotIn("fresh-note.txt", evidence)
            earlier = line_mode(box, resume, "/evidence 1", "/evidence earlier")
            self.assertIn("new  fresh-note.txt", earlier)
            self.assertIn(WORDS, earlier)
            shown = pack_in(line_mode(box, resume, "/review show"))
            self.assertTrue(shown.startswith("Owner's message\nKeep the generated note.\n"))
            self.assertNotIn("fresh-note.txt", shown)
            self.assertNotIn(WORDS, shown)
            self.assertNotIn(INTRO, evidence + earlier + shown)

            async def scenario(pilot, app):
                await app.resume_conversation(codex.thread.id)
                await to(pilot, app, "codex")
                self.assertEqual(app.pane.ws.session, new)
                await send(pilot, app, "/model gpt-6.2-sol")
                await send(pilot, app, "Use the selected model.")
                await settle(pilot, app, 1)
                self.assertEqual(turns(box)[-1][1], new)
                self.assertIn("gpt-6.2-sol", box.turn_calls()[-1]["argv"])

            run(box, scenario)

    def test_launch_uses_current_model_effort_compact_limit_and_tool_cap(self):
        with Sandbox(FAKE_CODEX_APPSERVER="off") as box:
            codex, claude = conversation(box)
            sessions.set_entry(box.db, codex.session, model="gpt-6.2-sol", effort="high")
            sessions.set_entry(box.db, claude.session, model="sonnet", effort="high")
            line_mode(box, f"/resume {codex.session}", "/compact-at codex 165000", "/tool-cap 1500", "/fresh")
            argv = box.turn_calls()[-1]["argv"]
            self.assertTrue(argv[-1].startswith(INTRO))
            for option in ("gpt-6.2-sol", "model_reasoning_effort=high",
                           "model_auto_compact_token_limit=165000", "tool_output_token_limit=1500"):
                self.assertIn(option, box.turn_calls()[-1]["raw_argv"])
            line_mode(box, f"/resume {claude.session}", "/compact-at claude 172000", "/fresh")
            call = box.turn_calls()[-1]
            self.assertTrue(call["argv"][-1].startswith(INTRO))
            self.assertIn("--session-id", call["argv"])
            self.assertIn("sonnet", call["argv"])
            self.assertIn("high", call["argv"])
            self.assertEqual(call["raw_argv"][:2], ["--autocompact", "172000"])

    def test_help_command_list_and_readme_name_both_forms(self):
        with Sandbox() as box:
            for chunk in (line_mode(box, "/help"), (ROOT / "docs/GUIDE.md").read_text()):
                self.assertIn("/fresh show", chunk)
                self.assertIn("/fresh [", chunk)

            async def scenario(pilot, app):
                self.assertIn("/fresh", [choice.value for choice in app.palette().choices])
                self.assertIn("/fresh show", app.help_text()[0].plain)

            run(box, scenario)
