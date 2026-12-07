"""Check edge selection at the frame and transcript work during exit."""

import unittest
from unittest.mock import patch

from textual import events
from textual.widget import MountError, Widget

from helpers import Sandbox
from test_app import until
from test_mouse1 import mouse, numbered, save_chat, short_turns
from test_mouse2 import REPLY, open_middle
from test_step16 import run
from ui.theme import SELECTION_BACKGROUND


class EdgeDrag(unittest.TestCase):
    def in_long_chat(self, scenario):
        with Sandbox() as box:
            save_chat(box, short_turns() + [("Numbered", "\n".join(REPLY))])
            run(box, scenario)

    def test_pending_window_update_does_not_mount_during_exit(self):
        async def scenario(pilot, app):
            area = await open_middle(pilot, app)
            transcript = app.transcript
            y, _ = numbered(app)[11]
            mouse(app, events.MouseDown, area.right - 3, y)
            mouse(app, events.MouseMove, 3, area.y, delta_y=area.y - y)
            await pilot.pause(.25)
            mouse(app, events.MouseUp, 3, area.y)
            await until(pilot, lambda: bool(app.clipboard))

            # A scroll can request a different window just before exit. Put
            # pruning between that request and the callback, as on shutdown.
            transcript.set_reactive(Widget.scroll_y, 0)
            transcript.request_window()
            self.assertTrue(transcript.window_pending)
            app.exit()
            app._prune(app.screen)
            try:
                await transcript.update_window()
            except MountError as error:
                self.fail(str(error))
            self.assertEqual(app.return_code, 0)

        self.in_long_chat(scenario)

    def test_quick_release_paints_the_rows_it_copies(self):
        async def scenario(pilot, app):
            area = await open_middle(pilot, app)
            screen = app.screen
            before = numbered(app)
            y, start = before[11]
            mouse(app, events.MouseDown, area.right - 3, y)
            mouse(app, events.MouseMove, 3, area.y, delta_y=area.y - y)
            await pilot.pause(.18)
            visible = dict(numbered(app))
            self.assertLess(visible[area.y], before[0][1])
            end_y = area.y + 5
            expected = REPLY[visible[end_y]:start + 1]

            def painted_rows():
                return [strip.text.strip(" │▎") for strip in screen._compositor.render_strips()
                        if "of the very long reply" in strip.text
                        and any(segment.style is not None
                                and segment.style.bgcolor is not None
                                and segment.style.bgcolor.get_truecolor().hex == SELECTION_BACKGROUND
                                for segment in strip)]

            at_release = painted_rows()
            display = app._display

            def show(screen, update):
                nonlocal at_release
                if update is not None:
                    at_release = painted_rows()
                display(screen, update)

            # Two input reports in the same turn of the event loop, before a
            # periodic display refresh can catch up with the move.
            with patch.object(app, "_display", show):
                screen._forward_event(events.MouseMove(
                    app, 3, end_y, 0, end_y - area.y, 1, False, False, False))
                screen._forward_event(events.MouseUp(
                    app, 3, end_y, 0, 0, 1, False, False, False))
            await until(pilot, lambda: bool(app.clipboard))
            self.assertEqual(app.clipboard.splitlines(), expected)
            self.assertEqual(at_release, expected)
            self.assertEqual(painted_rows(), expected)

        self.in_long_chat(scenario)
