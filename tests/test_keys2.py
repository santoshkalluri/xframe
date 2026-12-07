"""Regression tests for full-screen key order and transcript lifetime."""

import asyncio
import threading
import unittest
from unittest.mock import patch

from rich.text import Text
from textual.events import Key, Paste

from helpers import Sandbox
from test_app import plain_screen, ready, until
from test_p7_find import NEW, OLD, entry, turn
from ui.app import XframeApp
from ui.items import Line, ReplyBlock

import saved_find
from workspace import Workspace


async def type_ahead(app, *keys):
    """Send a single burst without waiting for a paint between keys."""
    for key in keys:
        character = "/" if key == "slash" else key if len(key) == 1 else None
        app.post_message(Key(key, character))
    await asyncio.sleep(0)


def saved_chats(box):
    Workspace(box.db, box.workspace)
    for chat, agent, name, when in (
        ("mint", "claude", "MintCedar", OLD),
        ("tint", "codex", "TintCedar", NEW),
    ):
        native = entry(box.db, box.workspace, chat, agent, name)
        turn(box.db, native, agent, when, f"{name} ORCHID", "An ordinary reply.")
        turn(box.db, native, agent, when + 1, "Earlier note", "Another ordinary reply.")


class Keys2(unittest.IsolatedAsyncioTestCase):
    async def test_find_typeahead_filters_picks_and_leaves_no_draft(self):
        with Sandbox() as box:
            saved_chats(box)
            app = XframeApp(box.db, box.workspace)
            started = threading.Event()
            release = threading.Event()
            scan = saved_find.scan

            def held_scan(*args):
                started.set()
                release.wait(5)
                return scan(*args)

            with patch.object(saved_find, "scan", held_scan):
                async with app.run_test(size=(146, 32)) as pilot:
                    await ready(pilot, app)
                    app.composer.set_value("/find ORCHID")
                    await type_ahead(app, "enter")
                    await until(pilot, started.is_set)
                    try:
                        await type_ahead(app, "M")
                        await pilot.pause(.07)
                    finally:
                        release.set()
                    await until(pilot, lambda: app.chooser.is_open and app.chooser.picker.kind == "find")
                    await type_ahead(app, *"intCedar", "down", "up")
                    await until(pilot, lambda: app.composer.document.text.endswith("intCedar"))
                    self.assertEqual(app.composer.text, "MintCedar")
                    self.assertEqual(app.chooser.current().value.conversation, "mint")
                    await type_ahead(app, "enter", *"next")
                    await until(pilot, lambda: app.thread.id == "mint" and app.composer.text == "next")
                    app.composer.set_value("/find ORCHID")
                    await type_ahead(app, "enter", *"filter", "escape", *"after")
                    await until(pilot, lambda: app.composer.text == "after")
                    self.assertFalse(app.chooser.is_open)
                    app.composer.set_value("/find no-such-saved-word")
                    await type_ahead(app, "enter", *"fallback")
                    await until(pilot, lambda: "No saved turns match." in plain_screen(app))
                    self.assertFalse(app.chooser.is_open)
                    self.assertEqual(app.composer.text, "fallback")

    async def test_fast_slash_escape_closes_the_command_list(self):
        with Sandbox() as box:
            app = XframeApp(box.db, box.workspace)
            async with app.run_test() as pilot:
                await ready(pilot, app)
                await type_ahead(app, "slash", "escape", *"draft")
                await until(pilot, lambda: app.composer.text.endswith("draft"))
                self.assertFalse(app.chooser.is_open)
                self.assertEqual(app.composer.text, "draft")

    async def test_finished_reply_can_remount_a_pending_send_row(self):
        with Sandbox() as box:
            app = XframeApp(box.db, box.workspace)
            async with app.run_test(size=(90, 24)) as pilot:
                await ready(pilot, app)
                transcript = app.transcript
                block = ReplyBlock("claude", app.glyphs)
                await transcript.mount(block)
                line = Line("›", Text("late message " + app.MID_SENT))
                await block.add_item(line, mutable=True)
                child = block.rows.mounted[line]
                parent = transcript.archive(block, block.archive_row())
                transcript.show_rows(set(), set())
                await asyncio.sleep(0)
                await asyncio.gather(*transcript.show_rows({parent}, set()))
                await asyncio.gather(*parent.widget.show_rows({child}, set()))
                self.assertEqual(child.widget.text.plain, line.text.plain)

    async def test_failed_screen_update_exits_with_one_plain_line(self):
        with Sandbox() as box:
            app = XframeApp(box.db, box.workspace)
            with patch.object(app, "panic", wraps=app.panic) as panic:
                with self.assertRaisesRegex(RuntimeError, "broken paint"):
                    async with app.run_test() as pilot:
                        await ready(pilot, app)

                        def broken_paint():
                            raise RuntimeError("broken paint")

                        app.call_after_refresh(broken_paint)
                        await asyncio.wait_for(app._exception_event.wait(), 3)
                self.assertEqual(app.return_code, 1)
                panic.assert_called_once()
                record = box.dir / "state" / "last-crash.txt"
                self.assertEqual(panic.call_args.args[0].plain,
                                 f"XFrame stopped after an unexpected error. Details: {record}")
                self.assertIn("RuntimeError: broken paint", record.read_text())
                self.assertEqual(record.stat().st_mode & 0o777, 0o600)

    async def test_paste_numbers_survive_delete_and_the_fake_gets_b_then_c(self):
        with Sandbox() as box:
            app = XframeApp(box.db, box.workspace)
            async with app.run_test(size=(90, 24)) as pilot:
                await ready(pilot, app)
                await app.on_event(Paste("A" * 5000))
                await app.on_event(Paste("B" * 5000))
                await type_ahead(app, "home", "delete", "end")
                await app.on_event(Paste("C" * 5000))
                await pilot.pause()
                self.assertIn("pasted text #2:", app.composer.document.text)
                self.assertIn("pasted text #3:", app.composer.document.text)
                await type_ahead(app, "enter")
                await until(pilot, box.turn_calls)
                self.assertTrue(box.turn_calls()[0]["argv"][-1] == "B" * 5000 + "C" * 5000)

    async def test_left_steps_over_a_paste_and_the_fake_gets_x_then_a(self):
        with Sandbox() as box:
            app = XframeApp(box.db, box.workspace)
            async with app.run_test(size=(146, 32)) as pilot:
                await ready(pilot, app)
                await app.on_event(Paste("A" * 5000))
                await type_ahead(app, "left", "X", "enter")
                await until(pilot, box.turn_calls)
                self.assertTrue(box.turn_calls()[0]["argv"][-1] == "X" + "A" * 5000)

    async def test_undo_restores_the_paste_and_leaves_literal_label_text_alone(self):
        with Sandbox() as box:
            app = XframeApp(box.db, box.workspace)
            async with app.run_test(size=(90, 24)) as pilot:
                await ready(pilot, app)
                payload = "A" * 5000
                label = "[pasted text #1: 1 line, 5 KB]"
                await app.on_event(Paste(payload))
                await type_ahead(app, "backspace")
                await until(pilot, lambda: not app.composer.document.text)
                await type_ahead(app, "ctrl+z")
                await until(pilot, lambda: app.composer.document.text == label)
                self.assertTrue(app.composer.text == payload)
                await type_ahead(app, "ctrl+y")
                await until(pilot, lambda: not app.composer.text)
                await type_ahead(app, "ctrl+z")
                await until(pilot, lambda: app.composer.text == payload)
                await app.on_event(Paste(label))
                await type_ahead(app, "enter")
                await until(pilot, box.turn_calls)
                self.assertTrue(box.turn_calls()[0]["argv"][-1] == payload + label)

    async def test_both_exit_pairs_work_from_lists_during_a_reply(self):
        for control, command, kind in (
            ("ctrl+c", "/sessions", "sessions"), ("ctrl+d", "/sessions", "sessions"),
            ("ctrl+c", "/find ORCHID", "find"), ("ctrl+d", "/find ORCHID", "find"),
            ("ctrl+c", "/", "palette"), ("ctrl+d", "/", "palette"),
        ):
            with self.subTest(control=control, kind=kind), Sandbox() as box:
                saved_chats(box)
                app = XframeApp(box.db, box.workspace)
                async with app.run_test(size=(90, 24)) as pilot:
                    await ready(pilot, app)
                    app.composer.set_value(command)
                    if kind != "palette":
                        await type_ahead(app, "enter")
                    await until(pilot, lambda: app.chooser.is_open and app.chooser.picker.kind == kind)
                    await app.start_turn("Hold this reply [fake:hang]")
                    await until(pilot, box.turn_calls)
                    await type_ahead(app, control)
                    await until(pilot, lambda: f"{control} again to exit" in plain_screen(app), timeout=1)
                    self.assertIsNone(app.return_code)
                    await type_ahead(app, control)
                    await until(pilot, lambda: app.return_code is not None, timeout=3)
                    self.assertEqual(app.return_code, 0)

    async def test_ctrl_c_exits_when_stopping_a_reply_restores_a_draft(self):
        with Sandbox() as box:
            app = XframeApp(box.db, box.workspace)
            async with app.run_test(size=(90, 24)) as pilot:
                await ready(pilot, app)
                await app.start_turn("Hold this reply [fake:hang]")
                await until(pilot, box.turn_calls)
                await type_ahead(app, "ctrl+c")
                await until(pilot, lambda: "ctrl+c again to exit" in plain_screen(app))
                app.give_back("returned draft")
                await pilot.pause()
                self.assertEqual(app.composer.text, "returned draft")
                await type_ahead(app, "ctrl+c")
                await until(pilot, lambda: app.return_code is not None, timeout=3)
                self.assertEqual(app.return_code, 0)
