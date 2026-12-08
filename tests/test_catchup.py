"""Catch-up previews with generated chats and stand-in agents."""
import asyncio
import hashlib
import io
import json
import os
import shlex
import unittest
from contextlib import redirect_stdout
from pathlib import Path
import sys
from threading import Event
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
sys.path.insert(0, str(Path(__file__).resolve().parent))

import history
import catchup
import linemode
import sessions
from agents.base import Text
from helpers import Sandbox
from test_app import until
from test_chat_evidence import REPLY, book, fixture, large_folder, places, plain, repo
from test_review import generated_failure_output, line_mode, pack_in, plain_partner, plain_source
from test_step16 import run, send, settle, to
from ui.app import Outgoing
from ui.items import Line
from workspace import Recorder, Workspace

INTRO = ("xframe catch-up: what happened in this chat that xframe has not sent you. Built by xframe from its "
         "own records. The other agent's own words are marked as its account.")
ENDING = "Read this catch-up and answer in two or three lines about what you understood. Change nothing."
HEADINGS = ("Seen · Turns you missed", "Owner · The owner's messages", "Seen · Files xframe saw change", "Seen · Commands xframe saw",
            "Interpretation · Reviews", "Claim · The other agent's last answer (its account, not evidence)")
NOTHING = "Nothing to catch up: xframe has sent Codex every finished turn of this chat."
OVERLAP = "Another agent was also working during this reply; some of these changes may be its."


def talk(ws, text):
    with redirect_stdout(io.StringIO()):
        asyncio.run(linemode.turn(ws, text))
    return ws.turn_id


def add_entry(box, ws, agent, *, model=None):
    sid = sessions.create_session(box.db, agent, str(box.workspace), "Generated entry", conversation=ws.thread.id)
    if model is not None:
        sessions.set_entry(box.db, sid, model=model)
    entry = Workspace(box.db, box.workspace)
    entry.resume(sid)
    return entry


def show(box, focus):
    output = line_mode(box, f"/resume {focus.session}", "/catchup show")
    start = output.find(INTRO + "\n")
    if start < 0:
        raise AssertionError(f"No catch-up pack was shown: {output.splitlines()[-1]}")
    return output[start:].rstrip()


def part(pack, heading):
    body = pack.split("\n\n" + heading + "\n", 1)[1]
    for other in HEADINGS:
        body = body.split("\n\n" + other + "\n", 1)[0]
    return body


def payload(box, turn, kind, key, value):
    with box.db:
        box.db.execute("UPDATE turn_events SET payload=json_set(payload, ?, json(?)) "
                       "WHERE turn_id=? AND kind=?", ("$." + key, json.dumps(value), turn, kind))


def literal(box, ws, *commands):
    os.environ["FAKE_BOOK_LITERAL"] = json.dumps([(command, str(box.workspace)) for command in commands])
    return talk(ws, "Work on the generated files. [fake:bookliteral]")


class Catchup(unittest.TestCase):
    def test_omits_private_key_file_and_keeps_diff_for_committed_file(self):
        with Sandbox() as box:
            (box.workspace / "key.txt").write_text(
                "-----BEGIN PRIVATE KEY-----\nPRIVATE_FIXTURE_BODY\n-----END PRIVATE KEY-----\n")
            repo(box.workspace, "note.txt", "key.txt")
            codex = plain_source(box, "An earlier reply [fake:bookquiet]")
            focus = add_entry(box, codex, "claude")
            literal(box, codex, "printf 'key was replaced\n' > key.txt; "
                    "printf 'committed edit\n' > note.txt; "
                    "git -c user.name=Fixture -c user.email=fixture@example.test commit -qm edit -- key.txt note.txt")
            files = part(show(box, focus), HEADINGS[2])
            with self.subTest(file="key.txt"):
                self.assertIn("key.txt\ncontent not shown: the file holds a private key", files)
                self.assertNotIn("PRIVATE_FIXTURE_BODY", files)
                self.assertNotIn("key was replaced", files)
            with self.subTest(file="note.txt"):
                self.assertIn("note.txt\nThis file was committed during or after the reply;", files)
                self.assertIn("+committed edit", files)

    def test_latest_missed_turn_without_final_text_keeps_its_files_and_commands(self):
        with Sandbox() as box:
            codex = plain_source(box, "An earlier reply [fake:bookquiet]")
            focus = add_entry(box, codex, "claude")
            turn = literal(box, codex, "printf 'latest turn file\n' > latest.txt")
            with box.db:
                box.db.execute("DELETE FROM turn_events WHERE turn_id=? AND kind='text'", (turn,))
            pack = show(box, focus)
            self.assertIn("latest turn file", part(pack, HEADINGS[2]))
            self.assertIn("> latest.txt", part(pack, HEADINGS[3]))
            self.assertEqual(part(pack, HEADINGS[-1]), "The agent gave no final answer.\n\n" + ENDING)

    def test_long_command_keeps_both_ends_in_catchup(self):
        with Sandbox() as box:
            codex = plain_source(box, "An earlier reply [fake:bookquiet]")
            literal(box, codex, "printf '%s' '" + "g" * 4200 + "'; printf fixture-end-marker")
            focus = add_entry(box, codex, "claude")
            commands = part(show(box, focus), HEADINGS[3])
            self.assertRegex(commands, r"(?m)^cut here: [1-9][0-9]* more characters$")
            self.assertTrue(commands.startswith("1. printf"))
            self.assertIn("printf fixture-end-marker · ", commands)
            self.assertNotIn("…", commands)

    def test_masks_commands_and_failure_output_before_cuts(self):
        with Sandbox() as box:
            codex = plain_source(box, "First generated turn [fake:bookquiet]")
            key = "sk-proj-FIXTUREMARKER234567890123456789"
            command = "printf '%s' " + "A" * 372 + " " + key
            with generated_failure_output():
                literal(box, codex, command, "exit 7")
            focus = add_entry(box, codex, "claude")
            commands = part(show(box, focus), HEADINGS[3])
            evidence = line_mode(box, f"/resume {codex.session}", "/evidence")
            for text in (commands, evidence):
                self.assertNotIn("sk-proj-FIXTUR", text)
                self.assertIn("[redacted: api key]", text)
                self.assertNotIn("output-password", text)
            self.assertIn("[redacted: password]", commands)

    def test_masks_saved_answer_and_evidence_picker_prompt_before_cuts(self):
        with Sandbox() as box:
            codex = plain_source(box, "First generated turn [fake:bookquiet]")
            url = "https://generated:fixture-password@example.test/"
            log = history.TurnLog(box.db, codex.session, "codex")
            recorder = Recorder(log)
            recorder.TEXT_LIMIT = 50
            recorder.add(Text("The generated answer " + url))
            log.finish(0, "completed")
            focus = add_entry(box, codex, "claude")
            answer = part(show(box, focus), HEADINGS[-1])
            self.assertNotIn("fixture-", answer)
            stored = history.final_answer(box.db, log.turn_id)
            self.assertNotIn("fixture-", stored["text"])
            self.assertIn("The saved answer ended at xframe's history limit.", answer)
            payload(box, codex.turn_id, "user", "text", "A" * 54 + " " + url)
            earlier = line_mode(box, f"/resume {codex.session}", "/evidence earlier")
            self.assertNotIn("https://generated:fixtu", earlier)
            self.assertIn("https://generated:[reda", earlier)

    def test_commands_keep_spaces_and_line_breaks_in_catchup_and_evidence(self):
        with Sandbox() as box:
            codex = plain_source(box, "First generated turn [fake:bookquiet]")
            command = "printf x > 'two  spaces.txt'\nprintf y"
            literal(box, codex, command)
            focus = add_entry(box, codex, "claude")
            expected = "printf x > 'two  spaces.txt'↵printf y"
            self.assertIn(expected, part(show(box, focus), HEADINGS[3]))
            self.assertIn(expected, line_mode(box, f"/resume {codex.session}", "/evidence"))

    def test_commands_from_saved_events_when_the_book_is_missing(self):
        with Sandbox() as box:
            codex = plain_source(box, "First generated turn [fake:bookquiet]")
            with generated_failure_output():
                literal(box, codex, "printf  success >/dev/null", "exit 7")
            focus = add_entry(box, codex, "claude")
            commands = part(show(box, focus), HEADINGS[3])
            self.assertIn("printf  success >/dev/null · exit 0", commands)
            self.assertIn("exit 7 · exit 7", commands)
            self.assertIn("Saved failure output:", commands)
            with box.db:
                box.db.execute("DELETE FROM turn_events WHERE kind='chat_evidence'")
            preview = show(box, focus)
            self.assertIn("of the missed turns have no record of changes.", part(preview, HEADINGS[2]))
            self.assertEqual(part(preview, HEADINGS[3]), commands)
            with box.db:
                box.db.execute("DELETE FROM turn_events WHERE kind IN ('tool_start', 'tool_end')")
            self.assertEqual(part(show(box, focus), HEADINGS[3]), "No saved command evidence for these turns.")

    def test_plain_switch_uses_the_selected_entry_in_the_resumed_chat(self):
        with Sandbox() as box:
            codex = plain_source(box, "First generated Codex turn [fake:bookquiet]")
            claude = add_entry(box, codex, "claude")
            talk(claude, "Generated Claude source for review [fake:bookquiet]")
            talk(codex, "Later generated Codex turn [fake:bookquiet]")
            output = line_mode(box, f"/resume {codex.session}", "/claude", "/catchup show", "/review show")
            self.assertIn("Later generated Codex turn", output)
            self.assertIn("Generated Claude source for review", pack_in(output))
            fresh = line_mode(box, "/catchup show", "/review show")
            self.assertEqual(fresh.splitlines()[-2:], ["No chat is open for Claude Code."] * 2)
            sent = line_mode(box, f"/resume {codex.session}", "/claude", "/review codex")
            self.assertIn("/review → Codex: Claude Code's reply", sent)

    def test_duplicate_entry_names_follow_first_appearance(self):
        with Sandbox() as box:
            focus = plain_source(box, "First generated turn [fake:bookquiet]")
            first = add_entry(box, focus, "claude", model="claude-sonnet-5-5")
            second = add_entry(box, focus, "claude", model="claude-sonnet-5-5")
            talk(second, "First Claude words [fake:bookquiet]")
            talk(first, "Second Claude words [fake:bookquiet]")
            talk(second, "More first Claude words [fake:bookquiet]")
            pack = show(box, focus)
            label = "Claude Code sonnet 5.5"
            self.assertEqual(part(pack, HEADINGS[0]).splitlines(),
                             [f"{label} ({n}): finished" for n in (1, 2, 1)])
            owner = part(pack, HEADINGS[1])
            self.assertIn(f"To {label} (1):\nFirst Claude words", owner)
            self.assertIn(f"To {label} (2):\nSecond Claude words", owner)

    def test_folder_scope_note_combines_places_from_missed_turns(self):
        with Sandbox() as box:
            codex = plain_source(box, "First named folders [fake:bookquiet]")
            first = codex.turn_id
            second = talk(codex, "Second named folders [fake:bookquiet]")
            for turn, folders in ((first, ("a", ".")), (second, ("b", "a"))):
                payload(box, turn, "chat_evidence", "method", "where-the-reply-worked")
                payload(box, turn, "chat_evidence", "cutoff", "size")
                payload(box, turn, "chat_evidence", "projects", [{"path": name} for name in folders])
                payload(box, turn, "chat_evidence", "notes", [
                    "The folder is too large to compare whole. xframe looked only where this reply's tools "
                    "and commands worked and at the chat folder's top level when time allowed ("
                    + ", ".join("top level" if name == "." else name + "/" for name in folders)
                    + "). A change elsewhere, and most removed files, are not seen. "
                    "Files that Git ignores are listed only when a file tool named them."])
            focus = add_entry(box, codex, "claude")
            files = part(show(box, focus), HEADINGS[2])
            self.assertEqual(files.count("The folder is too large to compare whole."), 1)
            self.assertIn("(a/, top level, b/).", files)

    def test_full_screen_accepts_keys_while_preview_is_building(self):
        with Sandbox() as box:
            started, release = Event(), Event()
            load = catchup.load

            def slow(*args, **kwargs):
                started.set()
                release.wait(2)
                return load(*args, **kwargs)

            async def scenario(pilot, app):
                await to(pilot, app, "codex")
                await send(pilot, app, "Generated source [fake:bookquiet]")
                await settle(pilot, app, 1)
                await to(pilot, app, "claude")
                app.composer.set_value("/catchup show")
                await pilot.press("enter")
                try:
                    await until(pilot, started.is_set)
                    await pilot.press("x")
                    self.assertEqual(app.composer.text, "x")
                    self.assertFalse(any(w.text.plain.startswith(INTRO) for w in app.query(Line)))
                finally:
                    release.set()
                await until(pilot, lambda: any(w.text.plain.startswith(INTRO) for w in app.query(Line)))
                self.assertEqual(app.composer.text, "x")

            with patch.object(catchup, "load", side_effect=slow):
                run(box, scenario)

    def test_none_usage_and_line_mode_send_nothing(self):
        with Sandbox() as box:
            codex = plain_source(box, "My first message [fake:bookquiet]")
            calls = box.turn_calls()
            before = len(history.conversation_turns(box.db, codex.thread.id))
            output = line_mode(box, f"/resume {codex.session}", "/catchup show", "/catchup", "/catchup off",
                               "/catchup show twice")
            self.assertEqual(output.splitlines()[-4:], [NOTHING, *["Use /catchup show."] * 3])
            self.assertEqual(box.turn_calls(), calls)
            self.assertEqual(len(history.conversation_turns(box.db, codex.thread.id)), before)

    def test_first_turn_one_then_many_and_third_entry(self):
        with Sandbox() as box:
            codex = plain_source(box, "Codex first [fake:bookquiet]")
            claude = add_entry(box, codex, "claude")
            first = show(box, claude)
            self.assertEqual(part(first, HEADINGS[0]), "Codex: finished")
            self.assertIn("Codex first", part(first, HEADINGS[1]))
            other_codex = add_entry(box, codex, "codex", model="generated-third")
            talk(other_codex, "Third entry's first message [fake:bookquiet]")
            talk(claude, "Claude answered [fake:bookquiet]")
            talk(codex, "Codex latest [fake:bookquiet]")
            talk(other_codex, "Third entry latest [fake:bookquiet]")
            unrelated = Workspace(box.db, box.workspace)
            talk(unrelated, "Different chat [fake:bookquiet]")
            pack = show(box, claude)
            self.assertEqual(part(pack, HEADINGS[0]).splitlines(),
                             ["Codex default: finished", "Codex generated-third: finished"] * 2)
            owner = part(pack, HEADINGS[1])
            self.assertLess(owner.index("Codex first"), owner.index("Third entry's first"))
            self.assertLess(owner.index("Third entry's first"), owner.index("Codex latest"))
            self.assertLess(owner.index("Codex latest"), owner.index("Third entry latest"))
            for absent in ("Claude answered", "Different chat"):
                self.assertNotIn(absent, pack)

    def test_running_stopped_failed_and_overlap(self):
        with Sandbox() as box:
            focus = plain_source(box, "Focus cutoff [fake:bookquiet]")
            writer = add_entry(box, focus, "codex", model="generated-writer")
            failed = talk(writer, "The failing turn [fake:bookfail]")
            self.assertEqual(box.db.execute("SELECT outcome FROM turns WHERE id=?", (failed,)).fetchone()[0],
                             "failed")
            stopped = talk(writer, "The stopped turn [fake:bookquiet]")
            with box.db:
                box.db.execute("UPDATE turns SET outcome='interrupted' WHERE id=?", (stopped,))
                box.db.execute("UPDATE turns SET started=(SELECT started FROM turns WHERE id=?) WHERE id=?",
                               (focus.turn_id, failed))
            talk(focus, "A failed attempt by the focused entry [fake:bookfail]")
            running = history.TurnLog(box.db, writer.session, writer.agent)
            running.event("user", text="The running turn's words")
            # Another window still owns that turn: it holds the session's lock. A turn that no
            # window owns is closed as interrupted when the chat is resumed.
            import fcntl
            with (sessions.database_lock_dir(box.db) / writer.session).open("a") as held:
                fcntl.flock(held, fcntl.LOCK_EX)
                pack = show(box, focus)
            self.assertIn("Codex generated-writer has an unfinished turn; it is not included.", pack)
            self.assertEqual(part(pack, HEADINGS[0]).splitlines(),
                             ["Codex generated-writer: failed", "Codex generated-writer: stopped"])
            self.assertIn("The failing turn", part(pack, HEADINGS[1]))
            self.assertIn("The stopped turn", part(pack, HEADINGS[1]))
            self.assertNotIn("The running turn's words", pack)
            self.assertNotIn("A failed attempt by the focused entry", pack)
            self.assertIn(OVERLAP, pack)

    def test_overlap_requires_saved_end_or_a_turn_running_in_this_window(self):
        with Sandbox() as box:
            fixture(box)
            focus = plain_source(box, "First generated turn [fake:bookquiet]")
            writer = add_entry(box, focus, "claude")
            with box.db:
                abandoned = box.db.execute(
                    "INSERT INTO turns(native_id, agent, started, outcome, conversation) "
                    "SELECT native_id, agent, finished, 'running', conversation FROM turns WHERE id=?",
                    (focus.turn_id,)).lastrowid
            finished = talk(writer, "Work after the crash [fake:book]")
            self.assertNotIn(OVERLAP, book(box, finished)["notes"])

            # Older books could record a warning based on the abandoned turn.
            payload(box, finished, "chat_evidence", "notes", [OVERLAP])
            # The turn stays as it is here: resuming would close a turn that no window owns.
            with patch.object(linemode, "recover_turns"):
                self.assertNotIn(OVERLAP, part(show(box, focus), HEADINGS[2]))
            local = catchup.load(box.db, focus.thread.id, focus.session, focus.name, pending=(abandoned,))
            self.assertTrue(local.overlap)

            with box.db:
                box.db.execute(
                    "UPDATE turns SET finished=(SELECT started FROM turns WHERE id=?), outcome='completed' "
                    "WHERE id=?", (finished, abandoned))
            self.assertNotIn(OVERLAP, part(show(box, focus), HEADINGS[2]))
            with box.db:
                box.db.execute(
                    "UPDATE turns SET finished=(SELECT started FROM turns WHERE id=?)+0.001 WHERE id=?",
                    (finished, abandoned))
            self.assertIn(OVERLAP, part(show(box, focus), HEADINGS[2]))

    def test_owner_words_exclude_attached_reply_review_request_and_style(self):
        with Sandbox() as box:
            codex = plain_source(box, "Owner before the review [fake:bookquiet]")
            plain_partner(box, codex)
            line_mode(box, f"/resume {codex.session}", "/review claude")
            with box.db:
                box.db.execute("INSERT INTO turn_events(turn_id, seq, stamp, kind, payload) "
                               "SELECT id, 2, started, 'user', ? FROM turns WHERE agent='claude'",
                               (json.dumps({"text": "Owner's note to the reviewer", "mid": True}),))
            focus = add_entry(box, codex, "codex", model="generated-fresh")
            text = "Owner after the review [fake:bookquiet]"
            attached = "Attached reply words"
            turn = talk(codex, Outgoing(text + "\n\n[Reply from Claude Code:]\n" + attached,
                                        text, "Claude Code", {"id": codex.turn_id}))
            payload(box, turn, "user", "style", "Generated extra style")
            pack = show(box, focus)
            owner = part(pack, HEADINGS[1])
            self.assertIn("Owner before the review", owner)
            self.assertIn("Owner after the review", owner)
            self.assertIn(f"{text}\n(sent with the reply of Claude Code attached)", owner)
            self.assertIn("To Claude Code:\nOwner's note to the reviewer", owner)
            self.assertIn("To Codex default:", owner)
            for absent in (attached, "Generated extra style", "/review"):
                self.assertNotIn(absent, owner)

    def test_review_request_reply_verdict_and_last_ordinary_answer(self):
        with Sandbox(FAKE_REVIEW_FIRST="verdict: needs revision",
                     FAKE_REVIEW_COMMAND="printf reviewed > note.txt") as box:
            codex = plain_source(box, "Review this generated work [fake:bookquiet]")
            plain_partner(box, codex)
            line_mode(box, f"/resume {codex.session}", "/review claude")
            focus = add_entry(box, codex, "codex", model="generated-fresh")
            pack = show(box, focus)
            self.assertEqual(part(pack, HEADINGS[0]).splitlines(),
                             ["Codex default: finished", "review request to Claude Code: finished",
                              "Claude Code's review: needs revision · finished"])
            self.assertEqual(part(pack, HEADINGS[4]), "reviewed by Claude Code: needs revision")
            self.assertIn("1 file changed during the review, which was look-only",
                          part(pack, HEADINGS[2]))
            self.assertEqual(part(pack, HEADINGS[-1]), REPLY + "\n\n" + ENDING)

    def test_file_union_current_states_exact_names_and_missing_book(self):
        with Sandbox(FAKE_BOOK_REVIEW="1") as box:
            fixture(box)
            unusual = "line\nname  [brackets] #é.txt "
            (box.workspace / unusual).write_text("old\n")
            (box.workspace / "unrelated.txt").write_text("old\n")
            repo(box.workspace, "note.txt", "removed.txt", unusual, "unrelated.txt")
            codex = plain_source(box, "Change, add, and remove notes. [fake:book]")
            literal(box, codex, "printf newest-saved > note.txt",
                    f"printf updated > {shlex.quote(unusual)}", "printf live > new.txt")
            legacy = talk(codex, "A turn from before books [fake:bookquiet]")
            with box.db:
                box.db.execute("DELETE FROM turn_events WHERE turn_id=? AND kind='chat_evidence'", (legacy,))
            (box.workspace / "note.txt").write_text("newest-on-disk\n")
            (box.workspace / "added.txt").unlink()
            (box.workspace / "removed.txt").write_text("there again\n")
            (box.workspace / "unrelated.txt").write_text("unrelated newer\n")
            claude = add_entry(box, codex, "claude")
            files = part(show(box, claude), HEADINGS[2])
            self.assertEqual(files.count("changed note.txt · SHA-256"), 1)
            self.assertIn(hashlib.sha256(b"newest-on-disk\n").hexdigest(), files)
            self.assertNotIn(hashlib.sha256(b"newest-saved").hexdigest(), files)
            self.assertNotIn(hashlib.sha256(b"changed").hexdigest(), files)
            self.assertIn("changed again since this reply; shown as it is now", files)
            self.assertIn("note.txt\ndiff --git", files)
            self.assertIn("+newest-on-disk", files)
            self.assertIn("added.txt\nno longer there", files)
            self.assertIn("removed.txt\nthere again now", files)
            self.assertIn("Untracked content:\nlive", files)
            self.assertIn("line\\nname  [brackets] #é.txt ", files)
            self.assertIn("+updated", files)
            self.assertIn("1 of the missed turns has no record of changes.", files)
            self.assertIn("earlier uncommitted changes", files)
            self.assertNotIn("unrelated", files)

    def test_recovered_turn_without_a_file_record_blocks_no_changes_claim(self):
        with Sandbox() as box:
            writer = plain_source(box, "Before the window closed [fake:bookquiet]")
            focus = add_entry(box, writer, "claude")
            abandoned = history.TurnLog(box.db, writer.session, writer.agent)
            abandoned.event("user", text="Keep writing before close")
            (box.workspace / "note.txt").write_text("Changed during the unfinished turn.")
            with box.db:
                history.interrupt_running_turn(box.db, abandoned.turn_id, 2 * 10**9)
            files = part(show(box, focus), HEADINGS[2])
            self.assertEqual(files.splitlines(), ["1 of the missed turns has no record of changes.",
                                                  "xframe was closed during Codex's turn: "
                                                  "what it changed was not recorded."])

    def test_claude_command_results_in_the_catchup(self):
        with Sandbox() as box:
            fixture(box)
            writer, _ = plain(box, agent="claude")
            focus = add_entry(box, writer, "codex")
            commands = part(show(box, focus), HEADINGS[3])
            self.assertIn(" · ok (no exit code reported)", commands)
            self.assertIn(" · failed (no exit code reported)", commands)

    def test_plain_folder_and_where_the_reply_worked(self):
        with Sandbox() as box:
            fixture(box)
            codex = plain_source(box, "Change the generated plain folder. [fake:book]")
            claude = add_entry(box, codex, "claude")
            pack = show(box, claude)
            self.assertIn(hashlib.sha256(b"new").hexdigest(), part(pack, HEADINGS[2]))
            self.assertIn("added.txt\nUntracked content:\nnew", pack)
            self.assertIn(f"changed note.txt · SHA-256 {hashlib.sha256(b'changed').hexdigest()}\n"
                          "no earlier copy to compare with", pack)
            self.assertNotIn("diff --git", pack)
            large_folder(box.workspace)
            places(box.workspace)
            scoped = talk(codex, "Work where named. [fake:bookplaces]")
            pack = show(box, claude)
            self.assertIn(book(box, scoped)["notes"][0], part(pack, HEADINGS[2]))
            self.assertIn("diff --git a/edit.txt b/edit.txt", pack)

    def test_plain_folder_shows_current_contents_after_each_file_state(self):
        with Sandbox() as box:
            fixture(box)
            codex = plain_source(box, "Change generated files. [fake:book]")
            focus = add_entry(box, codex, "claude")
            files = part(show(box, focus), HEADINGS[2])
            self.assertIn("added.txt\nUntracked content:\nnew", files)
            self.assertIn("note.txt\nUntracked content:\nchanged", files)

            literal(box, codex, "printf second > added.txt", "printf second > note.txt")
            (box.workspace / "added.txt").write_text("current new")
            (box.workspace / "note.txt").write_text("current changed")
            (box.workspace / "removed.txt").write_text("current recreated")
            files = part(show(box, focus), HEADINGS[2])
            self.assertIn("changed note.txt", files)
            self.assertIn("no earlier copy to compare with", files)
            for path, content in (("added.txt", "current new"), ("note.txt", "current changed")):
                digest = hashlib.sha256(content.encode()).hexdigest()
                self.assertIn(f"{path} · SHA-256 {digest} · changed again since this reply; shown as it is now", files)
                self.assertIn(f"{path}\nUntracked content:\n{content}", files)
            self.assertIn("removed.txt\nthere again now\nUntracked content:\ncurrent recreated", files)

    def test_command_cap_priority_order_output_and_marks(self):
        with Sandbox(FAKE_BOOK_REVIEW="1") as box:
            fixture(box)
            codex = plain_source(box, "Run generated commands [fake:book]")
            observed = book(box)["commands"]
            plain = {**observed[0], "check": False, "ended_before_change": False,
                     "id": "regular", "exit_code": None, "state": None}
            check = {**plain, "shell": "first check", "check": True, "ended_before_change": True}
            normal = [{**plain, "shell": f"regular {number:03}"} for number in range(120)]
            payload(box, codex.turn_id, "chat_evidence", "commands", [check, observed[1], *normal])
            claude = add_entry(box, codex, "claude")
            commands = part(show(box, claude), HEADINGS[3])
            self.assertIn("first check · no exit code reported · names a test runner · "
                          "ended before the last change xframe saw", commands)
            self.assertIn("exit 7", commands)
            self.assertIn("Saved failure output:", commands)
            self.assertIn("last failure line", commands)
            self.assertNotIn("regular 000", commands)
            self.assertIn("regular 119", commands)
            self.assertLess(commands.index("first check"), commands.index("exit 7"))
            self.assertRegex(commands, r"cut here: [1-9][0-9]* more lines")
            lines = [line for line in commands.splitlines() if line[:1].isdigit()]
            self.assertLess(len(lines), 122)
            self.assertIn(f"cut here: {122 - len(lines)} more lines", commands)
            numbers = [int(line.split(".", 1)[0]) for line in lines]
            self.assertEqual(numbers, sorted(numbers))

    def test_each_part_has_a_bound_and_last_answer_keeps_its_end(self):
        with Sandbox(FAKE_BOOK_REVIEW="1") as box:
            fixture(box)
            repo(box.workspace, "note.txt", "removed.txt")
            codex = plain_source(box, "First message [fake:book]")
            first = codex.turn_id
            claude = add_entry(box, codex, "claude")
            talk(codex, "Latest message [fake:bookquiet]")
            (box.workspace / "added.txt").write_text("new file line\n" * 90_000)
            owner = "first owner line\n" * 3_000 + "last owner line"
            answer = "first answer line\n" * 3_000 + "last answer line"
            payload(box, codex.turn_id, "user", "text", owner)
            payload(box, codex.turn_id, "text", "text", answer)
            row = {"path": "extra" + ("z" * 260), "kind": "reported"}
            payload(box, codex.turn_id, "chat_evidence", "files",
                    [{**row, "path": row["path"] + str(i)} for i in range(180)])
            cmd = {"shell": "check " + "q" * 250, "exit_code": 0, "state": "completed", "check": True}
            payload(box, codex.turn_id, "chat_evidence", "commands", [cmd] * 140)
            writer = add_entry(box, codex, "codex", model="generated-" + "z" * 75)
            # Saved legacy turns and verdicts where running the same stand-in adds no coverage.
            for i in range(120):
                turn = history.TurnLog(box.db, writer.session, writer.agent)
                turn.event("chat_review", reviewer_turn=i + 10_000, agent="claude", name="Claude Code " + "z" * 100,
                           verdict="needs revision", no_command=False)
                turn.finish(0, "completed")
            # Keep the evidence-heavy turns within the newest group that fits, followed by a turn with no answer.
            newest = history.TurnLog(box.db, writer.session, writer.agent)
            newest.finish(0, "completed")
            with box.db:
                for offset, turn_id in enumerate((first, codex.turn_id, newest.turn_id), 1):
                    box.db.execute("UPDATE turns SET finished=(SELECT max(finished) FROM turns)+? WHERE id=?",
                                   (offset, turn_id))
            for i in range(24):
                sid = sessions.create_session(box.db, "claude", str(box.workspace), "Generated running entry",
                                              conversation=codex.thread.id, native_id=f"running-{i}",
                                              model=f"generated-running-model-{i}")
                history.TurnLog(box.db, sid, "claude")
            pack = show(box, claude)
            self.assertLess(len(pack), 40_000)
            self.assertRegex(pack.split("\n\n", 2)[1], r"cut here: [1-9][0-9]* more lines")
            self.assertIn("older turns left out", pack)
            for heading in HEADINGS[1:-1]:
                self.assertRegex(part(pack, heading), r"cut here: [1-9][0-9]* more lines", heading)
            self.assertIn("last owner line", part(pack, HEADINGS[1]))
            self.assertIn("To Codex default:", part(pack, HEADINGS[1]))
            # The newest missed ordinary turn is used even when an earlier answer exists.
            self.assertIn("The agent gave no final answer.", part(pack, HEADINGS[-1]))
            with box.db:
                box.db.execute("UPDATE turns SET finished=(SELECT max(finished)+1 FROM turns) WHERE id=?",
                               (codex.turn_id,))
            answer_part = part(show(box, claude), HEADINGS[-1])
            self.assertTrue(answer_part.startswith("cut here:"))
            self.assertTrue(answer_part.endswith("last answer line\n\n" + ENDING))
            self.assertNotIn("first owner line\n" * 500, pack)

    def test_redaction_in_owner_answer_commands_output_and_present_files(self):
        with Sandbox(FAKE_BOOK_REVIEW="1") as box:
            fixture(box)
            repo(box.workspace, "note.txt", "removed.txt")
            codex = plain_source(box, "API_KEY=generated_owner_secret\n[fake:book]")
            payload(box, codex.turn_id, "text", "text", REPLY + "\nAPI_KEY=generated_answer_secret")
            (box.workspace / "added.txt").write_text("API_KEY=generated_live_secret\n")
            (box.workspace / "note.txt").write_text("API_KEY=generated_diff_secret\n")
            claude = add_entry(box, codex, "claude")
            pack = show(box, claude)
            self.assertNotRegex(pack, r"generated_\w*_secret")
            for heading in (HEADINGS[1], HEADINGS[2], HEADINGS[3], HEADINGS[-1]):
                self.assertIn("[redacted: secret]", part(pack, heading))

    def test_full_screen_first_focus_show_without_sending_and_after_reopen(self):
        with Sandbox() as box:
            async def scenario(pilot, app):
                await to(pilot, app, "codex")
                await send(pilot, app, "One generated turn. [fake:bookquiet]")
                await settle(pilot, app, 1)
                await send(pilot, app, "Another generated turn. [fake:bookquiet]")
                await settle(pilot, app, 2)
                await to(pilot, app, "claude")
                self.assertIsNone(app.pane.ws.session)
                calls = box.turn_calls()
                await pilot.press("ctrl+r")
                attachment = app.attachment
                self.assertIsNotNone(attachment)
                await send(pilot, app, "/catchup show")
                packs = lambda: [w.text.plain for w in app.query(Line) if w.text.plain.startswith(INTRO)]
                self.assertTrue(packs(), "No catch-up pack was printed")
                self.assertIn("Another generated turn.", packs()[-1])
                self.assertEqual(box.turn_calls(), calls)
                self.assertEqual(app.attachment, attachment)
                self.assertIsNone(app.pane.ws.session)
                await pilot.press("escape")
                await app.resume_conversation(app.thread.id)
                await to(pilot, app, "claude")
                await send(pilot, app, "/catchup show")
                await until(pilot, packs)
                self.assertEqual(part(packs()[-1], HEADINGS[0]), "Codex: finished\nCodex: finished")
                self.assertEqual(box.turn_calls(), calls)
            run(box, scenario)

    def test_full_screen_excludes_a_live_reply_then_shows_its_stopped_turn(self):
        with Sandbox() as box:
            gate = box.dir / "gate"
            os.environ["FAKE_BOOK_GATE"] = str(gate)

            async def scenario(pilot, app):
                await to(pilot, app, "codex")
                await send(pilot, app, "Wait before replying. [fake:bookwait]")
                await until(pilot, lambda: gate.with_suffix(".ready").exists())
                await to(pilot, app, "claude")
                await send(pilot, app, "/catchup show")
                pending = "Codex is still replying; that turn is not included."
                self.assertTrue(any(w.text.plain == pending for w in app.query(Line)),
                                "No running-turn catch-up message was printed")
                self.assertEqual(len(box.turn_calls()), 1)
                await to(pilot, app, "codex")
                await pilot.press("escape")
                await settle(pilot, app, 1)
                await to(pilot, app, "claude")
                await send(pilot, app, "/catchup show")
                packs = [w.text.plain for w in app.query(Line) if w.text.plain.startswith(INTRO)]
                self.assertTrue(packs, "No stopped-turn catch-up pack was printed")
                self.assertEqual(part(packs[-1], HEADINGS[0]), "Codex: stopped")
                self.assertIn("Wait before replying.", part(packs[-1], HEADINGS[1]))
                self.assertEqual(len(box.turn_calls()), 1)
            run(box, scenario)
