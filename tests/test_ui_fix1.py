import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
sys.path.insert(0, str(Path(__file__).resolve().parent))

import unittest

from rich.console import Console
from textual import events
from textual.geometry import Size

from helpers import Sandbox
from test_app import plain_screen
from test_step16 import run, send

DRAFT = "DEEP-BEGIN " + " ".join(f"draft-{i:03d}" for i in range(174)) + " DEEP-END"
SIZES = [(146, 32), (100, 28), (80, 24)]


class ScreenRepairs(unittest.TestCase):
    def test_resizing_a_long_draft_keeps_the_edit_point_and_footer(self):
        async def scenario(pilot, app):
            app.composer.insert(DRAFT[:650], maintain_selection_offset=False)
            await pilot.pause()
            app.composer.insert(DRAFT[650:], maintain_selection_offset=False)
            await pilot.pause()
            with self.subTest(size="before resize"):
                self.assertIn("DEEP-END", plain_screen(app))
            for width, height in [*SIZES, (80, 24), (146, 32), (100, 28)]:
                # Post several sizes together before checking the settled paint.
                for size in (Size(80, 24), Size(146, 32), Size(width, height)):
                    app.post_message(events.Resize(size, size))
                await pilot.resize_terminal(width, height)
                await pilot.pause(.12)
                with self.subTest(size=(width, height)):
                    rows = plain_screen(app).splitlines()
                    self.assertIn("DEEP-END", "\n".join(rows[-9:-3]))
                    self.assertIn("new chat", rows[-2])
                    self.assertIn("Codex", rows[-1])
                    self.assertEqual(sum("new chat" in row for row in rows), 1)
                    self.assertTrue(app.composer.content_region.contains(*app.cursor_position))
                    self.assertEqual(app.composer.text, DRAFT)

        with Sandbox() as box:
            run(box, scenario, size=(80, 24))

    def test_a_wide_markdown_table_keeps_short_columns_and_numbers(self):
        from ui.items import reply_from_text

        path = "generated-folder/" + "long-file-name-" * 12 + "file-0097.txt"
        table = "\n".join((
            "| Item | Qty | Bytes | Kind |", "| :--- | ---: | ---: | --- |",
            "| alpha | 2 | 9 | raw |", "| beta | 17 | 1000 | raw |",
            f"| {path} | 904 | 1700000 | raw |", "| omega | 4 | 12 | raw |",
        ))

        async def scenario(pilot, app):
            await app.clear_transcript()
            await app.add(reply_from_text(table))
            for width, height in SIZES:
                await pilot.resize_terminal(width, height)
                await pilot.pause(.15)
                with self.subTest(width=width):
                    rows = plain_screen(app).splitlines()
                    header = next(row for row in rows if "Item" in row)
                    beta = next(row for row in rows if "beta" in row)
                    long_row = next(row for row in rows if "generated-folder" in row)
                    self.assertRegex(header, r"Qty.*Bytes.*Kind")
                    self.assertRegex(beta, r"beta.*\b17\b.*\b1000\b.*raw")
                    self.assertRegex(long_row, r"….*\b904\b.*\b1700000\b.*raw")
                    self.assertEqual([i for i, c in enumerate(beta) if c == "│"],
                                     [i for i, c in enumerate(long_row) if c == "│"])
            await pilot.resize_terminal(25, 24)
            await pilot.pause(.15)
            screen = plain_screen(app)
            self.assertIn("beta", screen)
            self.assertIn("1000", screen)
            self.assertIn("1700000", screen)

        with Sandbox() as box:
            run(box, scenario)

    def test_usage_percentages_take_the_footer_colour_at_each_threshold(self):
        import usage
        from ui.items import footer_pieces
        from ui.theme import meta_style

        async def scenario(pilot, app):
            console = Console()
            for percent, colour in ((1, "green"), (49, "green"), (50, "green"), (79, "green"),
                                    (80, "yellow"), (94, "yellow"), (95, "red"), (96, "red")):
                with self.subTest(percent=percent):
                    usage.store(app.ws.db, "codex", [
                        {"window": "7d", "percent": percent, "resets_at": None, "status": None, "plan": None}
                    ], "app-server")
                    reading = f"{100 - percent}% left"
                    listed, _ = app.usage_report()
                    footer = footer_pieces(app.ws.status("codex"), app.glyphs, 1)
                    listed_colour = listed.get_style_at_offset(console, listed.plain.index(reading)).color
                    footer_colour = footer.get_style_at_offset(console, footer.plain.index(reading)).color
                    self.assertEqual(listed_colour, footer_colour)
                    self.assertEqual(listed_colour, meta_style(colour).color)

        with Sandbox() as box:
            run(box, scenario)

    def test_queue_shows_three_oldest_messages_and_one_summary_after_resize(self):
        async def scenario(pilot, app):
            app.queue.extend([("codex", f"Waiting number {n} " + DRAFT) for n in range(1, 7)])
            app.panes["codex"].needs = "trust"
            app.show_queue()
            for width, height in SIZES:
                with self.subTest(width=width):
                    await pilot.resize_terminal(width, height)
                    await pilot.pause(.15)
                    rows = plain_screen(app).splitlines()
                    self.assertEqual(app.query_one("#queued").size.height, 4)
                    for number in (1, 2, 3):
                        self.assertTrue(any(f"Waiting number {number}" in row for row in rows))
                    self.assertTrue(any("+3 more waiting" in row for row in rows))
                    self.assertFalse(any("Waiting number 4" in row for row in rows))
                    self.assertIn("→ Codex", next(row for row in rows if "Waiting number 1" in row))

        with Sandbox() as box:
            run(box, scenario)

    def test_footer_says_why_an_agent_needs_the_owner(self):
        from ui.theme import WARN

        async def scenario(pilot, app):
            app.select("claude")
            await send(pilot, app, "This waits for permission")
            await pilot.pause(.5)
            self.assertEqual(app.panes["claude"].needs, "trust")
            for current in ("claude", "codex"):
                app.select(current)
                await pilot.pause()
                rows = plain_screen(app).splitlines()
                self.assertTrue(any("needs you" in row for row in rows))
                self.assertIn("Claude Code needs your OK", rows[-2])
                self.assertNotIn("ready", rows[-2])
                footer = app.query_one("#status").render()
                colour = footer.get_style_at_offset(Console(), footer.plain.index("Claude Code needs")).color
                self.assertEqual(colour, WARN.color)

        with Sandbox(trusted=False) as box:
            run(box, scenario, size=(80, 24))

    def test_native_window_is_named_when_there_is_room(self):
        async def scenario(pilot, app):
            app.select("claude")
            app.windows["claude"] = object()  # Set the displayed state without opening a program.
            try:
                app.refresh_status()
                await pilot.pause()
                rows = plain_screen(app).splitlines()
                band = next(row for row in rows if "⧉" in row)
                self.assertRegex(band, "⧉.*Claude Code.*in its own window")
                self.assertIn("Claude Code in its own window", rows[-2])
                narrow = app.query_one("#agents-line").lines(42)[0].plain
                self.assertIn("⧉", narrow)
                self.assertNotIn("in its own window", narrow)
            finally:
                app.windows.clear()

        with Sandbox() as box:
            run(box, scenario)


if __name__ == "__main__":
    unittest.main()
