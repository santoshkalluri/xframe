"""Exercise the transcript through the app's mouse and terminal resize events."""

import re
import unittest

from textual import events

from helpers import Sandbox
import history
import sessions
from test_app import plain_screen, until
from test_step16 import run, send


def save_chat(box, turns):
    sessions.initialize(box.db)
    history.initialize(box.db)
    native = sessions.create_session(box.db, "codex", str(box.workspace), "Mouse chat",
                                     native_id="mouse-chat", conversation="mouse-chat")
    for prompt, reply in turns:
        turn = history.TurnLog(box.db, native, "codex")
        turn.event("user", text=prompt)
        turn.event("text", text=reply)
        turn.event("exit", code=0)
        turn.finish(0, "completed")


async def open_chat(pilot, app):
    await send(pilot, app, "/sessions")
    await pilot.press("enter")
    await until(pilot, lambda: app.transcript.max_scroll_y > 100)
    await pilot.pause(.25)


def mouse(app, event, x, y, *, button=1, delta_y=0):
    app.post_message(event(app, x, y, 0, delta_y, button, False, False, False))


def numbered(app):
    area = app.transcript.scrollable_content_region
    return [(y, int(match[1])) for y, line in enumerate(plain_screen(app).splitlines())
            if area.y <= y < area.bottom and (match := re.search(r"line (\d+)", line))]


def short_turns():
    return [(f"TURN {i:03d} prompt", "\n\n".join(f"answer {i:03d} row {j}"
                                                for j in range(1, 6)))
            for i in range(1, 61)]


class MouseTranscript(unittest.TestCase):
    def test_wheel_drag_copies_the_unmounted_turns(self):
        turns = short_turns()

        async def scenario(pilot, app):
            await open_chat(pilot, app)
            await pilot.press(*(["pageup"] * 40))
            await until(pilot, lambda: "TURN 001 prompt" in plain_screen(app))
            first = next(y for y, line in enumerate(plain_screen(app).splitlines())
                         if "TURN 001 prompt" in line)
            transcript = app.transcript
            self.assertTrue(any(row.widget is None for row in transcript.rows.entries))
            mouse(app, events.MouseDown, 2, first)
            mouse(app, events.MouseMove, 18, first + 3, delta_y=3)
            await pilot.pause()
            for _ in range(113):
                mouse(app, events.MouseScrollDown, 18, first + 3, button=0)
                await pilot.pause(.008)
            await pilot.pause(.25)
            last_y, last = next((y, int(match[1]))
                                for y, line in enumerate(plain_screen(app).splitlines())
                                if (match := re.search(r"TURN (\d+) prompt", line)))
            self.assertGreater(last, 5)
            mouse(app, events.MouseMove, 45, last_y, delta_y=last_y - first - 3)
            mouse(app, events.MouseUp, 45, last_y)
            await until(pilot, lambda: bool(app.clipboard))
            copied = re.findall(r"TURN \d+ prompt|answer \d+ row \d+", app.clipboard)
            expected = [line for prompt, reply in turns[:last - 1]
                        for line in [prompt, *reply.split("\n\n")]] + [turns[last - 1][0]]
            self.assertEqual(copied, expected)

        with Sandbox() as box:
            save_chat(box, turns)
            run(box, scenario)

    def test_hold_at_top_scrolls_and_copies_earlier_rows(self):
        async def scenario(pilot, app):
            await open_chat(pilot, app)
            await pilot.press("ctrl+end")
            await pilot.pause(.25)
            before = numbered(app)
            edge, top = before[0]
            start, last = before[9]
            mouse(app, events.MouseDown, 15, start)
            mouse(app, events.MouseMove, 3, edge + 2, delta_y=-7)
            mouse(app, events.MouseMove, 3, edge, delta_y=-2)
            await pilot.pause(1.1)
            _, earlier = numbered(app)[0]
            mouse(app, events.MouseUp, 3, edge)
            await until(pilot, lambda: bool(app.clipboard))
            self.assertLess(earlier, top)
            self.assertEqual(app.clipboard.splitlines(),
                             [f"line {i}" for i in range(earlier, last + 1)])

        with Sandbox() as box:
            save_chat(box, short_turns() + [("Numbered", "\n".join(
                f"line {i}" for i in range(200)))])
            run(box, scenario)

    def test_blank_row_copies_only_the_highlighted_view(self):
        async def scenario(pilot, app):
            await open_chat(pilot, app)
            await pilot.press("ctrl+end", "pageup")
            await pilot.pause(.4)
            visible = numbered(app)
            start, first = visible[10]
            last_y, last = visible[-1]
            blank = last_y + 1
            self.assertLess(last, 199)
            self.assertFalse(plain_screen(app).splitlines()[blank].strip(" │"))
            mouse(app, events.MouseDown, 3, start)
            mouse(app, events.MouseMove, 11, last_y - 3, delta_y=last_y - 3 - start)
            mouse(app, events.MouseMove, 11, blank, delta_y=4)
            await pilot.pause(.5)
            mouse(app, events.MouseUp, 11, blank)
            await until(pilot, lambda: bool(app.clipboard))
            self.assertEqual(app.clipboard.splitlines(), [f"line {i}" for i in range(first, last + 1)])

        with Sandbox() as box:
            save_chat(box, short_turns() + [("Numbered", "\n".join(
                f"line {i}" for i in range(200)))])
            run(box, scenario)

    def test_resize_keeps_the_top_text_in_view(self):
        async def scenario(pilot, app):
            await open_chat(pilot, app)
            await pilot.press("ctrl+end", "pageup")
            await pilot.pause(.4)
            for _ in range(12):
                mouse(app, events.MouseScrollDown, 35, 10, button=0)
                await pilot.pause(.02)
            await pilot.pause(.3)
            for width in (90, 146):
                top = plain_screen(app).splitlines()[0]
                first = re.search(r"word\d+", top)[0]
                await pilot.resize_terminal(width, 32)
                await pilot.pause(.35)
                after = " ".join(plain_screen(app).splitlines()[:27])
                self.assertIn(first, re.findall(r"word\d+", after))
                self.assertIn(first, re.findall(r"word\d+", plain_screen(app).splitlines()[0]))

        with Sandbox() as box:
            save_chat(box, short_turns() + [("Wrapped", " ".join(f"word{i}" for i in range(1240)))])
            run(box, scenario)
