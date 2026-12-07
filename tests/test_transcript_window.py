"""Regression checks for the transcript's mounted window and tool previews."""
import unittest

from helpers import Sandbox
from test_step16 import run


class TranscriptWindowTests(unittest.TestCase):
    def test_scroll_keeps_the_painted_rows_until_the_destination_is_ready(self):
        from test_app import plain_screen
        from ui.items import info_line, item_row

        async def scenario(pilot, app):
            await app.clear_transcript()
            transcript = app.transcript
            transcript.initial_end = True
            transcript.append_rows([
                item_row(info_line(app.glyphs, f"generated note {n:03}"))
                for n in range(180)
            ])
            await pilot.pause(.5)
            self.assertIn("generated note 179", plain_screen(app))

            # Hold the mount callback across a paint, as a slow composition would.
            transcript.window_pending = True
            try:
                transcript.scroll_home(animate=False, immediate=True)
                await pilot.pause(.15)
                self.assertIn("generated note 179", plain_screen(app))
            finally:
                transcript.window_pending = False
                transcript.request_window()
            await pilot.pause(.5)
            self.assertIn("generated note 000", plain_screen(app))

        with Sandbox() as box:
            run(box, scenario)

    def test_large_markdown_keeps_the_same_widgets_when_scrolled_away(self):
        from ui.items import ReplyText, info_line, item_row

        async def scenario(pilot, app):
            await app.clear_transcript()
            transcript = app.transcript
            reply = ReplyText(source="```text\n" + "generated line\n" * 800 + "```")
            transcript.append_rows([reply.row, *(
                item_row(info_line(app.glyphs, f"generated note {n:03}"))
                for n in range(180)
            )])
            transcript.scroll_home(animate=False, immediate=True)
            await pilot.pause(.7)
            original = reply.row.widget
            self.assertIsNotNone(original)
            self.assertTrue(original.markdown.children)
            transcript.to_end()
            await pilot.pause(.7)
            self.assertIs(reply.row.widget, original)

        with Sandbox() as box:
            run(box, scenario)

    def test_large_code_lines_keep_text_style_and_selection_offsets(self):
        from textual.containers import Horizontal
        from textual.content import Content
        from textual.geometry import Offset
        from textual.selection import Selection
        from textual.widgets import Label
        from ui.items import CodeLabel

        async def scenario(pilot, app):
            await app.clear_transcript()
            source = Content.from_markup("\n".join(f"row {n:03} [bold]wide 字[/]" for n in range(280)))
            original = Label(source, expand=True)
            bounded = CodeLabel(source)
            original.styles.width = bounded.styles.width = 60
            pair = Horizontal(original, bounded)
            pair.styles.height = "auto"
            await app.transcript.mount(pair)
            await pilot.pause(.4)
            chosen = Selection(Offset(8, 250), Offset(14, 250))
            app.screen.selections = {original: chosen, bounded: chosen}
            await pilot.pause(.2)
            for line in (249, 250, 251):
                expected = original.render_line(line)
                actual = bounded.render_line(line)
                self.assertEqual(list(actual), list(expected))
            self.assertEqual(bounded.get_selection(chosen), original.get_selection(chosen))

        with Sandbox() as box:
            run(box, scenario)

    def test_error_output_keeps_only_its_preview(self):
        from agents.base import Tool
        from ui.items import ToolRow
        from ui.theme import Glyphs

        output = "first\nsecond\nthird\n" + "detail\n" * 100_000
        async def scenario(pilot, app):
            row = ToolRow(Tool("one", "Bash", "", "running"), Glyphs(True))
            await app.transcript.mount(row)
            row.apply(Tool("one", "Bash", "", "error", output))
            self.assertLess(len(row.output), 200)
            self.assertIn("100000 more lines", row.output_cell.content.plain)

        with Sandbox() as box:
            run(box, scenario)

    def test_one_saved_turn_with_hundreds_of_steps_can_page_both_ways(self):
        from ui.items import ToolRow, UserMessage
        from history import TurnLog
        import sessions

        async def scenario(pilot, app):
            native = sessions.create_session(app.ws.db, "codex", str(app.ws.path), "generated",
                                             native_id="generated-window", conversation="window-test")
            log = TurnLog(app.ws.db, native, "codex")
            log.event("user", text="first band in a large turn")
            for n in range(250):
                log.event("tool_start", id=str(n), name="Bash", summary=f"step {n:03d}")
                log.event("tool_end", id=str(n), state="ok")
            log.finish(0, "completed")
            await app.clear_transcript()
            await app.replay("window-test")
            await pilot.pause(0.4)
            self.assertLess(len(list(app.query(ToolRow))), 120)
            self.assertIn("step 249", [w.summary for w in app.query(ToolRow)])
            app.transcript.scroll_home(animate=False)
            await pilot.pause(0.4)
            self.assertIn("first band in a large turn", [w.text for w in app.query(UserMessage)])
            self.assertIn("step 000", [w.summary for w in app.query(ToolRow)])
            self.assertNotIn("step 249", [w.summary for w in app.query(ToolRow)])
            await pilot.press("ctrl+end")
            await pilot.pause(0.4)
            self.assertIn("step 249", [w.summary for w in app.query(ToolRow)])
            self.assertEqual(app.transcript.scroll_y, app.transcript.max_scroll_y)

        with Sandbox() as box:
            run(box, scenario)


    def test_a_late_error_updates_a_live_tool_that_left_the_view(self):
        import asyncio

        from agents.base import Done, Exit, Tool
        from test_app import until
        from ui.items import ToolRow

        async def scenario(pilot, app):
            release = asyncio.Event()
            delivered = asyncio.Event()
            started = asyncio.Event()

            async def send(_prompt, *, permission_handler=None, save_status=None, settings=None):
                yield Tool("late", "Bash", "first starts before the view moves", "running")
                for n in range(140):
                    yield Tool(str(n), "Bash", f"later tool {n:03d}", "running")
                    yield Tool(str(n), "Bash", f"later tool {n:03d}", "ok")
                    if n % 8 == 0:
                        await asyncio.sleep(.01)
                started.set()
                await release.wait()
                yield Tool("late", "Bash", "", "error", "first line of late failure\nsecond line")
                delivered.set()
                yield Done(True)
                yield Exit(0, 1.0)

            app.ws.send = send
            await app.start_turn("keep running while the first row leaves the view")
            await until(pilot, started.is_set, timeout=35)
            await pilot.pause(.5)
            self.assertTrue(app.running)
            self.assertFalse(any(w.tool_id == "late" for w in app.query(ToolRow)))
            self.assertTrue(any(w.summary == "later tool 139" for w in app.query(ToolRow)))
            release.set()
            await until(pilot, delivered.is_set, timeout=10)
            await until(pilot, lambda: not app.running, timeout=10)
            app.transcript.scroll_home(animate=False)
            await pilot.pause(.5)
            first = next(w for w in app.query(ToolRow) if w.tool_id == "late")
            self.assertEqual(first.state, "error")
            self.assertIn("first line of late failure", first.output_cell.content.plain)

        with Sandbox() as box:
            run(box, scenario)

    def test_tab_leaves_a_fixed_historical_band_layout_alone(self):
        from unittest.mock import patch

        from test_app import until
        from ui.items import UserMessage

        async def scenario(pilot, app):
            band = UserMessage("the historical message", app.glyphs, "codex", label="Codex")
            await app.transcript.mount(band)
            await pilot.pause(.15)
            current = app.current
            with patch.object(band, "refresh", wraps=band.refresh) as refresh:
                await pilot.press("tab")
                target = app.input_target
                self.assertNotEqual(current, target)
                await until(pilot, lambda: not app.switch_mode, timeout=3)
                self.assertEqual(app.current, target)
            self.assertFalse(any(call.kwargs.get("layout") for call in refresh.call_args_list))

        with Sandbox() as box:
            run(box, scenario)


if __name__ == "__main__":
    unittest.main()
