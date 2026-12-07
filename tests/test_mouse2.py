"""Drive mouse gestures and the next keyboard input through the app."""

import unittest

from textual import events

from helpers import Sandbox
from test_app import plain_screen, until
from test_mouse1 import mouse, numbered, open_chat, save_chat, short_turns
from test_step16 import run, send


REPLY = [f"line {i:05d} of the very long reply" for i in range(1200)]


async def open_middle(pilot, app):
    await open_chat(pilot, app)
    await pilot.press("ctrl+end", "pageup", "pageup")
    await pilot.pause(.4)
    return app.transcript.scrollable_content_region


class MouseGestures(unittest.TestCase):
    def in_long_chat(self, scenario):
        with Sandbox() as box:
            save_chat(box, short_turns() + [("Numbered", "\n".join(REPLY))])

            async def exercise(pilot, app):
                area = await open_middle(pilot, app)
                self.assertTrue(any(row.widget is None for row in app.transcript.rows.entries))
                await scenario(box, pilot, app, area)

            run(box, exercise)

    def test_enter_sends_the_draft_after_copying(self):
        async def scenario(box, pilot, app, area):
            # The saved transcript is generated. Use a fresh Claude entry to send.
            await send(pilot, app, "/claude")
            first, number = numbered(app)[8]
            draft = "[fake:lines] draft after drag"
            app.composer.set_value(draft)
            await pilot.pause()
            mouse(app, events.MouseDown, 3, first)
            mouse(app, events.MouseMove, area.right - 3, first + 1, delta_y=1)
            mouse(app, events.MouseUp, area.right - 3, first + 1)
            await until(pilot, lambda: bool(app.clipboard))
            self.assertEqual(app.clipboard.splitlines(), REPLY[number:number + 2])
            await pilot.press("enter")
            await until(pilot, lambda: app.composer.text != draft, timeout=3)
            self.assertEqual(app.composer.text, "")
            await until(pilot, lambda: any(call["argv"][-1] == draft for call in box.turn_calls()))

        self.in_long_chat(scenario)

    def test_padding_press_uses_the_row_under_the_pointer(self):
        async def scenario(box, pilot, app, area):
            visible = numbered(app)
            first_y, first = visible[5]
            last_y, last = visible[8]
            text_left = plain_screen(app).splitlines()[first_y].index(REPLY[first])
            for start_x, start_y, end_x, end_y in (
                (text_left - 1, first_y, area.right - 3, last_y),
                (area.right - 2, last_y, text_left, first_y),
            ):
                with self.subTest(start_x=start_x):
                    app.copy_to_clipboard("")
                    mouse(app, events.MouseDown, start_x, start_y)
                    mouse(app, events.MouseMove, end_x, end_y, delta_y=end_y - start_y)
                    await pilot.pause()
                    highlighted = app.selected_text().splitlines()
                    mouse(app, events.MouseUp, end_x, end_y)
                    await until(pilot, lambda: bool(app.clipboard))
                    self.assertEqual(highlighted, REPLY[first:last + 1])
                    self.assertEqual(app.clipboard.splitlines(), REPLY[first:last + 1])

        self.in_long_chat(scenario)

    def test_held_drag_scrolls_past_either_edge_until_release(self):
        async def scenario(box, pilot, app, area):
            for direction, outside in ((1, app.composer.region.y), (-1, area.y - 4)):
                with self.subTest(direction=direction):
                    app.copy_to_clipboard("")
                    visible = numbered(app)
                    start_y, start = visible[11]
                    before = visible[0][1]
                    start_x = 3 if direction > 0 else area.right - 3
                    end_x = area.right - 3 if direction > 0 else 3
                    mouse(app, events.MouseDown, start_x, start_y)
                    mouse(app, events.MouseMove, end_x, outside, delta_y=outside - start_y)
                    await pilot.pause(.85)
                    held = numbered(app)[0][1]
                    mouse(app, events.MouseUp, end_x, outside)
                    await until(pilot, lambda: bool(app.clipboard))
                    visible = numbered(app)
                    after = visible[0][1]
                    end = visible[-1 if direction > 0 else 0][1]
                    self.assertGreater(direction * (held - before), 2)
                    first, last = sorted((start, end))
                    # The copy is what was highlighted at the release. One scroll step may still
                    # have been on its way to the screen then: its row is shown, not copied.
                    near = REPLY[first + 1:last + 1] if direction < 0 else REPLY[first:last]
                    self.assertIn(app.clipboard.splitlines(), (REPLY[first:last + 1], near))
                    self.assertIs(app.focused, app.composer)
                    await pilot.pause(.25)
                    self.assertEqual(numbered(app)[0][1], after)

        self.in_long_chat(scenario)
