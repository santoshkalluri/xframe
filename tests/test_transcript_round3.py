"""Focused replays for live transcript layout and large replies."""
import asyncio
import re
import unittest

from helpers import Sandbox
from test_app import plain_screen, until
from test_step16 import run, to


class LiveTranscriptTests(unittest.TestCase):
    def test_paused_stream_reaches_the_running_line(self):
        from agents.base import Done, Exit, Text, TextDelta, Tool

        async def scenario(pilot, app):
            await to(pilot, app, "codex")
            finish = asyncio.Event()
            text = "".join(
                f"QC-PHASE-{line:03} alpha bravo charlie delta echo foxtrot.  \n"
                for line in range(90)
            )

            async def send(_prompt, *, permission_handler=None, save_status=None, settings=None):
                if with_tool:
                    yield Tool("step", "Shell", "generated tool", "running")
                    yield Tool("step", "Shell", "generated tool", "ok")
                yield TextDelta(text)
                await finish.wait()
                yield Text(text)
                yield Done(True)
                yield Exit(0, 1.0)

            app.ws.send = send
            await app.start_turn("QC controlled streaming")
            frames = []
            try:
                await until(pilot, lambda: "QC-PHASE-089" in plain_screen(app))
                for width, height in ((146, 32), (200, 50), (90, 24)):
                    await pilot.resize_terminal(width, height)
                    await pilot.press("ctrl+end")
                    await pilot.pause(.2)
                    frame = plain_screen(app).splitlines()
                    reply = [(row, int(match[1])) for row, line in enumerate(frame)
                             if (match := re.search(r"QC-PHASE-(\d+)", line))]
                    running = next(row for row, line in enumerate(frame)
                                   if "Codex" in line and "working" in line and line.startswith("▎"))
                    frames.append((width, reply, running))
            finally:
                finish.set()
                await until(pilot, lambda: not app.running)
            await pilot.press("ctrl+end")
            await until(pilot, lambda: "QC-PHASE-089" in plain_screen(app))
            for width, reply, running in frames:
                self.assertEqual(reply[-1][1], 89)
                self.assertLessEqual(running - reply[-1][0], 3)
                if width == 146:
                    self.assertEqual([line for _, line in reply], list(range(67, 90)))

        for with_tool in (False, True):
            with self.subTest(with_tool=with_tool), Sandbox() as box:
                run(box, scenario)

    def test_a_tool_arriving_below_the_other_assistants_fold_is_shown(self):
        # The selected agent's running reply is the last thing in the chat; the other agent's
        # running reply is one folded line above it.
        from agents.base import Text, Tool

        async def scenario(pilot, app):
            first_steps = asyncio.Event()
            next_step = asyncio.Event()
            stop = asyncio.Event()

            async def codex(_prompt, *, permission_handler=None, save_status=None, settings=None):
                for step in range(50):
                    yield Tool(str(step), "Shell", f"qc-step-{step:04}", "ok")
                first_steps.set()
                await next_step.wait()
                yield Tool("50", "Shell", "qc-step-0050", "running")
                await stop.wait()

            async def claude(_prompt, *, permission_handler=None, save_status=None, settings=None):
                await stop.wait()
                yield Text("QC Claude gate released")

            app.panes["codex"].ws.send = codex
            app.panes["claude"].ws.send = claude
            await to(pilot, app, "codex")
            await app.start_turn("QC Codex fold replay")
            await until(pilot, first_steps.is_set)
            await to(pilot, app, "claude")
            await app.start_turn("QC Claude fold replay")
            await pilot.press("ctrl+end")
            await to(pilot, app, "codex")
            await pilot.press("ctrl+end")
            await until(pilot, lambda: "qc-step-0049" in plain_screen(app))
            folded = [ex for ex in app.exchanges if ex.agent == "claude" and ex.fold is not None]
            self.assertEqual(len(folded), 1)
            transcript = app.transcript
            # The next tool arrives after the screen has painted and before the
            # viewport's asynchronous mount pass can bring in the new step.
            transcript.window_pending = True
            try:
                next_step.set()
                await pilot.pause(.25)
                screen = plain_screen(app)
                still_folded = folded[0].fold is not None and folded[0].fold.is_attached
            finally:
                transcript.window_pending = False
                stop.set()
                await until(pilot, lambda: not app.running)
            self.assertIn("qc-step-0050", screen)
            self.assertIn("Codex", screen.splitlines()[-7])     # its working line stays the last row of the chat
            self.assertTrue(still_folded)

        with Sandbox() as box:
            run(box, scenario)


class MarkdownTranscriptTests(unittest.TestCase):
    def test_a_large_reply_that_finishes_offscreen_is_ready_for_its_first_visit(self):
        from agents.base import Done, Exit, Text, TextDelta
        from ui.items import ReplyText, info_line, item_row

        async def scenario(pilot, app):
            await to(pilot, app, "codex")
            await app.clear_transcript()
            transcript = app.transcript
            transcript.append_rows([
                item_row(info_line(app.glyphs, f"earlier note {n:03}")) for n in range(160)
            ])
            release = asyncio.Event()
            text = "\n\n".join(f"paragraph {n:04} with **emphasis**" for n in range(500))

            async def send(_prompt, *, permission_handler=None, save_status=None, settings=None):
                yield TextDelta(text)
                await release.wait()
                yield Text(text)
                yield Done(True)
                yield Exit(0, 1.0)

            app.ws.send = send
            await app.start_turn("finish the Markdown while reading earlier notes")
            try:
                await until(pilot, lambda: "paragraph 0499" in plain_screen(app))
                reply = app.last_item
                self.assertIsInstance(reply, ReplyText)
                transcript.scroll_home(animate=False, immediate=True)
                await until(pilot, lambda: reply.row.widget is None and "earlier note 000" in plain_screen(app))
            finally:
                release.set()
                await until(pilot, lambda: not app.running)
            self.assertIn("earlier note 000", plain_screen(app))
            self.assertIsNotNone(reply.row.widget)
            self.assertTrue(reply.row.widget.markdown.children)

        with Sandbox() as box:
            run(box, scenario)

    def test_two_page_keys_keep_both_destinations_when_the_first_paint_is_late(self):
        from ui.items import ReplyText

        async def scenario(pilot, app):
            await app.clear_transcript()
            transcript = app.transcript
            reply = ReplyText(source="\n\n".join(f"QCBIG-PARA-{n:04}" for n in range(1000)))
            transcript.append_rows([reply.row])
            await until(pilot, lambda: "QCBIG-PARA-0000" in plain_screen(app))
            await pilot.press("ctrl+end")
            await until(pilot, lambda: "QCBIG-PARA-0999" in plain_screen(app))
            end = transcript.scroll_y
            page = transcript.scrollable_content_region.height
            # Deliver a second PageUp while the first animation has barely moved.
            app.action_page(-1)
            await asyncio.sleep(.08)
            app.action_page(-1)
            await pilot.pause(1.35)
            self.assertEqual(end - transcript.scroll_y, 2 * page)
            self.assertEqual(transcript.scroll_y, transcript.scroll_offset.y)

        with Sandbox() as box:
            run(box, scenario)

    def test_cold_jump_builds_only_the_table_in_the_view(self):
        from textual.widgets._markdown import MarkdownTableContent
        from ui.items import ReplyText, info_line, item_row

        async def scenario(pilot, app):
            await app.clear_transcript()
            transcript = app.transcript
            sections = [
                "\n\n".join((f"## Section {n:02}",
                             "\n".join(["| Item | Value |", "| --- | --- |"] + [
                                 f"| cell-{n:02}-{i:02} | demo 界 {i} |" for i in range(48)
                             ]),
                             "```python\n" + f"code_{n:02} = 1\n" * 48 + "```"))
                for n in range(20)
            ]
            reply = ReplyText(source="\n\n".join(sections))
            transcript.initial_end = True
            notes = [
                item_row(info_line(app.glyphs, f"generated note {n:03}")) for n in range(180)
            ]
            transcript.append_rows(notes)
            await until(pilot, lambda: not transcript.initial_end and "generated note 179" in plain_screen(app))
            previous_end = transcript.max_scroll_y
            transcript.rows.register([reply.row], before=notes[0])
            transcript.refresh(layout=True)
            await until(pilot, lambda: transcript.max_scroll_y > previous_end
                        and transcript.scroll_y == transcript.max_scroll_y)
            self.assertIsNone(reply.row.widget)
            # A distant jump from the end into the first table.
            transcript.scroll_to(y=8, animate=False, immediate=True)
            await until(pilot, lambda: "cell-00-" in plain_screen(app))
            self.assertLess(len(list(transcript.query(MarkdownTableContent))), 4)
            await pilot.press("ctrl+end")
            await until(pilot, lambda: "generated note 179" in plain_screen(app))
            await until(pilot, lambda: not list(transcript.query(MarkdownTableContent)))

        with Sandbox() as box:
            run(box, scenario)

    def test_a_deferred_table_has_the_original_grid_height_at_each_width(self):
        from textual.geometry import Size
        from textual.widget import Widget
        from textual.widgets._markdown import MarkdownTableContent
        from ui.items import QuietTable, reply_from_text

        async def scenario(pilot, app):
            await app.clear_transcript()
            table = "\n".join((
                "| Item | Value | Note |", "| --- | --- | --- |",
                "| Wide é界 | Text with a long wrap opportunity "
                + "and a final word for the narrow terminal | ordinary |",
                "| linked [cell](https://example.invalid/) | `styled` | |",
                "| other | other | three |",
            ))
            reply = reply_from_text(table + "\n\n" + "generated prose\n\n" * 400)
            await app.transcript.mount(reply)
            await until(pilot, lambda: bool(list(reply.query(MarkdownTableContent))))
            measured = reply.query_one(QuietTable)
            for ascii_mode in (False, True):
                reply.markdown.set_class(ascii_mode, "ascii")
                for width in (200, 146, 90, 49):
                    viewport = Size(width, 32)
                    await pilot.resize_terminal(width, viewport.height)
                    await pilot.pause(.15)
                    actual_width = measured.size.width
                    detached = measured.get_content_height(viewport, viewport, actual_width)
                    mounted = Widget.get_content_height(measured, viewport, viewport, actual_width)
                    self.assertEqual(detached, mounted, (ascii_mode, width, actual_width))

        with Sandbox() as box:
            run(box, scenario)


if __name__ == "__main__":
    unittest.main()
