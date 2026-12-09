"""Editing the newest owner message, using only the stand-in agents."""
import asyncio
import json
import os
from pathlib import Path
import signal
import subprocess
import threading
import unittest

from helpers import ROOT, Sandbox
from test_catchup import add_entry, talk
from test_review import plain_source, line_mode
from test_revfix import window, visible, reopen
from test_route1 import TMUX, received, send_and_finish

import aware
import catchup
import chat_memory
import edit
import fresh
import history
import saved_find


def answer(db, turn_id):
    return "\n".join(data.get("text", "") for kind, data in history.turn_events(db, turn_id)
                     if kind == "text")


def capture(name, screen):
    if os.environ.get("EDIT1_CAPTURE"):
        folder = Path(__file__).resolve().parents[1] / "docs/screens/edit1"
        folder.mkdir(parents=True, exist_ok=True)
        (folder / (name + ".txt")).write_text(screen)


def capture2(name, screen):
    if os.environ.get("EDIT2_CAPTURE"):
        folder = Path(__file__).resolve().parents[1] / "docs/screens/edit2"
        folder.mkdir(parents=True, exist_ok=True)
        (folder / (name + ".txt")).write_text(screen)


def terminal_send_and_finish(app, box, words):
    before = box.db.execute("SELECT coalesce(max(id),0) FROM turns").fetchone()[0]
    app.send(words)
    received(app, words)
    app.wait(lambda: box.db.execute(
        "SELECT 1 FROM turns WHERE id>? AND outcome='completed'", (before,)).fetchone(), "completed turn")


class EditRecord(unittest.TestCase):
    def test_only_owner_words_and_checkpoint_are_selected(self):
        with Sandbox() as box:
            ws = plain_source(box, "first words [fake:lines]")
            talk(ws, "newest words [fake:lines]")
            target = edit.latest(box.db, ws.thread.id, ws.session)
            self.assertEqual(target.words, "newest words [fake:lines]")
            self.assertTrue(target.checkpoint)

    def test_replaced_turn_is_folded_filtered_and_findable(self):
        with Sandbox(awareness=True) as box:
            ws = plain_source(box, "Never publish EDIT1-OLD. [fake:bookquiet]")
            old = ws.turn_id
            edit.mark_replaced(box.db, ws.thread.id, (old,), replacement=old + 1)
            logged = history.turn_events(box.db, old)
            self.assertTrue(history.is_replaced(box.db, old))
            self.assertIn("replaced by your edit", edit.fold_text(logged))
            addition = aware.prepare(box.db, ws.thread.id, ws.session, ws.name)
            self.assertNotIn("EDIT1-OLD", addition.block if addition else "")
            self.assertNotIn("EDIT1-OLD", asyncio.run(catchup.read(
                box.db, ws.thread.id, add_entry(box, ws, "claude").session, "Claude Code")).text)
            self.assertNotIn("EDIT1-OLD", chat_memory.block(box.db, ws.thread.id).text)
            query = saved_find.parse("EDIT1-OLD")
            results = saved_find._scan(box.db, query, ws.thread.id, __import__("threading").Event())
            self.assertTrue(results.hits)
            self.assertTrue(results.hits[0].replaced)

    def test_edit_request_keeps_file_warning_bounded(self):
        with Sandbox() as box:
            ws = plain_source(box, "change it [fake:book]")
            target = edit.latest(box.db, ws.thread.id, ws.session)
            request = edit.Send("change it correctly", target)
            self.assertEqual(str(request), "change it correctly")
            self.assertIn("earlier answer to a replaced message", request.background)
            self.assertIn("note.txt", request.background)
            self.assertRegex(edit.changes_row(box.db, target.turn_id), r"its changes stay on disk: [1-9][0-9]* files?")

    def test_one_line_fold_stays_singular(self):
        folded = edit.fold_text((("user", {"text": "one line"}),))
        self.assertEqual(folded, "replaced by your edit · 1 line")
        capture2("08-singular-fold", folded + "\n")

    def test_failed_edit_is_findable_but_absent_from_present_state_handoffs(self):
        marker = "EDIT2-FAILED-FORK-MUST-NOT-BE-HANDED-OVER"
        with Sandbox(awareness=True) as box:
            ws = plain_source(box, "Keep the current session [fake:bookquiet]")
            talk(ws, "Old message still stands [fake:bookquiet]")
            focus = add_entry(box, ws, "claude")
            target = edit.latest(box.db, ws.thread.id, ws.session)

            async def fail_edit():
                return [event async for event in ws.send(edit.Send(
                    f"Never use {marker}. [fake:exit]", target))]

            asyncio.run(fail_edit())
            failed = box.db.execute("SELECT max(id) FROM turns").fetchone()[0]
            self.assertIn(box.db.execute("SELECT outcome FROM turns WHERE id=?", (failed,)).fetchone()[0],
                          ("failed", "crashed"))
            addition = aware.prepare(box.db, ws.thread.id, focus.session, focus.name)
            catchup_pack = asyncio.run(catchup.read(box.db, ws.thread.id, focus.session, focus.name))
            fresh_pack = asyncio.run(fresh.read(box.db, ws.thread.id, focus.session, focus.name))
            memory = chat_memory.block(box.db, ws.thread.id)
            for text in (addition.block if addition else "", catchup_pack.text, fresh_pack.text, memory.text):
                self.assertNotIn(marker, text)
            results = saved_find._scan(box.db, saved_find.parse(marker), ws.thread.id, threading.Event())
            self.assertTrue(any(hit.turn_id == failed for hit in results.hits))
            self.assertIn(marker, "\n".join(data.get("text", "") for kind, data in
                                             history.turn_events(box.db, failed) if kind == "user"))


class EditAdapters(unittest.TestCase):
    def test_claude_exact_fork_arguments_and_new_session(self):
        with Sandbox() as box:
            root = plain_source(box, "another entry [fake:lines]")
            ws = add_entry(box, root, "claude")
            talk(ws, "before [fake:lines]")
            talk(ws, "replace me [fake:lines]")
            target = edit.latest(box.db, ws.thread.id, ws.session)
            old = ws.session
            asyncio.run(edit.send(ws, target, "after [fake:lines]"))
            call = box.turn_calls()[-1]
            at = call["argv"].index("--resume")
            self.assertEqual(call["argv"][at:at + 5],
                             ["--resume", old, "--resume-session-at", target.checkpoint, "--fork-session"])
            self.assertNotEqual(ws.session, old)

    def test_codex_thread_fork_uses_previous_turn_id(self):
        with Sandbox() as box:
            ws = plain_source(box, "before [fake:lines]")
            talk(ws, "replace me [fake:lines]")
            old = ws.session
            target = edit.latest(box.db, ws.thread.id, old)
            asyncio.run(edit.send(ws, target, "after [fake:lines]"))
            fork = next(c for c in box.calls() if c["argv"][:1] == ["app-server:thread/fork"])
            self.assertEqual(fork["argv"][1:3], [old, target.checkpoint])

    def test_refusal_sends_nothing(self):
        with Sandbox(FAKE_EDIT_REFUSE="1") as box:
            ws = plain_source(box, "before [fake:lines]")
            talk(ws, "replace me [fake:lines]")
            target = edit.latest(box.db, ws.thread.id, ws.session)
            before = len(box.turn_calls())
            with self.assertRaises(edit.CannotGoBack):
                asyncio.run(edit.send(ws, target, "after [fake:lines]"))
            self.assertEqual(len(box.turn_calls()), before)
            self.assertFalse(history.is_replaced(box.db, target.turn_id))

    def test_first_message_starts_new_session(self):
        with Sandbox() as box:
            ws = plain_source(box, "only [fake:lines]")
            target = edit.latest(box.db, ws.thread.id, ws.session)
            self.assertIsNone(target.checkpoint)
            old = ws.session
            asyncio.run(edit.send(ws, target, "replacement [fake:lines]"))
            self.assertNotEqual(ws.session, old)

    def test_forked_agents_see_prior_and_replacement_but_not_old_words(self):
        for agent in ("codex", "claude"):
            with self.subTest(agent=agent), Sandbox() as box:
                root = plain_source(box, "entry seed [fake:lines]")
                ws = root if agent == "codex" else add_entry(box, root, "claude")
                talk(ws, "EDIT1-PRIOR [fake:lines]")
                talk(ws, "EDIT1-DISCARDED [fake:lines]")
                target = edit.latest(box.db, ws.thread.id, ws.session)
                asyncio.run(edit.send(ws, target, "EDIT1-REPLACEMENT [fake:history]"))
                newest = box.db.execute("SELECT max(id) FROM turns").fetchone()[0]
                shown = answer(box.db, newest)
                self.assertIn("EDIT1-PRIOR", shown)
                self.assertIn("EDIT1-REPLACEMENT", shown)
                self.assertNotIn("EDIT1-DISCARDED", shown)

    def test_failed_first_turn_in_fork_keeps_old_session_and_turn(self):
        with Sandbox() as box:
            ws = plain_source(box, "before [fake:lines]")
            talk(ws, "old message [fake:lines]")
            target = edit.latest(box.db, ws.thread.id, ws.session)
            old = ws.session

            async def attempt():
                return [event async for event in ws.send(edit.Send("new message [fake:exit]", target))]

            events = asyncio.run(attempt())
            self.assertEqual(ws.session, old)
            self.assertFalse(history.is_replaced(box.db, target.turn_id))
            self.assertTrue(any(isinstance(event, edit.Finished) and not event.active for event in events))


class EditPlain(unittest.TestCase):
    def test_plain_command_unchanged_and_escape(self):
        with Sandbox() as box:
            ws = plain_source(box, "plain original [fake:lines]")
            calls = len(box.turn_calls())
            output = line_mode(box, f"/resume {ws.session}", "/edit", "plain original [fake:lines]", "/exit")
            self.assertIn("editing your last message to", output)
            self.assertIn("unchanged", output)
            self.assertEqual(len(box.turn_calls()), calls)

    def test_plain_known_commands_stay_commands_while_editing(self):
        with Sandbox() as box:
            ws = plain_source(box, "EDIT2-PLAIN-COMMAND-OLD [fake:bookquiet]")
            before = len(box.turn_calls())
            output = line_mode(box, f"/resume {ws.session}", "/edit", "/help", "/edit",
                               "/etc/hosts is wrong", "/exit")
            sent = [call["argv"][-1].split("\n\n", 1)[0] for call in box.turn_calls()[before:]]
            self.assertEqual(sent, ["/etc/hosts is wrong"])
            self.assertGreaterEqual(output.count("editing your last message to"), 2)
            self.assertIn("/help", output)
            capture2("03-plain-commands", output)

    def test_plain_change_and_command_facts_follow_the_fold(self):
        with Sandbox() as box:
            (box.workspace / "removed.txt").write_text("remove me\n")
            files = plain_source(box, "EDIT2-FILES-OLD [fake:book]")
            file_output = line_mode(box, f"/resume {files.session}", "/edit",
                                    "EDIT2-FILES-NEW [fake:bookquiet]", "/exit")
            self.assertRegex(file_output, r"replaced by your edit · 2 lines\n  its changes stay on disk: [1-9][0-9]* files?")
            self.assertEqual(file_output.count("its changes stay on disk:"), 1)
            capture2("04-plain-files-stayed", file_output)

        with Sandbox() as box:
            commands = plain_source(box, "EDIT2-COMMANDS-OLD [fake:bookcommand]")
            command_output = line_mode(box, f"/resume {commands.session}", "/edit",
                                       "EDIT2-COMMANDS-NEW [fake:bookquiet]", "/exit")
            self.assertIn("replaced by your edit", command_output)
            self.assertIn("its commands already ran", command_output)
            self.assertEqual(command_output.count("its commands already ran"), 1)

    def test_shell_and_window_find_mark_replaced_turns_in_words(self):
        old_words = "EDIT2-FIND-REPLACED-WORDS"
        with Sandbox() as box:
            ws = plain_source(box, old_words + " [fake:bookquiet]")
            old = ws.turn_id
            target = edit.latest(box.db, ws.thread.id, ws.session)
            asyncio.run(edit.send(ws, target, "EDIT2-FIND-NEW [fake:bookquiet]"))

            def lookup(*args):
                return subprocess.run([str(ROOT / "xframe"), "--db", str(box.db_path), "find", *args],
                                      cwd=box.workspace, text=True, capture_output=True, timeout=10)

            listed = lookup(old_words)
            detailed = lookup("--turn", str(old))
            self.assertEqual(listed.returncode, 0, listed.stderr)
            self.assertEqual(detailed.returncode, 0, detailed.stderr)
            self.assertIn("replaced by an edit", listed.stdout)
            self.assertIn("replaced by an edit", detailed.stdout)
            inside = line_mode(box, f"/resume {ws.session}", f'/find "{old_words}"', "/find open 1")
            self.assertGreaterEqual(inside.count("replaced by an edit"), 2)
            capture2("05-shell-find-list", listed.stdout)
            capture2("05-shell-find-turn", detailed.stdout)


@unittest.skipUnless(TMUX, "tmux is required")
class EditTerminal(unittest.TestCase):
    def test_alt_s_newest_message_is_refused_in_full_and_plain_modes(self):
        old = "EDIT2-ALT-S-OLDER [fake:writing]"
        newest = "EDIT2-ALT-S-NEWEST [fake:bookquiet]"
        expected = ("Your newest message to Codex went into a running reply (alt+s). "
                    "It cannot be edited on its own.")
        with Sandbox() as box:
            with window(box, "edit-alt-s") as app:
                app.send("/codex")
                visible(app, "Message Codex")
                app.send(old)
                received(app, "EDIT2-ALT-S-OLDER")
                visible(app, "word3")
                app.send(newest)
                visible(app, "waiting  Codex")
                app.keys("M-s")
                visible(app, newest + "  read")
                app.wait(lambda: box.db.execute("SELECT 1 FROM turns WHERE outcome='completed' "
                                                "AND id=(SELECT max(id) FROM turns)").fetchone(),
                         "steered reply completed")
                calls = len(box.turn_calls())
                app.send("/edit")
                screen = visible(app, expected)
                self.assertNotIn("editing your last message", screen)
                self.assertEqual(len(box.turn_calls()), calls)
                capture2("01-alt-s-refused-full", screen)
            session = box.db.execute("SELECT native_id FROM turns ORDER BY id DESC LIMIT 1").fetchone()[0]
            with window(box, "edit-alt-s-plain", plain=True) as app:
                app.send("/resume " + session)
                visible(app, "resumed")
                app.send("/edit")
                screen = visible(app, expected)
                self.assertNotIn("editing your last message", screen)
                capture2("01-alt-s-refused-plain", screen)

    def test_full_window_escape_edit_and_reopen(self):
        with Sandbox() as box:
            with window(box, "edit-full") as app:
                terminal_send_and_finish(app, box, "EDIT1-FIRST [fake:lines]")
                terminal_send_and_finish(app, box, "EDIT1-OLD [fake:lines]")
                calls = len(box.turn_calls())
                app.send("/edit")
                editing = visible(app, "editing your last message to")
                self.assertIn("enter sends the new text · esc keeps the old one", editing)
                capture("full-editing", editing)
                app.keys("Escape")
                app.wait(lambda: app.screen() if "editing your last message to" not in app.screen() else None,
                         "edit cancelled")
                self.assertEqual(len(box.turn_calls()), calls)
                self.assertIn("EDIT1-OLD", app.screen())

                app.send("/edit")
                visible(app, "editing your last message to")
                app.keys("C-u")
                app.type("EDIT1-NEW [fake:lines]")
                app.keys("Enter")
                edited = visible(app, "replaced by your edit")
                self.assertIn("EDIT1-NEW", edited)
                capture("full-edited", edited)

            with window(box, "edit-reopen") as reopened:
                reopen(reopened, box)
                restored = visible(reopened, "replaced by your edit")
                self.assertIn("EDIT1-NEW", restored)
                capture("full-reopened", restored)

    def test_replacement_runs_ahead_of_waiting_message_after_stop(self):
        old = "EDIT2-RUNNING-OLD [fake:gate]"
        queued = "EDIT2-WAITING-AFTER-REPLACEMENT [fake:bookquiet]"
        replacement = "EDIT2-REPLACEMENT-FIRST [fake:history]"
        with Sandbox(FAKE_GATE=str(Path("/tmp") / f"edit2-queue-gate-{os.getpid()}")) as box:
            gate = Path(os.environ["FAKE_GATE"])
            gate.unlink(missing_ok=True)
            try:
                with window(box, "edit-queue") as app:
                    app.send(old)
                    received(app, "EDIT2-RUNNING-OLD")
                    app.send(queued)
                    visible(app, "waiting  ")
                    app.send("/edit")
                    editing = visible(app, "its reply was stopped")
                    self.assertIn("enter sends the new text · esc keeps the old message", editing)
                    capture2("02-edit-ahead-of-waiting", editing)
                    capture2("07-stopped-reply-row", editing)
                    app.keys("C-u")
                    app.type(replacement)
                    app.keys("Enter")
                    received(app, "EDIT2-REPLACEMENT-FIRST")
                    visible(app, "replaced by your edit")
                    self.assertIn(queued, app.screen())
                    app.keys("Enter")
                    received(app, "EDIT2-WAITING-AFTER-REPLACEMENT")
                    app.wait(lambda: not box.db.execute("SELECT 1 FROM waiting_messages").fetchone(),
                             "waiting message sent after replacement")
                prompts = [call["argv"][-1].split("\n\n", 1)[0] for call in box.turn_calls()]
                self.assertEqual(prompts[-2:], [replacement, queued])
            finally:
                gate.unlink(missing_ok=True)

    def test_replacement_runs_ahead_of_queue_paused_by_finished_failure(self):
        with Sandbox(FAKE_DELAY="0.04") as box:
            with window(box, "edit-failed-queue") as app:
                terminal_send_and_finish(app, box, "EDIT2-QUEUE-SEED [fake:bookquiet]")
                failed = "EDIT2-FINISHED-FAILED [fake:bookfail]"
                queued = "EDIT2-PAUSED-WAITING [fake:bookquiet]"
                replacement = "EDIT2-FAILED-REPLACEMENT [fake:history]"
                app.send(failed)
                received(app, "EDIT2-FINISHED-FAILED")
                app.send(queued)
                visible(app, "waiting  ")
                app.wait(lambda: box.db.execute("SELECT 1 FROM turns WHERE outcome IN ('failed','crashed') "
                                                "AND id=(SELECT max(id) FROM turns)").fetchone(),
                         "failed reply finished")
                visible(app, "enter sends the next")
                app.send("/edit")
                visible(app, "editing your last message")
                app.keys("C-u")
                app.type(replacement)
                app.keys("Enter")
                received(app, "EDIT2-FAILED-REPLACEMENT")
                visible(app, "replaced by your edit")
                self.assertIn(queued, app.screen())
                app.keys("Enter")
                received(app, "EDIT2-PAUSED-WAITING")
            prompts = [call["argv"][-1].split("\n\n", 1)[0] for call in box.turn_calls()]
            self.assertEqual(prompts[-3:], [failed, replacement, queued])

    def test_edit_stops_running_reply_before_replacement(self):
        with Sandbox(FAKE_GATE=str(Path("/tmp") / f"edit1-gate-{os.getpid()}")) as box:
            gate = Path(os.environ["FAKE_GATE"])
            gate.unlink(missing_ok=True)
            try:
                with window(box, "edit-running") as app:
                    app.send("EDIT1-RUNNING [fake:gate]")
                    received(app, "EDIT1-RUNNING")
                    old_turn = box.db.execute("SELECT max(id) FROM turns").fetchone()[0]
                    app.send("/edit")
                    screen = visible(app, "editing your last message to")
                    self.assertIn("EDIT1-RUNNING", screen)
                    self.assertIn("its reply was stopped", screen)
                    self.assertIn("esc keeps the old message", screen)
                    app.keys("C-u")
                    app.type("EDIT1-AFTER-STOP [fake:lines]")
                    app.keys("Enter")
                    visible(app, "replaced by your edit")
                    self.assertTrue(history.is_replaced(box.db, old_turn))
            finally:
                gate.unlink(missing_ok=True)

    def test_file_warning_is_live_and_durable_after_reopen(self):
        with Sandbox() as box:
            (box.workspace / "removed.txt").write_text("remove me\n")
            with window(box, "edit-files") as app:
                terminal_send_and_finish(app, box, "EDIT2-FULL-FILES-OLD [fake:book]")
                app.send("/edit")
                visible(app, "editing your last message")
                app.keys("C-u")
                app.type("EDIT2-FULL-FILES-NEW [fake:bookquiet]")
                app.keys("Enter")
                live = visible(app, "its changes stay on disk:")
                self.assertLess(live.index("replaced by your edit"), live.index("its changes stay on disk:"))
                self.assertEqual(live.count("its changes stay on disk:"), 1)
                capture2("04-files-stayed-live", live)
            with window(box, "edit-files-reopen") as reopened:
                reopen(reopened, box)
                restored = visible(reopened, "its changes stay on disk:")
                self.assertLess(restored.index("replaced by your edit"), restored.index("its changes stay on disk:"))
                self.assertEqual(restored.count("its changes stay on disk:"), 1)
                capture2("04-files-stayed-reopened", restored)

    def test_full_window_find_marks_replaced_list_and_preview(self):
        with Sandbox() as box:
            with window(box, "edit-find-window") as app:
                terminal_send_and_finish(app, box, "EDIT2-WINDOW-FIND-OLD [fake:bookquiet]")
                app.send("/edit")
                visible(app, "editing your last message")
                app.keys("C-u")
                app.type("EDIT2-WINDOW-FIND-NEW [fake:bookquiet]")
                app.keys("Enter")
                visible(app, "replaced by your edit")
                app.send('/find "EDIT2-WINDOW-FIND-OLD"')
                listed = visible(app, "replaced by an edit")
                capture2("05-window-find-list", listed)
                app.keys("Enter")
                preview = visible(app, "Find match")
                self.assertIn("replaced by an edit", preview)
                capture2("05-window-find-turn", preview)

    def test_killed_replacement_is_not_handed_to_other_agent(self):
        marker = "EDIT2-KILLED-FORK-MUST-NOT-BE-HANDED-OVER"
        with Sandbox(awareness=True) as box:
            gate = box.dir / "killed-edit-gate"
            os.environ["FAKE_GATE"] = str(gate)
            with window(box, "edit-killed") as app:
                terminal_send_and_finish(app, box, "EDIT2-KILL-OLD [fake:bookquiet]")
                app.send("/edit")
                visible(app, "editing your last message")
                app.keys("C-u")
                app.type(marker + " [fake:gate]")
                app.keys("Enter")
                received(app, marker)
                capture2("06-killed-edit-running", app.screen())
                app.stop(signal.SIGKILL)
                app.start()
                app.wait(lambda: box.db.execute("SELECT 1 FROM turns t JOIN turn_events e ON e.turn_id=t.id "
                                                "WHERE e.kind='user' "
                                                "AND json_extract(e.payload,'$.edit_original') IS NOT NULL "
                                                "AND t.outcome<>'running'").fetchone(),
                         "killed edit recovered as a failed turn")
                app.send("/sessions")
                visible(app, "saved chats")
                app.keys("Enter")
                visible(app, "EDIT2-KILL-OLD")
                app.send("/codex")
                visible(app, "Message Codex")
                app.send("EDIT2-AFTER-KILL [fake:bookquiet]")
                received(app, "EDIT2-AFTER-KILL")
                app.wait(lambda: box.db.execute("SELECT 1 FROM turns WHERE outcome='completed' "
                                                "AND id=(SELECT max(id) FROM turns)").fetchone(),
                         "other agent completed after killed edit")
                screen = app.screen()
                capture2("06-killed-edit-after", screen)
            prompt = next(call["argv"][-1] for call in reversed(box.turn_calls())
                          if call["agent"] == "codex" and "EDIT2-AFTER-KILL" in call["argv"][-1])
            self.assertNotIn(marker, prompt)
            results = saved_find.scan(str(box.db_path), saved_find.parse(marker), None,
                                      threading.Event(), workspace=box.workspace)
            self.assertTrue(results.hits)

    def test_refusal_returns_changed_text_without_sending(self):
        with Sandbox(FAKE_EDIT_REFUSE="1") as box, window(box, "edit-refused") as app:
            app.send("/codex")
            visible(app, "Message Codex")
            terminal_send_and_finish(app, box, "EDIT1-BEFORE [fake:lines]")
            terminal_send_and_finish(app, box, "EDIT1-REFUSE-OLD [fake:lines]")
            before = len(box.turn_calls())
            app.send("/edit")
            visible(app, "editing your last message to")
            app.keys("C-u")
            app.type("EDIT1-REFUSE-NEW [fake:lines]")
            app.keys("Enter")
            screen = visible(app, "cannot go back")
            self.assertIn("EDIT1-REFUSE-NEW", screen)
            self.assertEqual(len(box.turn_calls()), before)

    def test_plain_window_escape_and_edit(self):
        with Sandbox() as box, window(box, "edit-plain", plain=True) as app:
            send_and_finish(app, "EDIT1-PLAIN-OLD [fake:lines]")
            before = len(box.turn_calls())
            app.send("/edit")
            editing = visible(app, "editing your last message to")
            capture("plain-editing", editing)
            app.keys("Escape")
            app.wait_screen("\n> ")
            self.assertEqual(len(box.turn_calls()), before)
            app.send("/edit")
            visible(app, "editing your last message to")
            app.keys("C-u")
            app.type("EDIT1-PLAIN-NEW [fake:lines]")
            app.keys("Enter")
            edited = visible(app, "replaced by your edit")
            capture("plain-edited", edited)


if __name__ == "__main__":
    unittest.main()
