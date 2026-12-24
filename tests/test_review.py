"""Manual chat review with generated folders, saved turns, and stand-in agents."""
import asyncio
import hashlib
import io
import json
import os
from pathlib import Path
import shlex
import subprocess
import sys
import unittest
from contextlib import chdir, redirect_stdout
from dataclasses import replace
from threading import Event
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
sys.path.insert(0, str(Path(__file__).resolve().parent))

import chat_evidence
import history
import linemode
import review
import metrics
import scrollback
import sessions
from agents.base import Tool
from textual.selection import SELECT_ALL
from textual.widgets import Static
from agents import profiles
from helpers import ROOT, Sandbox
from test_app import plain_screen, until
from test_chat_evidence import REPLY, book, fixture, large_folder, places, plain, repo
from test_part3 import say
from test_start_entries import generated_profiles
from test_step16 import run, send, settle, to
from ui.items import Line
from workspace import Recorder, Workspace

START = "b1dc4483e3b4b1fa8d5d5c6cfdb44b96719433a9"
OWNER = "Update the generated notes."
HEADINGS = ("Owner's message", "Review instructions", "Files xframe saw",
            "Commands xframe saw (run by the first agent)", "The first agent's account (not evidence)")
CLAIM = HEADINGS[-1]
VERDICTS = ("accepted", "needs revision", "insufficient evidence", "incorrect conclusion", "blocked",
            "human judgment required")
SENT = "/review → Claude Code: Codex's reply · 3 files · 2 commands"
NO_COMMAND = " · the reviewer ran no command"
OVERLAP = "Another agent was also working during this reply; some of these changes may be its."


def line_mode(box, *inputs):
    output = io.StringIO()
    with chdir(box.workspace), patch("builtins.input", side_effect=(*inputs, "/exit")), redirect_stdout(output):
        linemode.run(box.db)
    return output.getvalue()


def pack_in(output):
    start = output.find(HEADINGS[0] + "\n")
    if start == -1:
        raise AssertionError("No review pack was shown")
    return output[start:].rstrip()  # /review show is the last thing these runs print


def preview(box, ws):
    return pack_in(line_mode(box, f"/resume {ws.session}", "/review show"))


def plain_source(box, message):
    ws = Workspace(box.db, box.workspace)
    ws.set_agent("codex")
    with redirect_stdout(io.StringIO()):
        asyncio.run(linemode.turn(ws, message))
    return ws


def plain_partner(box, ws):
    return sessions.create_session(box.db, "claude", box.workspace, "Reviewer", conversation=ws.thread.id)


def write_during_reply(box, name, content):
    command = f"printf %s {shlex.quote(content)} > {shlex.quote(name)}"
    os.environ["FAKE_BOOK_LITERAL"] = json.dumps([(command, str(box.workspace))])
    return plain(box, "bookliteral")[0]


def generated_failure_output():
    add = Recorder.add
    output = "B" * 3955 + " https://generated:output-password-fixture-long-piece@example.test/"

    def record(recorder, event, point=None):
        if isinstance(event, Tool) and event.exit_code == 7:
            event = replace(event, output=output)
        return add(recorder, event, point)

    return patch.object(Recorder, "add", record)


class Review(unittest.TestCase):
    def setUp(self):
        self.addCleanup(profiles.unload)

    def test_private_key_files_omit_all_content_from_either_version(self):
        with Sandbox() as box:
            root = box.workspace
            key = ("-----BEGIN OPENSSH PRIVATE KEY-----\n" + "padding\n" * 6
                   + "OLD_KEY_BODY\n" + "padding\n" * 6 + "-----END OPENSSH PRIVATE KEY-----\n")
            (root / "old.txt").write_text(key)
            (root / "kept.txt").write_text(key)
            (root / "present.txt").write_text("old ordinary line\n")
            repo(root, "old.txt", "kept.txt", "present.txt")
            (root / "present.tmp").write_text(key.replace("OLD_KEY_BODY", "PRESENT_KEY_BODY"))
            (root / "wide.tmp").write_text(key, encoding="utf-16")
            command = ("sed -i s/OLD_KEY_BODY/NEW_KEY_BODY/ kept.txt; "
                       "printf 'ordinary replacement\n' > old.txt; "
                       "cp present.tmp present.txt; mv present.tmp untracked.txt; mv wide.tmp wide.txt")
            os.environ["FAKE_BOOK_LITERAL"] = json.dumps([(command, str(root))])
            ws, _ = plain(box, "bookliteral")
            plain_partner(box, ws)
            line_mode(box, f"/resume {ws.session}", "/review claude")
            pack = box.turn_calls()[-1]["argv"][-1]
            files = pack.split("Files xframe saw\n")[1].split("\n\nCommands xframe saw")[0]
            for name in ("kept.txt", "old.txt", "present.txt", "untracked.txt", "wide.txt"):
                with self.subTest(name=name):
                    self.assertIn(f"{name} · SHA-256", files)
                    self.assertIn(f"{name}\ncontent not shown: the file holds a private key", files)
            for hidden in ("KEY_BODY", "padding", "ordinary replacement", "diff --git", "Untracked content:"):
                self.assertNotIn(hidden, files)

    def test_review_uses_latest_finished_turn_without_final_text(self):
        with Sandbox() as box:
            repo(box.workspace, "note.txt")
            ws = plain_source(box, "Earlier ordinary answer [fake:bookquiet]")
            os.environ["FAKE_BOOK_LITERAL"] = json.dumps([
                ("printf 'later file change\n' > note.txt", str(box.workspace)),
            ])
            with redirect_stdout(io.StringIO()):
                asyncio.run(linemode.turn(ws, "Latest owner words [fake:bookliteral]"))
            with box.db:
                box.db.execute("DELETE FROM turn_events WHERE turn_id=? AND kind='text'", (ws.turn_id,))
            plain_partner(box, ws)
            line_mode(box, f"/resume {ws.session}", "/review claude")
            pack = box.turn_calls()[-1]["argv"][-1]
            self.assertTrue(pack.startswith("Owner's message\nLatest owner words"))
            self.assertIn("+later file change", pack)
            self.assertIn("1. printf 'later file change↵' > note.txt", pack)
            self.assertTrue(pack.endswith(CLAIM + "\nThe agent gave no final answer."))

    def test_pending_review_cancels_on_escape_submission_or_entry_switch(self):
        for action in ("escape", "submission", "switch"):
            with self.subTest(action=action), Sandbox() as box:
                entered, release, finished = Event(), Event(), Event()
                build = review.pack

                def delayed(source):
                    entered.set()
                    release.wait(5)
                    try:
                        return build(source)
                    finally:
                        finished.set()

                async def scenario(pilot, app):
                    await to(pilot, app, "codex")
                    await say(pilot, app, "Generated owner work [fake:bookquiet]")
                    try:
                        await send(pilot, app, "/review claude")
                        await until(pilot, entered.is_set)
                        if action == "escape":
                            await pilot.press("escape")
                        elif action == "submission":
                            await say(pilot, app, "The owner sends something else [fake:bookquiet]")
                        else:
                            app.select("claude")
                            app.select("codex")
                    finally:
                        release.set()
                    await until(pilot, finished.is_set)
                    await pilot.pause(.25)
                    self.assertEqual(plain_screen(app).count("/review cancelled; nothing was sent."), 1)
                    self.assertEqual([call["agent"] for call in box.turn_calls()],
                                     ["codex", "codex"] if action == "submission" else ["codex"])

                with patch.object(review, "pack", delayed):
                    run(box, scenario, size=(146, 44))

    def test_closed_reviewer_stays_closed_when_reopening_and_after_restart(self):
        with Sandbox() as box:
            async def save(pilot, app):
                await to(pilot, app, "codex")
                await say(pilot, app, "Source before close [fake:bookquiet]")
                await to(pilot, app, "claude")
                await say(pilot, app, "Reviewer before close [fake:bookquiet]")
                chat, old = app.thread.id, app.pane.ws.session
                await send(pilot, app, "/close")
                await send(pilot, app, "/new")
                await check_closed(pilot, app, chat)
                return chat, old

            async def check_closed(pilot, app, chat):
                await app.resume_conversation(chat)
                self.assertEqual(list(app.panes), ["codex"])
                await send(pilot, app, "/review")
                self.assertIn("No second agent is open for review.", plain_screen(app))
                self.assertEqual(len(box.turn_calls()), 2)

            chat, old = run(box, save, size=(146, 44))

            async def reopen(pilot, app):
                await check_closed(pilot, app, chat)
                await send(pilot, app, "/claude")
                self.assertEqual(app.current, "claude")
                await say(pilot, app, "A fresh reviewer [fake:bookquiet]")
                self.assertNotEqual(app.pane.ws.session, old)

            run(box, reopen, size=(146, 44))

    def test_closed_unused_reviewer_is_not_restored_to_an_existing_chat(self):
        with Sandbox() as box:
            async def scenario(pilot, app):
                await to(pilot, app, "codex")
                await say(pilot, app, "An existing chat [fake:bookquiet]")
                chat = app.thread.id
                await to(pilot, app, "claude")
                self.assertIsNone(app.pane.ws.session)
                await send(pilot, app, "/close")
                await app.resume_conversation(chat)
                self.assertNotIn("claude", app.panes)
                await send(pilot, app, "/review")
                self.assertIn("No second agent is open for review.", plain_screen(app))
                self.assertEqual(len(box.turn_calls()), 1)

            run(box, scenario, size=(146, 44))

    def test_committed_file_uses_start_commit_and_undone_file_has_a_note(self):
        with Sandbox() as box:
            repo(box.workspace, "note.txt")
            command = ("printf 'committed edit\n' > note.txt; "
                       "git -c user.name=Fixture -c user.email=fixture@example.test commit -qm edit -- note.txt")
            os.environ["FAKE_BOOK_LITERAL"] = json.dumps([(command, str(box.workspace))])
            ws, _ = plain(box, "bookliteral")
            files = preview(box, ws).split("Files xframe saw\n")[1].split("\n\nCommands xframe saw")[0]
            self.assertIn("This file was committed during or after the reply; the diff is between "
                          "the commit at the start of the reply and the present commit.", files)
            self.assertIn("+committed edit", files)
            ws = write_during_reply(box, "note.txt", "edit to undo\n")
            (box.workspace / "note.txt").write_text("committed edit\n")
            self.assertIn("no uncommitted difference now; the change was committed or undone", preview(box, ws))

    def test_long_command_keeps_both_ends_with_exact_character_cut(self):
        with Sandbox() as box:
            command = "printf '%s' '" + "g" * 4200 + "'; printf fixture-end-marker"
            os.environ["FAKE_BOOK_LITERAL"] = json.dumps([(command, str(box.workspace))])
            ws, _ = plain(box, "bookliteral")
            commands = preview(box, ws).split(HEADINGS[3] + "\n")[1].split("\n\n" + CLAIM)[0]
            self.assertRegex(commands, r"(?m)^cut here: [1-9][0-9]* more characters$")
            first, mark, last = commands.partition("\nSaved output:")[0].splitlines()
            end, status, exit_note = last.rpartition(" · ")
            self.assertTrue(status)
            self.assertIn(exit_note, ("exit 0", "no exit code reported"))
            kept = len(first.removeprefix("1. ")) + len(end)
            self.assertEqual(mark, f"cut here: {len(command) - kept} more characters")
            self.assertTrue(first.startswith("1. printf"))
            self.assertTrue(end.endswith("printf fixture-end-marker"))
            self.assertNotIn("…", commands)

    def test_command_text_and_failure_output_are_masked_before_shortening(self):
        with Sandbox() as box:
            key = "sk-proj-FIXTUREMARKER234567890123456789"
            commands = [
                "printf '%s' " + "A" * 372 + " " + key,
                "printf x > 'two  spaces.txt'\nprintf y",
                "exit 7",
            ]
            os.environ["FAKE_BOOK_LITERAL"] = json.dumps([(cmd, str(box.workspace)) for cmd in commands])
            with generated_failure_output():
                ws, _ = plain(box, "bookliteral")
            pack = preview(box, ws)
            self.assertIn("[redacted: api key]", pack)
            self.assertNotIn("sk-proj-FIXTUR", pack)
            self.assertIn("printf x > 'two  spaces.txt'↵printf y", pack)
            self.assertIn("[redacted: password]", pack)
            self.assertNotIn("output-password", pack)

    def test_failure_output_marks_the_storage_cut_before_the_next_command(self):
        with Sandbox() as box:
            ws, _ = plain(box, "bookquiet")
            log = history.TurnLog(box.db, ws.session, ws.agent)
            log.event("user", text="Try the generated tests")
            recorder = Recorder(log, command_details=True)
            fragment = ("FAIL: test_stdin_rejects_invalid_utf8_even_in_a_comment "
                        "(tests.test_cli.CliTests.test")
            prefix = "earlier line\n" * 80
            output = prefix + "x" * (3999 - len(prefix) - len(fragment)) + "\n" + fragment
            recorder.add(Tool("failed", "Shell", state="error", command="generated batch", exit_code=1,
                              output=output + "_stdin_rejects_invalid_utf8_even_in_a_comment)\n"))
            recorder.add(Tool("next", "Shell", state="ok", command="python3 -m unittest -q", exit_code=0))
            commands = chat_evidence.commands(box.db, log.turn_id, {})
            log.event("chat_evidence", files=[], notes=[], commands=commands)
            log.finish(0, "completed")

            pack = preview(box, ws)
            self.assertIn(f"{fragment}\ncut here: the rest was not saved\n"
                          "2. python3 -m unittest -q · exit 0", pack)
            self.assertIn("cut here: 81 more lines", pack)

            with box.db:
                box.db.execute("UPDATE turn_events SET payload=json_remove(payload, '$.output_cut') "
                               "WHERE turn_id=? AND kind='tool_end'", (log.turn_id,))
            self.assertNotIn("cut here: the rest was not saved", preview(box, ws))

    def test_reviewer_gets_bounded_scratch_instructions(self):
        with Sandbox() as box:
            ws, _ = plain(box, "bookquiet")
            self.assertIn(
                "Look only. Do not change any file of the project. You may read files and run commands; anything "
                "you need to write goes in a NEW folder that you make with `mktemp -d`; never use or remove "
                "a folder with a fixed name; keep it small (no copies of data, no run that writes without end: "
                "give every command you start a time limit); remove your folder when you finish.\n"
                "Your job is to find out whether the owner's problem is really gone.", preview(box, ws))

    def test_pack_five_parts_only_book_paths_and_redaction(self):
        with Sandbox(FAKE_BOOK_REVIEW="1") as box:
            fixture(box)
            (box.workspace / "unrelated.txt").write_text("original\n")
            repo(box.workspace, "note.txt", "removed.txt", "unrelated.txt")
            (box.workspace / "unrelated.txt").write_text("EARLIER UNRELATED CHANGE\n")
            (box.workspace / "note.txt").write_text("EARLIER SAME FILE CHANGE\n")
            ws, _ = plain(box)
            (box.workspace / "added.txt").write_text("API_KEY=generated_diff_secret\n")
            (box.workspace / "note.txt").write_text("API_KEY=generated_tracked_secret\n")
            pack = preview(box, ws)
            self.assertEqual(sorted(pack.index(h) for h in HEADINGS), [pack.index(h) for h in HEADINGS])
            self.assertIn("Generated reply [fake:book]", pack)
            self.assertIn(REPLY, pack)
            self.assertIn("diff --git a/note.txt b/note.txt", pack)
            self.assertIn("diff --git a/removed.txt b/removed.txt", pack)
            self.assertIn("Untracked content", pack)
            self.assertIn("earlier uncommitted changes", pack)
            self.assertNotIn("unrelated.txt", pack)
            self.assertIn("exit 0", pack)
            self.assertIn("exit 7", pack)
            self.assertLess(pack.index("exit 0"), pack.index("exit 7"))
            self.assertIn("last failure line", pack)
            for secret in ("generated_book_secret", "generated_output_secret", "generated_diff_secret",
                           "generated_tracked_secret"):
                self.assertNotIn(secret, pack)
            self.assertIn("[redacted: secret]", pack)
            self.assertIn("Look only. Do not change any file of the project.", pack)
            self.assertIn("The verdict is about the owner's points only", pack)
            self.assertEqual([line for line in pack.splitlines() if line.startswith("verdict: ")],
                             [f"verdict: {v}" for v in VERDICTS])

    def test_no_repository_current_contents_and_no_exit_code(self):
        with Sandbox() as box:
            fixture(box)
            ws, output = plain(box, agent="claude")
            self.assertIn("files changed", output)
            pack = preview(box, ws)
            self.assertIn("added.txt", pack)
            self.assertIn(hashlib.sha256(b"new").hexdigest(), pack)
            self.assertIn("no exit code reported", pack)
            self.assertIn(" · ok (no exit code reported)", pack)
            self.assertIn(" · failed (no exit code reported)", pack)
            self.assertIn("added.txt\nUntracked content:\nnew", pack)
            self.assertIn(f"changed note.txt · SHA-256 {hashlib.sha256(b'changed').hexdigest()}\n"
                          "no earlier copy to compare with", pack)
            self.assertNotIn("diff --git", pack)
            (box.workspace / "added.txt").write_bytes(b"\0binary")
            self.assertIn("Untracked file content is binary.", preview(box, ws))
            with (box.workspace / "added.txt").open("wb") as file:
                file.truncate((50 << 20) + 1)
            self.assertIn("Untracked file content unavailable above 50 MiB.", preview(box, ws))

    def test_scoped_book_repeats_scope_note_and_uses_each_project(self):
        with Sandbox() as box:
            large_folder(box.workspace)
            places(box.workspace)
            ws, _ = plain(box, "bookplaces")
            saved = book(box)
            self.assertEqual(saved["method"], "where-the-reply-worked")
            pack = preview(box, ws)
            self.assertIn(saved["notes"][0], pack)
            self.assertIn("diff --git a/edit.txt b/edit.txt", pack)
            self.assertIn("diff --git a/shell.txt b/shell.txt", pack)
            self.assertIn("written plain project/literal.txt · SHA-256", pack)
            self.assertRegex(pack, r"written plain project/literal.txt · SHA-256 [a-f0-9]+\n"
                                   r"no earlier copy to compare with")

    def test_bounds_and_cut_marks_in_every_variable_part(self):
        with Sandbox(FAKE_BOOK_REVIEW="1") as box:
            fixture(box)
            repo(box.workspace, "note.txt", "removed.txt")
            ws, _ = plain(box)
            turn = ws.turn_id
            (box.workspace / "added.txt").write_text("new file line\n" * 90_000)
            payloads = dict(history.turn_events(box.db, turn))
            payloads["user"]["text"] = "owner line\n" * 20_000
            payloads["text"]["text"] = "old claim line\n" * 20_000 + "last claim line"
            commands = payloads["chat_evidence"]["commands"]
            commands[0].update(check=True, ended_before_change=True)
            commands.extend([commands[0]] * 1000)
            with box.db:
                for kind in ("user", "text", "chat_evidence"):
                    box.db.execute("UPDATE turn_events SET payload=? WHERE turn_id=? AND kind=?",
                                   (json.dumps(payloads[kind]), turn, kind))
                box.db.execute("UPDATE turn_events SET payload=json_set(payload, '$.output', ?) "
                               "WHERE turn_id=? AND kind='tool_end' AND json_extract(payload, '$.exit_code')=7",
                               ("early output\n" * 200 + "last failure line", turn))
            pack = preview(box, ws)
            self.assertLess(len(pack), 60_000)
            for first, last in zip(HEADINGS, HEADINGS[1:]):
                if first == "Review instructions":  # fixed words, never cut
                    continue
                section = pack[pack.index(first):pack.index(last)]
                self.assertRegex(section, r"cut here: [1-9][0-9]* more lines")
            claim = pack.split(CLAIM + "\n", 1)[1]
            self.assertTrue(claim.startswith("cut here:"))
            self.assertIn("last claim line", claim)
            self.assertIn("names a test runner · ended before the last change xframe saw", pack)
            self.assertIn("last failure line", pack)

            with box.db:
                box.db.execute("UPDATE turn_events SET payload=json_set(payload, '$.text', ?) "
                               "WHERE turn_id=? AND kind='text' AND json_extract(payload, '$.partial') IS NOT TRUE",
                               ("first claim words " + "x" * 20_000 + " last claim words", turn))
            claim = preview(box, ws).split(CLAIM + "\n", 1)[1].split("\n\n", 1)[0]
            self.assertRegex(claim, r"cut here: [1-9][0-9]* more characters")
            self.assertTrue(claim.endswith(" last claim words"))
            self.assertNotIn("first claim words", claim)

    def test_send_rebuilds_preview_and_relay_is_not_in_owners_words(self):
        with Sandbox() as box:
            fixture(box)
            repo(box.workspace, "note.txt", "removed.txt")
            sessions.initialize(box.db)
            sessions.set_setting(box.db, "simple", "on")

            async def scenario(pilot, app):
                await to(pilot, app, "claude")
                await say(pilot, app, "First Claude claim [fake:bookquiet]")
                reply = "Old attachment line\n" * 150 + "Last attachment line."
                with box.db:
                    box.db.execute("UPDATE turn_events SET payload=json_set(payload, '$.text', ?) "
                                   "WHERE turn_id=? AND kind='text'", (reply, app.ws.turn_id))
                await to(pilot, app, "codex")
                await pilot.press("ctrl+r")
                self.assertIsNotNone(app.attachment)
                await send(pilot, app, OWNER + " [fake:book]")
                await settle(pilot, app, 2)
                await send(pilot, app, "/review show")
                shown = [w.text.plain for w in app.query(Line) if w.text.plain.startswith(HEADINGS[0])]
                self.assertTrue(shown, "No review pack was shown")
                self.assertEqual(shown[-1].split("\n\n", 1)[0], f"{HEADINGS[0]}\n{OWNER} [fake:book]\n"
                                 "(sent with the reply of Claude Code attached)")
                attached_text = shown[-1].split("Attached to the owner's message (an agent's account, not evidence)\n",
                                                1)[1].split("\n\nReview instructions", 1)[0]
                self.assertRegex(attached_text, r"^cut here: [1-9][0-9]* more lines\n")
                self.assertTrue(attached_text.endswith("Last attachment line."))
                self.assertLessEqual(len(attached_text), 2000)
                (box.workspace / "note.txt").write_text("Changed after the preview.\n")
                app.composer.set_value("Attach another reply")
                await pilot.press("ctrl+r")
                attached = app.attachment["id"]
                count = len(box.turn_calls())
                await send(pilot, app, "/review")
                await settle(pilot, app, 3)
                self.assertEqual(len(box.turn_calls()), count + 1)
                self.assertEqual(box.turn_calls()[-1]["agent"], "claude")
                delivered = box.turn_calls()[-1]["argv"][-1]
                self.assertIn("+Changed after the preview.", delivered)
                self.assertNotEqual(shown[-1], delivered)
                self.assertEqual(app.attachment["id"], attached)
                await send(pilot, app, "")
                await settle(pilot, app, 4)
                await send(pilot, app, "/review show")
                self.assertTrue(any(w.text.plain.startswith("Owner's message\n"
                                                          "(sent with the reply of Claude Code attached)\n")
                                    for w in app.query(Line)))
            run(box, scenario)

    def test_review_skips_attachment_text_when_the_identity_matches_or_was_not_saved(self):
        with Sandbox() as box:
            ws, _ = plain(box, "bookquiet")
            for attached_id in (ws.turn_id, None):
                with self.subTest(attached_id=attached_id), box.db:
                    message = {"text": "Try this\n\n[Reply from Claude Code:]\nGenerated reply text.",
                               "shown": "Try this", "relay": "Claude Code"}
                    if attached_id is not None:
                        message["relay_turn"] = attached_id
                    box.db.execute("UPDATE turn_events SET payload=? WHERE turn_id=? AND kind='user'",
                                   (json.dumps(message), ws.turn_id))
                    pack = preview(box, ws)
                    self.assertIn("Try this\n(sent with the reply of Claude Code attached)", pack)
                    self.assertNotIn("Attached to the owner's message", pack)
                    self.assertNotIn("Generated reply text.", pack)

    def test_verdict_from_first_five_nonempty_lines_in_line_mode(self):
        cases = [(f"\n  VeRdiCt: {v.upper()}  ", v) for v in VERDICTS]
        cases += [("No verdict here.\nverdict: accepted", "accepted"),
                  ("verdict: accepted.", "accepted"),
                  ("**verdict: accepted**", "accepted"),
                  ("verdict: almost there", "verdict not understood: almost there")]
        for first, result in cases:
            with self.subTest(first=first), Sandbox(FAKE_REVIEW_FIRST=first) as box:
                fixture(box)
                ws = plain_source(box, OWNER + " [fake:book]")
                plain_partner(box, ws)
                out = line_mode(box, f"/resume {ws.session}", "/review show", "/review claude", "/evidence 2")
                self.assertIn(SENT, out)
                self.assertIn(HEADINGS[0], out)
                self.assertIn("reviewed by Claude Code: " + result + NO_COMMAND, out)
                self.assertGreaterEqual(out.count("reviewed by Claude Code: " + result + NO_COMMAND), 2)
                self.assertNotIn("verified", out)
                if result in VERDICTS:
                    totals = metrics.report(box.db, box.workspace)["folder"]["today"]
                    self.assertEqual(totals[result.replace(" ", "_")], 1)
                source, reviewer = box.db.execute("SELECT * FROM turns ORDER BY id").fetchall()
                self.assertEqual(source["conversation"], reviewer["conversation"])
                self.assertNotEqual(source["native_id"], reviewer["native_id"])

    def test_both_verdict_lines_evidence_copy_and_reopen(self):
        with Sandbox(FAKE_REVIEW_FIRST="verdict: needs revision", FAKE_REVIEW_COMMAND="cat note.txt") as box:
            fixture(box)
            verdict = "reviewed by Claude Code: needs revision"

            async def scenario(pilot, app):
                await to(pilot, app, "codex")
                await send(pilot, app, OWNER + " [fake:book]")
                await settle(pilot, app, 1)
                source = app.pane.ws.turn_id
                await send(pilot, app, "/review")
                self.assertIn(SENT, plain_screen(app))
                await settle(pilot, app, 2)
                self.assertEqual(app.current, "codex")
                self.assertEqual(plain_screen(app).count(verdict), 2)
                await app.show_reply_evidence(source)
                await pilot.pause(.25)
                self.assertIn(verdict, plain_screen(app))
                await app.resume_conversation(app.thread.id)
                await pilot.pause(.4)
                screen = plain_screen(app)
                self.assertEqual(screen.count(verdict), 2)
                self.assertNotIn(HEADINGS[0], screen)
                widgets = [line.query_one(".main", Static) for line in app.query(Line) if line.text.plain == verdict]
                app.screen.selections = dict.fromkeys(widgets, SELECT_ALL)
                self.assertEqual(app.selected_text().splitlines(), [verdict, verdict])
                self.assertTrue(book(box)["look_only"])
                self.assertEqual(len(book(box)["commands"]), 1)
                saved = scrollback.render(box.db, [p.ws.session for p in app.panes.values() if p.ws.session], 0, False)
                self.assertEqual(saved.count(verdict), 2)
                self.assertNotIn(HEADINGS[0], saved)
            run(box, scenario, size=(146, 44))

    def test_reviewer_change_has_look_only_book_and_own_line(self):
        with Sandbox(FAKE_REVIEW_WRITE="1", FAKE_REVIEW_FIRST="verdict: incorrect conclusion") as box:
            fixture(box)
            ws = plain_source(box, "Implement the notes. [fake:book]")
            plain_partner(box, ws)
            output = line_mode(box, f"/resume {ws.session}", "/review claude")
            self.assertIn("1 file changed during the review, which was look-only", output)
            self.assertIn("reviewed by Claude Code: incorrect conclusion" + NO_COMMAND, output)
            self.assertTrue(book(box)["look_only"])
            self.assertEqual([f["path"] for f in book(box)["files"]], ["reviewer.txt"])
            with box.db:
                box.db.execute("UPDATE turn_events SET payload=json_set(payload, '$.text', ?) "
                               "WHERE kind='chat_evidence' AND turn_id=(SELECT max(id) FROM turns)",
                               ("the reviewer changed 1 file although asked to look only",))
            evidence = line_mode(box, f"/resume {ws.session}", "/evidence 1")
            self.assertIn("1 file changed during the review, which was look-only", evidence)
            self.assertNotIn("the reviewer changed", evidence)

    def test_no_reply_no_second_entry_and_same_entry(self):
        with Sandbox() as box:
            async def scenario(pilot, app):
                await to(pilot, app, "codex")
                await send(pilot, app, "/review")
                self.assertIn("No finished reply to review.", plain_screen(app))
                await say(pilot, app, "Some owner work. [fake:bookquiet]")
                await send(pilot, app, "/review codex")
                self.assertIn("Choose a different agent session to review this reply.", plain_screen(app))
                await to(pilot, app, "claude")
                await send(pilot, app, "/close")
                await send(pilot, app, "/review")
                self.assertIn("No second agent is open for review.", plain_screen(app))
                self.assertEqual(len(box.turn_calls()), 1)
            run(box, scenario)

    def test_esc_stops_the_reviewer_without_putting_the_pack_in_the_input(self):
        with Sandbox(FAKE_REVIEW_COMMAND="sleep 3") as box:
            fixture(box)

            async def scenario(pilot, app):
                await to(pilot, app, "codex")
                await say(pilot, app, OWNER + " [fake:book]")
                await send(pilot, app, "/review")
                self.assertIn(SENT, plain_screen(app))
                await until(pilot, lambda: app.panes["claude"].ws.turn is not None)
                await pilot.press("escape")
                await settle(pilot, app, 2)
                self.assertFalse(app.composer.text)
                self.assertFalse(box.db.execute("SELECT 1 FROM turn_events WHERE kind='chat_review'").fetchone())
            run(box, scenario)

    def test_busy_reviewer_and_still_replying_source_send_nothing(self):
        with Sandbox() as box:
            gate = box.dir / "gate"
            os.environ["FAKE_GATE"] = str(gate)

            async def scenario(pilot, app):
                await to(pilot, app, "codex")
                await say(pilot, app, "Finished owner work. [fake:bookquiet]")
                await to(pilot, app, "claude")
                await send(pilot, app, "Other work. [fake:gate]")
                await until(pilot, lambda: app.panes["claude"].ws.turn is not None)
                await to(pilot, app, "codex")
                await send(pilot, app, "/review")
                self.assertIn("Claude Code is busy. No review was sent.", plain_screen(app))
                await send(pilot, app, "More owner work. [fake:gate]")
                await until(pilot, lambda: app.panes["codex"].ws.turn is not None)
                await send(pilot, app, "/review")
                self.assertIn("Codex is still replying.", plain_screen(app))
                self.assertEqual(len(box.turn_calls()), 3)
                gate.touch()
                await settle(pilot, app, 3)
            run(box, scenario, size=(146, 44))

    def test_partner_precedence_named_override_and_unsure_picker(self):
        with Sandbox(RELAY_TEST_KEY="stand-in-only") as box:
            ids = generated_profiles(box, enable=True)

            async def scenario(pilot, app):
                await send(pilot, app, "/provider-mythos")
                await say(pilot, app, "Mythos owner message [fake:bookquiet]")
                await send(pilot, app, "/claude")
                await say(pilot, app, "Claude owner message [fake:bookquiet]")
                await send(pilot, app, "/provider-mythos")
                await send(pilot, app, "/codex")
                await say(pilot, app, "Work to review [fake:bookquiet]")
                await send(pilot, app, "/review")
                self.assertIn("/review → mythos", plain_screen(app))
                await settle(pilot, app, 4)
                await send(pilot, app, "/review claude")
                self.assertIn("/review → Claude Code", plain_screen(app))
                await settle(pilot, app, 5)
                await say(pilot, app, "Fresh assignment for the saved partner [fake:bookquiet]")
                app.previous_entry = None
                await send(pilot, app, "/review")
                self.assertIn("/review → Claude Code", plain_screen(app))
                await settle(pilot, app, 7)
                # Reopen with neither candidate having a saved owner message.
                with box.db:
                    box.db.execute("UPDATE turn_events SET payload=json_set(payload, '$.plan', 1) "
                                   "WHERE kind='user' AND turn_id IN "
                                   "(SELECT id FROM turns WHERE agent IN ('claude', ?)) "
                                   "AND json_extract(payload, '$.review_turn') IS NULL", (ids["mythos"],))
                await app.resume_conversation(app.thread.id)
                await to(pilot, app, "codex")
                app.previous_entry = None
                await send(pilot, app, "/review")
                self.assertTrue(app.chooser.is_open)
                self.assertIn("Choose a reviewer for Codex's reply", app.chooser.picker.title)
                self.assertEqual({choice.cells[0][0] for choice in app.chooser.picker.choices},
                                 {"Claude Code", "mythos"})
                await pilot.press("enter")
                await settle(pilot, app, 8)
            run(box, scenario, size=(146, 44))

    def test_review_uses_the_focused_entry_and_refuses_while_it_replies(self):
        with Sandbox() as box:
            gate = box.dir / "gate"
            os.environ["FAKE_GATE"] = str(gate)

            async def scenario(pilot, app):
                await to(pilot, app, "claude")
                await say(pilot, app, "Claude's owner words [fake:bookquiet]")
                claude = app.pane.ws.session
                await to(pilot, app, "codex")
                await say(pilot, app, "Newer Codex owner words [fake:bookquiet]")
                await to(pilot, app, "claude")
                await send(pilot, app, "Waiting for Claude [fake:gate]")
                await until(pilot, lambda: app.pane.ws.turn is not None)
                await send(pilot, app, "/review codex")
                await until(pilot, lambda: "Claude Code is still replying." in plain_screen(app)
                            or "Choose a different agent session" in plain_screen(app))
                self.assertIn("Claude Code is still replying.", plain_screen(app))
                self.assertEqual(len(box.turn_calls()), 3)
                gate.touch()
                await settle(pilot, app, 3)
                await send(pilot, app, "/review codex")
                await settle(pilot, app, 4)
                self.assertIn("Owner's message\nWaiting for Claude [fake:gate]", box.turn_calls()[-1]["argv"][-1])
                self.assertIn("/review → Codex: Claude Code's reply", plain_screen(app))
                await to(pilot, app, "codex")
                await say(pilot, app, "Even newer Codex words [fake:bookquiet]")
                return claude

            selected = run(box, scenario, size=(146, 44))
            self.assertTrue(pack_in(line_mode(box, f"/resume {selected}", "/review show"))
                            .startswith("Owner's message\nWaiting for Claude [fake:gate]"))

    def test_exact_paths_keep_control_characters_and_spaces(self):
        with Sandbox() as box:
            name = "neighb\x01or  [1].txt "
            other = "neighbor  [1].txt "
            (box.workspace / name).write_text("original exact\n")
            (box.workspace / other).write_text("original other\n")
            repo(box.workspace, name, other)
            (box.workspace / other).write_text("unrelated dirty file\n")
            ws = write_during_reply(box, name, "exact change\n")
            pack = preview(box, ws)
            self.assertIn("changed neighb\\x01or  [1].txt  · SHA-256", pack)
            self.assertIn("+exact change", pack)
            self.assertNotIn("unrelated dirty file", pack)
            with box.db:
                box.db.execute("UPDATE turn_events SET payload=json_remove(payload, '$.exact_paths', '$.files[0].path_key') "
                               "WHERE turn_id=? AND kind='chat_evidence'", (ws.turn_id,))
            old_pack = preview(box, ws)
            self.assertIn("File details unavailable.", old_pack)
            self.assertNotIn("unrelated dirty file", old_pack)

    def test_overlap_marks_both_books_and_keeps_ordinary_reviewer_evidence(self):
        with Sandbox(FAKE_REVIEW_COMMAND="while [ ! -e finish-review ]; do sleep .02; done") as box:
            fixture(box)

            async def scenario(pilot, app):
                await to(pilot, app, "codex")
                await say(pilot, app, "Original Codex reply [fake:bookquiet]")
                await send(pilot, app, "/review claude")
                await until(pilot, lambda: len(box.turn_calls()) == 2)
                await send(pilot, app, "Codex writes files [fake:book]")
                await until(pilot, lambda: app.turns_finished == 2)
                (box.workspace / "finish-review").touch()
                await settle(pilot, app, 3)
                reviewer = book(box, 2)
                self.assertIn(OVERLAP, reviewer["notes"])
                self.assertIn(OVERLAP, book(box, 3)["notes"])
                changed = sum(row["kind"] != "reported" for row in reviewer["files"])
                self.assertGreater(changed, 1)
                warning = f"{changed} files changed during the review, which was look-only"
                self.assertTrue(reviewer["text"].startswith(warning))
                self.assertIn(warning, plain_screen(app))
                await app.show_reply_evidence(2)
                await until(pilot, lambda: OVERLAP in plain_screen(app))
                await send(pilot, app, "/review show")
                await until(pilot, lambda: any(w.text.plain.startswith(HEADINGS[0]) and OVERLAP in w.text.plain
                                               for w in app.query(Line)))
                self.assertNotIn("the reviewer changed", plain_screen(app))

            run(box, scenario, size=(146, 44))

    def test_large_tracked_text_gets_a_text_excerpt_and_cut(self):
        with Sandbox() as box:
            repo(box.workspace, "note.txt")
            os.environ["FAKE_BOOK_LITERAL"] = json.dumps([
                ("yes 'generated text with a long line for the diff' | head -n 30000 > note.txt", str(box.workspace)),
            ])
            ws, _ = plain(box, "bookliteral")
            pack = preview(box, ws)
            self.assertIn("+generated text with a long line for the diff", pack)
            self.assertIn("cut here:", pack)
            self.assertNotIn("Binary files", pack)

    def test_file_part_reports_present_state_and_contents(self):
        with Sandbox() as box:
            fixture(box)
            repo(box.workspace, "note.txt")
            ws, _ = plain(box)
            (box.workspace / "added.txt").unlink()
            (box.workspace / "removed.txt").write_text("recreated file contents\n")
            (box.workspace / "note.txt").write_text("present tracked contents\n")
            pack = preview(box, ws)
            self.assertIn("added.txt\nno longer there", pack)
            self.assertIn("removed.txt\nthere again now\nUntracked content:\nrecreated file contents", pack)
            self.assertIn("note.txt\nchanged again since the reply\ndiff --git", pack)
            self.assertIn("+present tracked contents", pack)

    def test_plain_review_refuses_a_closed_reviewer(self):
        with Sandbox() as box:
            ws = plain_source(box, "Codex owner words [fake:bookquiet]")
            partner = plain_partner(box, ws)
            sessions.set_setting(box.db, f"closed:{partner}", "1")
            output = line_mode(box, f"/resume {ws.session}", "/review claude")
            self.assertIn("No open agent named claude.", output)
            self.assertEqual(len(box.turn_calls()), 1)

    def test_file_part_starts_with_what_xframe_read_as_look_only(self):
        with Sandbox() as box:
            fixture(box)
            repo(box.workspace, "note.txt", "removed.txt")
            ws = plain_source(box, "Look at the notes. Do not change any files [fake:book]")
            self.assertTrue(book(box)["look_only"])
            self.assertIn("Files xframe saw\nxframe read the owner's message as a request to look only. "
                          "3 files changed during the reply.\n", preview(box, ws))

    def test_old_readers_open_same_generated_chat(self):
        with Sandbox() as box:
            fixture(box)
            ws = plain_source(box, OWNER + " [fake:book]")
            plain_partner(box, ws)
            output = line_mode(box, f"/resume {ws.session}", "/review claude")
            self.assertIn(SENT, output)
            review = box.db.execute("SELECT turn_id, payload FROM turn_events WHERE kind='chat_review'").fetchone()
            self.assertIsNotNone(review)
            data = json.loads(review["payload"])
            source_id, reviewer_id = (row[0] for row in box.db.execute("SELECT id FROM turns ORDER BY id"))
            self.assertEqual(review["turn_id"], source_id)
            self.assertEqual(data["reviewer_turn"], reviewer_id)
            self.assertEqual(data["agent"], "claude")
            self.assertTrue(data["model"])
            self.assertEqual(data["verdict"], "accepted")
            self.assertGreater(data["time"], 0)
            for revision in ("8f3e32e", START):
                with self.subTest(revision=revision):
                    old = box.dir / revision
                    old.mkdir()
                    archive = subprocess.check_output(["git", "archive", revision], cwd=ROOT)
                    subprocess.run(["tar", "-xf", "-"], input=archive, cwd=old, check=True)
                    child = subprocess.run([sys.executable, "-c", """
import sys
from pathlib import Path
from cli import open_workspace_db
from history import load_conversation
from scrollback import render
from ui.app import render_turn
from ui.items import UserMessage
from ui.theme import Glyphs

db, error = open_workspace_db(Path(sys.argv[1]))
assert db is not None, error
conversation, = db.execute('SELECT DISTINCT conversation FROM turns').fetchone()
(source, reviewer), _ = load_conversation(db, conversation)
assert any(kind == 'chat_review' for kind, data in source[1])
for row, logged in (source, reviewer):
    items = render_turn(Glyphs(True), row, logged)
    assert len([item for item in items if isinstance(item, UserMessage)]) == 1
    assert all('reviewed by' not in getattr(getattr(item, 'text', None), 'plain', '') for item in items)
print(render(db, [source[0]['native_id'], reviewer[0]['native_id']], 0, False))
db.close()
""", str(box.db_path)], cwd=old, capture_output=True, text=True)
                    self.assertEqual(child.returncode, 0, child.stderr)
                    self.assertIn(REPLY, child.stdout)
                    self.assertIn(SENT, child.stdout)
                    self.assertIn("I read the saved changes.", child.stdout)
                    self.assertNotIn("reviewed by", child.stdout)
                    self.assertNotIn(HEADINGS[0], child.stdout)
