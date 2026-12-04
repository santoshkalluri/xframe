"""Selection and first-scroll regressions for the transcript."""
import asyncio
import unittest
from unittest.mock import patch

from helpers import Sandbox
from test_app import plain_screen, until
from test_step16 import run


class TranscriptSelectionTests(unittest.TestCase):
    def test_splitting_a_live_tail_keeps_the_original_selection_offsets(self):
        from textual.geometry import Offset
        from textual.selection import Selection
        from ui.items import Reply

        async def scenario(pilot, app):
            await app.clear_transcript()
            reply = Reply(streaming=True)
            await app.transcript.mount(reply)
            reply.source = "0123456789\n" * 100
            reply.show_raw()
            await pilot.pause(.15)
            tail = reply.raw.children[-1]
            app.screen.selections = {tail: Selection(Offset(1, 8), Offset(4, 9))}
            expected = app.selected_text()
            self.assertEqual(expected, "123456789\n0123")
            reply.source += "new lines\n" * 25
            reply.show_raw()
            await pilot.pause(.15)
            self.assertEqual(app.selected_text(), expected)

        with Sandbox() as box:
            run(box, scenario)

    def test_stale_selection_is_dropped_when_the_app_copies(self):
        from textual.events import TextSelected
        from textual.geometry import Offset
        from textual.selection import Selection
        from textual.widgets import Static

        async def scenario(pilot, app):
            await app.clear_transcript()
            row = Static("one line")
            await app.transcript.mount(row)
            await pilot.pause(.12)
            app.screen.selections = {row: Selection(Offset(1, 1), Offset(4, 2))}
            app.screen.post_message(TextSelected())
            await pilot.pause(.2)
            self.assertTrue(app.is_running)
            self.assertEqual(app.screen.selections, {})
            await pilot.press("q")
            self.assertEqual(app.composer.text, "q")

        with Sandbox() as box:
            run(box, scenario)

    def test_a_selection_paint_error_drops_the_selection_and_repaints(self):
        from textual.selection import SELECT_ALL
        from textual.widgets import Static

        class StalePaint(Static):
            def render_lines(self, crop):
                if self.text_selection is not None:
                    raise IndexError("stale selection on paint")
                return super().render_lines(crop)

        async def scenario(pilot, app):
            await app.clear_transcript()
            row = StalePaint("still visible")
            await app.transcript.mount(row)
            await pilot.pause(.12)
            app.screen.selections = {row: SELECT_ALL}
            await pilot.pause(.24)
            self.assertTrue(app.is_running)
            self.assertEqual(app.screen.selections, {})
            self.assertIn("still visible", plain_screen(app))

        with Sandbox() as box:
            run(box, scenario)

    def test_completion_keeps_a_live_selection_until_the_copy(self):
        from ui.items import Reply

        async def scenario(pilot, app):
            await app.clear_transcript()
            reply = Reply(streaming=True)
            await app.transcript.mount(reply)
            reply.source = "0123456789\nsecond line"
            reply.show_raw()
            await pilot.pause(.2)
            raw = reply.raw
            tail = raw.children[-1]
            await pilot.mouse_down(tail, offset=(1, 0))
            await pilot.hover(tail, offset=(4, 0))
            expected = app.selected_text()
            self.assertEqual(expected, "1234")
            await reply.finish("**Formatted final text**")
            self.assertTrue(raw.is_attached)
            self.assertEqual(app.selected_text(), expected)
            await pilot.mouse_up(tail, offset=(4, 0))
            await until(pilot, lambda: "Formatted final text" in plain_screen(app))
            self.assertEqual(app.clipboard, expected)

        with Sandbox() as box:
            run(box, scenario)

    def test_copy_orders_transcript_widgets_by_document_position(self):
        from textual.selection import SELECT_ALL
        from textual.widgets import Static

        async def scenario(pilot, app):
            await app.clear_transcript()
            first, second, third = (Static(word) for word in ("first", "second", "third"))
            await app.transcript.mount(second, third)
            await app.transcript.mount(first, before=second)
            await pilot.pause(.15)
            app.screen.selections = dict.fromkeys((second, third, first), SELECT_ALL)
            self.assertEqual(app.selected_text(), "first\nsecond\nthird")

        with Sandbox() as box:
            run(box, scenario)


class FirstScrollTests(unittest.TestCase):
    def test_thumb_captures_before_the_next_mouse_message(self):
        from textual import events
        from ui.items import info_line, item_row

        async def scenario(pilot, app):
            await app.clear_transcript()
            transcript = app.transcript
            transcript.styles.overflow_y = "auto"
            transcript.append_rows([
                item_row(info_line(app.glyphs, f"generated note {n:03}")) for n in range(150)
            ])
            await until(pilot, lambda: transcript.show_vertical_scrollbar)
            bar = transcript.vertical_scrollbar
            await until(pilot, lambda: bar.region.height > 0)
            x = bar.region.x
            y = next(row for row in range(bar.region.y, bar.region.bottom)
                     if app.screen.get_style_at(x, row).meta.get("@mouse.down") == "grab")
            down = events.MouseDown(None, x, y, 0, 0, 1, False, False, False)
            await app.on_event(down)
            self.assertIs(app.mouse_captured, bar)

        with Sandbox() as box:
            run(box, scenario)

    def test_first_scroll_is_kept_when_initial_overscan_is_still_mounting(self):
        from ui.items import ReplyText, info_line, item_row

        async def scenario(pilot, app):
            await app.clear_transcript()
            transcript = app.transcript
            transcript.styles.overflow_y = "auto"
            large = ReplyText(source="\n\n".join(f"QCBIG-PARA-{n:04}" for n in range(900)))
            notes = [item_row(info_line(app.glyphs, f"bottom note {n:03}"))
                     for n in range(20)]
            painted = asyncio.Event()
            continue_mount = asyncio.Event()
            real_update = transcript._update_window

            async def delay_overscan():
                if transcript.initial_end and transcript.paint_y == transcript.max_scroll_y:
                    painted.set()
                    await continue_mount.wait()
                await real_update()

            with patch.object(transcript, "_update_window", delay_overscan):
                transcript.initial_end = True
                transcript.append_rows([large.row, *notes])
                try:
                    await until(pilot, lambda: (painted.is_set() or not transcript.initial_end)
                                and "bottom note 019" in plain_screen(app))
                    end = transcript.scroll_offset.y
                    transcript.scroll_to(y=end - 4, animate=False, immediate=True)
                finally:
                    continue_mount.set()
                await until(pilot, lambda: not transcript.window_pending)
                await pilot.pause(.3)
                self.assertEqual(transcript.scroll_offset.y, transcript.max_scroll_y - 4)

        with Sandbox() as box:
            run(box, scenario)


if __name__ == "__main__":
    unittest.main()
