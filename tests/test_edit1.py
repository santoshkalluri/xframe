"""Editing the newest owner message, using only the stand-in agents."""
import asyncio
import json
import os
from pathlib import Path
import unittest

from helpers import Sandbox
from test_catchup import add_entry, talk
from test_review import plain_source, line_mode
from test_revfix import window, visible, reopen
from test_route1 import TMUX, received, send_and_finish

import aware
import catchup
import chat_memory
import edit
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


@unittest.skipUnless(TMUX, "tmux is required")
class EditTerminal(unittest.TestCase):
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
                    app.keys("C-u")
                    app.type("EDIT1-AFTER-STOP [fake:lines]")
                    app.keys("Enter")
                    visible(app, "replaced by your edit")
                    self.assertTrue(history.is_replaced(box.db, old_turn))
            finally:
                gate.unlink(missing_ok=True)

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
