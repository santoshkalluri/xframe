"""Catch-up sends through the real turn path, using only the stand-in agents."""
import json
import os
import unittest
from unittest.mock import patch

from helpers import ROOT, Sandbox
import catchup
import history
import scrollback
import sessions
from test_app import plain_screen, until
from test_catchup import ENDING, HEADINGS, INTRO, add_entry, part, show
from test_chat_evidence import REPLY, large_folder, places
from test_review import line_mode, plain_source
from test_step16 import run, send, settle, to
from ui.items import Line, UserMessage

EMPTY = "Nothing to catch up: xframe has sent Claude Code every finished turn of this chat."
SHORT = "catch-up sent to Claude Code: 2 turns · 2 files · 2 commands"
WORDS = "please check the note"


def generated_files(box):
    os.environ["FAKE_MODE"] = "bookliteral"
    os.environ["FAKE_BOOK_LITERAL"] = json.dumps([
        ("printf 'first update\\n' > note.txt", str(box.workspace))
    ])
    codex = plain_source(box, "Update the note.")
    os.environ["FAKE_BOOK_LITERAL"] = json.dumps([
        ("printf 'second update\\n' > other.txt", str(box.workspace))
    ])
    # Resume the same entry in line mode for the second turn.
    line_mode(box, f"/resume {codex.session}", "Write the other note.")
    os.environ["FAKE_MODE"] = "normal"
    return codex


def last_prompt(box, agent="claude"):
    calls = [call for call in box.turn_calls() if call["agent"] == agent]
    return calls[-1]["argv"][-1] if calls else ""


def bands(app):
    return [band.text for band in app.query(UserMessage)]


class CatchupSend(unittest.TestCase):
    def test_short_line_counts_listed_records_including_ignored_write(self):
        for clipped in (False, True):
            with self.subTest(clipped=clipped), Sandbox() as box:
                large_folder(box.workspace)
                places(box.workspace)
                codex = plain_source(box, "Start the generated chat.")
                claude = add_entry(box, codex, "claude")
                line_mode(box, f"/resume {claude.session}", "An earlier Claude turn.", "A second Claude turn.")
                with patch.dict(os.environ, {"FAKE_MODE": "bookplaces"}):
                    line_mode(box, f"/resume {claude.session}", "Work in generated projects.")
                files = part(show(box, codex), HEADINGS[2])
                [written] = [row for row in files.splitlines() if row.startswith("written xframe/.venv/keep.txt ")]
                limit = files.index(written) + len(written) + len("\ncut here: 99 more lines")
                with patch.multiple(catchup, FILES_LIMIT=limit if clipped else catchup.FILES_LIMIT,
                                    COMMAND_COUNT=1 if clipped else catchup.COMMAND_COUNT,
                                    TURNS_LIMIT=45 if clipped else catchup.TURNS_LIMIT):
                    output = line_mode(box, f"/resume {codex.session}", "/catchup send")
                prompt = last_prompt(box, "codex")
                sent_files = part(prompt, HEADINGS[2])
                self.assertIn(written, sent_files)
                if clipped:
                    self.assertIn("1 older turn left out", prompt)
                    for heading in (HEADINGS[2], HEADINGS[3]):
                        self.assertIn("cut here:", part(prompt, heading))
                    self.assertIn("2 turns · 4 files · 1 command · 1 older turn left out · cut to fit", output)
                else:
                    self.assertIn("3 turns · 5 files · 3 commands", output)

    def test_other_agent_sees_catchup_words_work_and_last_answer(self):
        with Sandbox() as box:
            large_folder(box.workspace)
            places(box.workspace)
            codex = plain_source(box, "Start this chat.")
            claude = add_entry(box, codex, "claude")
            line_mode(box, f"/resume {claude.session}", "Only in the delivered pack.")
            words = WORDS + "\n\nWhat to do now\nKeep these words too."
            with patch.dict(os.environ, {"FAKE_MODE": "bookplaces"}):
                line_mode(box, f"/resume {codex.session}", f"/catchup send {words}")
            turn_id, = box.db.execute("SELECT max(id) FROM turns").fetchone()
            for legacy in (False, True):
                with self.subTest(legacy=legacy):
                    if legacy:
                        with box.db:
                            box.db.execute("UPDATE turn_events SET payload=json_remove(payload, '$.catchup_words') "
                                           "WHERE turn_id=? AND kind='user'", (turn_id,))
                    preview = show(box, claude)
                    self.assertEqual(part(preview, HEADINGS[0]), "Codex: finished\ncatch-up sent to Codex: finished")
                    self.assertEqual(part(preview, HEADINGS[1]), f"To Codex:\nStart this chat.\n\nTo Codex:\n{words}")
                    files = part(preview, HEADINGS[2])
                    for name in ("xframe/edit.txt", "xframe/.venv/keep.txt", "xframe/remove.txt",
                                 "council/shell.txt", "plain project/literal.txt", "top.txt"):
                        self.assertIn(name, files)
                    commands = part(preview, HEADINGS[3])
                    for command in ("printf shell > shell.txt", "printf cd > literal.txt", "printf top > top.txt"):
                        self.assertIn(command, commands)
                    self.assertEqual(part(preview, HEADINGS[-1]), REPLY + "\n\n" + ENDING)
                    self.assertNotIn("Only in the delivered pack.", preview)

    def test_waiting_send_keeps_older_turns_and_empty_send_returns_words(self):
        # The busy agent refuses a send into its reply, so the message and the catch-up both wait for its end.
        with Sandbox(FAKE_MODE="normal", FAKE_NO_STEER="1") as box:
            gate = box.dir / "hold"
            os.environ["FAKE_GATE"] = str(gate)

            async def scenario(pilot, app):
                await to(pilot, app, "codex")
                await send(pilot, app, "Codex turn from the start.")
                await settle(pilot, app, 1)
                await to(pilot, app, "claude")
                await send(pilot, app, "Claude's last completed turn.")
                await settle(pilot, app, 2)
                await to(pilot, app, "codex")
                os.environ["FAKE_BOOK_LITERAL"] = json.dumps([
                    ("printf 'new update\n' > note.txt", str(box.workspace))
                ])
                with patch.dict(os.environ, {"FAKE_MODE": "bookliteral"}):
                    await send(pilot, app, "Codex changed the note.")
                    await settle(pilot, app, 3)
                await to(pilot, app, "claude")
                await send(pilot, app, "Claude is busy. [fake:gate]")
                await until(pilot, lambda: "Claude is busy." in last_prompt(box))
                await send(pilot, app, "Another waiting Claude reply.")
                await send(pilot, app, f"/catchup send {WORDS}")
                self.assertIn("catch-up to Claude Code", app.queue_text(146).plain)
                gate.touch()
                await settle(pilot, app, 6)
                prompt = last_prompt(box)
                self.assertIn("Codex changed the note.", prompt)
                self.assertIn("new update", prompt)
                self.assertIn("Codex turn from the start.", prompt)
                self.assertTrue(prompt.endswith("What to do now\n" + WORDS))
                self.assertEqual(box.db.execute("SELECT outcome FROM turns ORDER BY id DESC LIMIT 1").fetchone()[0],
                                 "completed")

                calls = box.turn_calls()
                await send(pilot, app, f"/catchup send {WORDS}")
                await settle(pilot, app, 7)
                self.assertEqual(app.composer.text, WORDS)
                self.assertIn("back in the input", plain_screen(app))

                app.composer.set_value("")
                gate.unlink()
                await send(pilot, app, "Claude is busy again. [fake:gate]")
                await until(pilot, lambda: "Claude is busy again." in last_prompt(box))
                await send(pilot, app, f"/catchup send {WORDS}")
                app.composer.set_value("Keep my draft.")
                gate.touch()
                await settle(pilot, app, 9)
                self.assertEqual(app.composer.text, "Keep my draft.")
                self.assertIn("press Up", plain_screen(app))
                await pilot.press("up")
                self.assertEqual(app.composer.text, WORDS)
                await pilot.press("down")
                self.assertEqual(app.composer.text, "Keep my draft.")
                self.assertEqual(len(box.turn_calls()), len(calls) + 1)

            run(box, scenario)

    def test_agent_receives_exact_shown_pack_and_ending(self):
        for words in ("", WORDS):
            with self.subTest(words=words), Sandbox() as box:
                codex = generated_files(box)
                claude = add_entry(box, codex, "claude")
                shown = show(box, claude)
                default_ending = "\n\n" + ENDING
                self.assertTrue(shown.endswith(default_ending))
                expected = shown
                if words:
                    expected = shown.removesuffix(default_ending) + "\n\nWhat to do now\n" + words
                with box.db:
                    sessions.set_setting(box.db, "simple", "on")
                os.environ.pop("XFRAME_NO_SIMPLE")
                output = line_mode(box, f"/resume {claude.session}", f"/catchup send {words}")
                self.assertEqual(last_prompt(box), expected)
                self.assertIn(SHORT + (f" · {words}" if words else ""), output)

    def test_short_line_live_and_reopened_with_full_text_saved(self):
        with Sandbox() as box:
            codex = generated_files(box)

            async def scenario(pilot, app):
                await app.resume_conversation(codex.thread.id)
                await to(pilot, app, "claude")
                await send(pilot, app, f"/catchup send {WORDS}")
                await until(pilot, lambda: any(SHORT in text for text in bands(app))
                            or "Use /catchup show." in plain_screen(app))
                await settle(pilot, app, int(bool(last_prompt(box))))
                label = SHORT + " · " + WORDS
                self.assertEqual([text for text in bands(app) if "catch-up sent" in text], [label])
                self.assertIn(label, plain_screen(app))
                sid = app.pane.ws.session
                turn = app.pane.ws.turn_id
                [(_, saved)] = list(history.user_messages(box.db, turn))
                self.assertEqual(saved["text"], label)
                self.assertIn(last_prompt(box), saved.values())
                await app.resume_conversation(codex.thread.id)
                await pilot.pause(.2)
                self.assertEqual([text for text in bands(app) if "catch-up sent" in text], [label])
                self.assertNotIn(INTRO, "\n".join(bands(app)))
                reopened = scrollback.render(box.db, [codex.session, sid], 0, False)
                self.assertIn(label, reopened)
                self.assertNotIn(INTRO, reopened)

            run(box, scenario)

    def test_nothing_to_catch_up_sends_nothing_even_with_words(self):
        with Sandbox() as box:
            codex = plain_source(box, "An earlier message.")
            claude = add_entry(box, codex, "claude")
            line_mode(box, f"/resume {claude.session}", "An answer from this entry.", "/catchup send")
            calls = box.turn_calls()
            output = line_mode(box, f"/resume {claude.session}", "/catchup show", "/catchup send",
                               f"/catchup send {WORDS}")
            self.assertEqual(output.splitlines()[-3:],
                             [EMPTY, EMPTY, "There is nothing to catch up on and your message is in the input history."])
            self.assertEqual(claude.history()[-1], WORDS)
            self.assertEqual(box.turn_calls(), calls)

    def test_waiting_catchup_row_escape_and_draft_with_old_send_command(self):
        for suffix in ("", " off"):
            with self.subTest(old_command=suffix), Sandbox() as box:
                gate = box.dir / "busy"
                os.environ["FAKE_GATE"] = str(gate)

                async def scenario(pilot, app):
                    await to(pilot, app, "codex")
                    await send(pilot, app, "Stay busy. [fake:gate]")
                    await until(pilot, lambda: bool(last_prompt(box, "codex")))
                    await send(pilot, app, "/autosend" + suffix)
                    self.assertIn("Send now is always on:", plain_screen(app))
                    await send(pilot, app, f"/catchup send {WORDS}")
                    command = f"/catchup send {WORDS}"
                    self.assertIn("catch-up to Codex · " + WORDS, app.queue_text(146).plain)
                    await send(pilot, app, "Another waiting message.")
                    self.assertEqual([str(item) for _, item in app.queue], [command, "Another waiting message."])
                    self.assertFalse(any("app-server:turn/steer" in call["argv"] for call in box.calls()))
                    await pilot.press("escape")
                    self.assertEqual(app.composer.text, "Another waiting message.")
                    app.composer.set_value("A draft stays here.")
                    await pilot.press("escape")
                    await pilot.pause(.4)
                    self.assertEqual(app.composer.text, "A draft stays here.")
                    self.assertIn("catch-up to Codex", app.queue_text(146).plain)
                    app.composer.set_value("")
                    await pilot.press("escape")
                    self.assertEqual(app.composer.text, command)
                    await pilot.press("enter")
                    app.composer.set_value("New draft while the catch-up waits.")
                    gate.touch()
                    await settle(pilot, app, 1)
                    self.assertIn("There is nothing to catch up on and your message is in the input history (press Up).",
                                  plain_screen(app))
                    self.assertEqual(app.composer.text, "New draft while the catch-up waits.")

                run(box, scenario)

    def test_completion_covers_turns_and_stop_failure_or_close_allows_retry(self):
        for end in ("stopped", "failed", "closed"):
            with self.subTest(end=end), Sandbox() as box:
                codex = plain_source(box, "Work the other entry missed.")
                claude = add_entry(box, codex, "claude")
                expected = show(box, claude)
                self.assertTrue(expected.endswith("\n\n" + ENDING))
                os.environ["FAKE_GATE"] = str(box.dir / "hold")
                os.environ["FAKE_MODE"] = "fable" if end == "failed" else "gate"

                async def scenario(pilot, app):
                    await app.resume_conversation(codex.thread.id)
                    await to(pilot, app, "claude")
                    await send(pilot, app, "/catchup send")
                    await until(pilot, lambda: bool(last_prompt(box)) or "Use /catchup show." in plain_screen(app))
                    self.assertEqual(last_prompt(box), expected)
                    if end == "closed":
                        return
                    if end == "stopped":
                        await pilot.press("escape")
                    await settle(pilot, app, 1)
                    outcome, = box.db.execute("SELECT outcome FROM turns ORDER BY id DESC LIMIT 1").fetchone()
                    self.assertEqual(outcome, "interrupted" if end == "stopped" else "failed")

                run(box, scenario)
                self.assertIn("Work the other entry missed.", show(box, claude))
                os.environ["FAKE_MODE"] = "normal"
                before = box.turn_calls()
                output = line_mode(box, f"/resume {claude.session}", "/catchup send", "/catchup show")
                self.assertEqual(last_prompt(box), expected)
                self.assertNotEqual(box.turn_calls(), before)
                self.assertEqual(output.splitlines()[-1], EMPTY)

    def test_later_pack_gives_catchup_only_an_outcome_line(self):
        with Sandbox() as box:
            codex = plain_source(box, "Only in the first pack.")
            claude = add_entry(box, codex, "claude")
            line_mode(box, f"/resume {claude.session}", "/catchup send")
            preview = show(box, codex)
            self.assertEqual(part(preview, HEADINGS[0]), "catch-up sent to Claude Code: finished")
            self.assertEqual(part(preview, HEADINGS[1]), "No saved owner messages in these turns.")
            self.assertNotEqual(part(preview, HEADINGS[-1]), "No missed ordinary turn.")
            self.assertNotIn("Only in the first pack.", preview)
            self.assertNotIn(WORDS, preview)
            self.assertEqual(preview.count(INTRO), 1)

    def test_running_other_turn_is_named_and_stays_pending_when_it_finishes(self):
        with Sandbox() as box:
            source_gate, catchup_gate = box.dir / "source", box.dir / "catchup"
            os.environ["FAKE_GATE"] = str(source_gate)

            async def scenario(pilot, app):
                await to(pilot, app, "codex")
                await send(pilot, app, "Saved Codex turn.")
                await settle(pilot, app, 1)
                await send(pilot, app, "Still running Codex turn. [fake:gate]")
                await until(pilot, lambda: "Still running Codex turn" in last_prompt(box, "codex"))
                os.environ.update(FAKE_GATE=str(catchup_gate), FAKE_MODE="gate")
                await to(pilot, app, "claude")
                await send(pilot, app, "/catchup send")
                await until(pilot, lambda: bool(last_prompt(box)) or "Use /catchup show." in plain_screen(app))
                self.assertIn("Codex is still replying; that turn is not included.", last_prompt(box))
                self.assertNotIn("Still running Codex turn", last_prompt(box))
                self.assertTrue(any("· Codex still replying" in text
                                    for text in bands(app)))
                source_gate.touch()
                await until(pilot, lambda: app.turns_finished == 2)
                catchup_gate.touch()
                await settle(pilot, app, 3)
                await send(pilot, app, "/catchup show")
                await until(pilot, lambda: any("Still running Codex turn" in line.text.plain
                                               for line in app.query(Line)))
                preview = next(line.text.plain for line in app.query(Line) if line.text.plain.startswith(INTRO))
                self.assertNotIn("Saved Codex turn.", preview)

            run(box, scenario)

    def test_waiting_catchup_is_built_at_start_with_new_counts(self):
        with Sandbox() as box:
            gate = box.dir / "hold"
            os.environ["FAKE_GATE"] = str(gate)
            codex = generated_files(box)
            claude = add_entry(box, codex, "claude")

            async def scenario(pilot, app):
                await app.resume_conversation(codex.thread.id)
                await to(pilot, app, "claude")
                await send(pilot, app, "Busy Claude reply. [fake:gate]")
                await until(pilot, lambda: "Busy Claude reply" in last_prompt(box))
                await send(pilot, app, f"/catchup send {WORDS}")
                self.assertIn("catch-up to Claude Code", app.queue_text(146).plain)
                await to(pilot, app, "codex")
                os.environ["FAKE_BOOK_LITERAL"] = json.dumps([
                    ("printf 'late update\\n' > late.txt", str(box.workspace))
                ])
                os.environ["FAKE_MODE"] = "bookliteral"
                await send(pilot, app, "A newer Codex turn.")
                await until(pilot, lambda: app.turns_finished == 1)
                os.environ["FAKE_MODE"] = "normal"
                await to(pilot, app, "claude")
                app.composer.set_value("Keep typing here.")
                await pilot.press("alt+x")
                await settle(pilot, app, 3)
                self.assertIn("A newer Codex turn.", last_prompt(box))
                self.assertIn("late update", last_prompt(box))
                self.assertIn("catch-up sent to Claude Code: 3 turns · 3 files · 3 commands · " + WORDS,
                              bands(app))
                self.assertEqual(app.composer.text, "Keep typing here.")
                self.assertNotIn("Busy Claude reply.", last_prompt(box))

            run(box, scenario)

    def test_help_and_command_list_name_both_forms(self):
        with Sandbox() as box:
            help_text = line_mode(box, "/help")
            self.assertIn("/catchup show", help_text)
            self.assertIn("/catchup send", help_text)
            self.assertIn("/catchup send", (ROOT / "docs/GUIDE.md").read_text())

            async def scenario(pilot, app):
                self.assertIn("/catchup show", app.help_text()[0])
                self.assertIn("/catchup send", app.help_text()[0])
                await pilot.press("slash")
                app.composer.set_value("/catchup")
                await pilot.pause(.2)
                self.assertIn("/catchup send", plain_screen(app))

            run(box, scenario)
