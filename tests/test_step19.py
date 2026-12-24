"""Step 19: your message as a full-width band ("❯ " grey, the text, "→ Agent" at the right of
its first line), wrapping inside the band. Fakes only."""
import io
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
sys.path.insert(0, str(Path(__file__).resolve().parent))

from helpers import Sandbox  # noqa: E402
from test_app import plain_screen  # noqa: E402
from test_step16 import run, send, settle, to  # noqa: E402

LONG = ("line one of the message\nthe second line is long: " + "it keeps going and going " * 12
        + "\nthird")


def colour_of(style):
    """A style's colour by name ("green" for a palette slot, "#51cf66" for an exact colour), or
    None: tests run where the terminal reported no colours, so the palette slots are used."""
    return style.color.name if style is not None and style.color is not None else None


def band_cells(line, width):
    """[(character, background colour as hex or None)] of one rendered band line."""
    from rich.console import Console
    console = Console(width=width, file=io.StringIO(), color_system="truecolor")
    out = []
    for offset, char in enumerate(line.plain):
        style = line.get_style_at_offset(console, offset)
        out.append((char, style.bgcolor.triplet.hex if style.bgcolor and style.bgcolor.triplet else None))
    return out


class Band(unittest.TestCase):
    def test_a_long_message_wraps_inside_the_band_under_its_text_with_the_tag_on_line_one(self):
        with Sandbox() as box:
            async def scenario(pilot, app):
                from ui.items import UserMessage
                await to(pilot, app, "codex")
                await send(pilot, app, "hi")
                await settle(pilot, app, 1)
                await send(pilot, app, LONG)
                await settle(pilot, app, 2)
                message = list(app.query(UserMessage))[-1]
                width = message.size.width
                from textual.selection import Selection
                return (message.lines(width), width, message.get_selection(Selection(None, None))[0],
                        message.size.height, plain_screen(app))
            lines, width, selected, height, screen = run(box, scenario, size=(146, 60))
        plain = [line.plain for line in lines]
        self.assertGreaterEqual(len(lines), 4)                          # line one, the long one wrapped, third
        self.assertEqual(height, len(lines))                            # the widget is exactly that tall
        for line in lines:
            cells = band_cells(line, width)
            self.assertEqual(len(cells), width)                         # every line spans the full width
            self.assertEqual({bg for _, bg in cells}, {"#3a3a3a"})      # all of it on the band's grey
        self.assertTrue(plain[0].startswith("❯ line one of the message "))
        self.assertTrue(plain[0].endswith("→ Codex "))                   # the tag, one space before the edge
        self.assertEqual(sum("→ Codex" in line for line in plain), 1)   # only on the first line
        for line in plain[1:]:
            self.assertTrue(line.startswith("  ") and not line.startswith("   "), line)   # under the text
        self.assertTrue(plain[-1].startswith("  third"))
        words = " ".join(" ".join(line[2:].split()) for line in plain[1:-1])
        self.assertEqual(words, " ".join(LONG.splitlines()[1].split()))  # nothing lost in the wrap
        self.assertEqual(selected, LONG)                                 # copying gives the plain message
        self.assertIn("❯ line one of the message", screen)

    def test_the_text_never_runs_under_the_tag(self):
        from ui.items import UserMessage
        from ui.theme import Glyphs
        message = UserMessage("x" * 300, Glyphs(True), "claude")
        lines = [line.plain for line in message.lines(60)]
        tag = lines[0].index("→ Claude Code")
        self.assertLess(len(lines[0][:tag].rstrip()), tag - 1)          # a gap before the tag
        self.assertTrue(all(len(line) == 60 for line in lines))

    def test_without_colour_it_is_the_plain_line(self):
        with Sandbox(NO_COLOR="1"):
            from ui.items import UserMessage
            from ui.theme import Glyphs
            lines = UserMessage("hi", Glyphs(True), "codex").lines(80)
        self.assertEqual([line.plain for line in lines], ["❯ hi  → Codex "])


def meta_lines(app):
    """The plain text of every reply's footer or running line."""
    from ui.app import RunningLine
    from ui.items import Line
    out = []
    for block in app.query("ReplyBlock"):
        for widget in block.children:
            if isinstance(widget, RunningLine):
                out.append(widget.render().plain)
            elif isinstance(widget, Line) and widget.meta:
                out.append(widget.glyph.plain + widget.text.plain)
    return out


class MetaLine(unittest.TestCase):
    def test_each_reply_ends_with_its_model_time_and_context(self):
        with Sandbox(FAKE_DELAY="0.03") as box:
            async def scenario(pilot, app):
                from test_app import until
                seen = {}
                await to(pilot, app, "codex")
                await send(pilot, app, "hi")
                await settle(pilot, app, 1)
                await to(pilot, app, "claude")
                await send(pilot, app, "explain [fake:slow]")
                await until(pilot, lambda: app.busy_since is not None)
                await pilot.pause(1.2)
                seen["running"] = meta_lines(app)[-1]
                await pilot.pause(1.0)
                seen["later"] = meta_lines(app)[-1]
                await settle(pilot, app, 2)
                await send(pilot, app, "again")
                await until(pilot, lambda: app.busy_since is not None)
                await pilot.pause(0.6)
                seen["running with a reading"] = meta_lines(app)[-1]
                await settle(pilot, app, 3)
                seen["done"] = meta_lines(app)
                from ui.items import Line
                last = [w for w in app.query(Line) if w.text.plain.startswith("  Codex  ")][0]
                seen["styles"] = [(span.style, last.text.plain[span.start:span.end]) for span in last.text.spans]
                await send(pilot, app, "/new")
                await pilot.pause(0.3)
                await send(pilot, app, "/sessions")
                await pilot.pause(0.4)
                await pilot.press("enter")
                await pilot.pause(0.6)
                seen["reopened"] = meta_lines(app)
                return seen
            seen = run(box, scenario)
        codex, claude_slow, claude_again = seen["done"]
        self.assertRegex(codex, r"^ ●  Codex  gpt-6.2-astra  [\d.]+s  2 tools  context 23k / 258k$")
        self.assertRegex(claude_again, r"^ ●  Claude Code  haiku 5\.5  [\d.]+s  2 tools  context 35k / 1M$")
        self.assertNotIn("tokens in", " ".join(seen["done"]))               # the context replaces it
        self.assertRegex(seen["running"], r"^ ●  Claude Code  .*  working 1s$")   # no reading yet: no context
        # counting up live; the context shows once THIS reply has reported it (never the last reply's)
        self.assertRegex(seen["later"], r"  working 2s(  context 35k( / 1M)?)?$")
        self.assertRegex(seen["running with a reading"], r"  working 0s(  context \d+k( / 1M)?)?$")
        from ui.theme import PLAIN, agent_style
        styles = dict((text.strip(), style) for style, text in seen["styles"])
        self.assertEqual(styles.get("Codex"), agent_style("codex", bold=True))   # the name bold, its colour
        import re as _re
        same = lambda lines: [_re.sub(r" [\d.]+s ", " Ns ", line) for line in lines]   # (timed a bit differently)
        self.assertEqual(same(seen["reopened"]), same(seen["done"]))          # each reply's own numbers

    def test_an_old_reply_without_a_reading_has_no_context_part(self):
        import history
        import sessions
        import time as _time
        with Sandbox() as box:
            sessions.initialize(box.db)
            history.initialize(box.db)
            sessions.migrate_conversations(box.db)
            native = "00000000-0000-4000-8000-000000000042"
            sessions.create_session(box.db, "claude", str(box.workspace), "old chat", native_id=native)
            log = history.TurnLog(box.db, native, "claude")
            log.event("user", text="old question")
            log.event("text", text="old answer")
            log.event("result", ok=True, seconds=1.0, cost=None, tokens_in=1000, tokens_out=10)
            log.event("exit", code=0, interrupted=False, seconds=1.2)
            log.finish(0, "completed")

            async def scenario(pilot, app):
                await app.resume_session(native)
                await pilot.pause(0.4)
                return meta_lines(app)
            lines = run(box, scenario)
        self.assertEqual(len(lines), 1)
        self.assertRegex(lines[0], r"^ ●  Claude Code  [\d.]+s$")                # no model, no context: none known

    def test_tab_then_c_is_typed_as_usual(self):
        with Sandbox() as box:
            async def scenario(pilot, app):
                start = app.current
                await pilot.press("tab")
                await pilot.pause(0.1)
                await pilot.press("c")
                await pilot.pause(1.4)
                return app.composer.text, app.current == start, plain_screen(app)
            typed, same, screen = run(box, scenario)
        self.assertEqual(typed, "c")                                           # typed, nothing toggled
        self.assertNotIn("context", screen.splitlines()[0])                    # nothing of a box anywhere
        self.assertNotIn("╭─", screen)


class WelcomeGap(unittest.TestCase):
    def test_a_blank_line_between_the_welcome_and_the_first_message(self):
        with Sandbox() as box:
            async def scenario(pilot, app):
                await send(pilot, app, "hi")
                await settle(pilot, app, 1)
                app.transcript.scroll_home(animate=False)
                await pilot.pause(0.3)
                return plain_screen(app).splitlines()
            lines = run(box, scenario, size=(146, 40))
        band = next(i for i, line in enumerate(lines) if line.startswith("❯ hi"))
        self.assertEqual(lines[band - 1].strip(" │"), "")                     # one blank line above the band
        self.assertNotEqual(lines[band - 2].strip(" │"), "")                  # and only one


class MetaColours(unittest.TestCase):
    def test_three_fill_colours_and_three_circle_colours(self):
        from ui.app import fill_style, meta_line, meta_style
        from ui.theme import Glyphs
        green, yellow, red, grey = (colour_of(meta_style(n)) for n in ("green", "yellow", "red", "grey"))
        self.assertEqual(len({green, yellow, red}), 3)
        fills = [colour_of(fill_style(used, 1000)) for used in (490, 500, 799, 800, 1000)]
        self.assertEqual(fills, [green, yellow, yellow, red, red])
        circles = {state: colour_of(meta_line(Glyphs(True), "codex", "Codex", state)[0].style)
                   for state in ("working", "ok", "failed", "stopped")}
        self.assertEqual(circles, {"working": green, "ok": grey, "failed": red, "stopped": grey})
        _, text = meta_line(Glyphs(True), "codex", "Codex", "ok", "gpt-6.2-astra", 3.7, 2, (21000, 258400))
        self.assertEqual(text.plain, "  Codex  gpt-6.2-astra  3.7s  2 tools  context 21k / 258k")
        self.assertNotIn("·", text.plain)                                     # two spaces, no dots
        quiet = {text.plain[span.start:span.end].strip(): span.style for span in text.spans}
        from ui.theme import DIM
        for part in ("3.7s", "2 tools", "context"):
            self.assertEqual(quiet.get(part, DIM), DIM, part)                  # the quiet level, like "context"

    def test_a_refused_reply_has_a_red_circle_and_says_failed(self):
        with Sandbox() as box:
            async def scenario(pilot, app):
                from ui.items import Line
                await to(pilot, app, "claude")
                await send(pilot, app, "scan [fake:fable]")
                await settle(pilot, app, 1)
                last = [w for w in app.query(Line) if "failed" in w.text.plain][-1]
                return colour_of(last.glyph.style), last.text.plain
            colour, text = run(box, scenario)
        from ui.app import meta_style
        self.assertEqual(colour, colour_of(meta_style("red")))
        self.assertRegex(text, r"^  Claude Code  (\S+( [\d.]+)?  )?failed [\d.]+s$")

    def test_without_colour_the_line_is_plain_and_keeps_its_circle(self):
        with Sandbox(NO_COLOR="1"):
            from ui.app import meta_line
            from ui.theme import Glyphs
            circle, text = meta_line(Glyphs(True), "codex", "Codex", "working", "m", 12, 0, (900, 1000))
        self.assertEqual(circle.plain, "●")
        self.assertFalse([span for span in text.spans if span.style and getattr(span.style, "color", None)])


def agents_view(app):
    """The agents line as drawn, and per chip (circle colour, name bold)."""
    from rich.console import Console
    from ui.app import AgentsLine
    from test_app import agents_row
    console = Console(file=io.StringIO(), color_system="truecolor")
    looks = []
    for _, chip in app.query_one(AgentsLine).chips():
        circle = chip.get_style_at_offset(console, 0)
        looks.append((colour_of(circle) if circle.color else chip.plain[0],
                      bool(chip.get_style_at_offset(console, 2).bold)))
    return agents_row(plain_screen(app)), looks


class AgentsLineTest(unittest.TestCase):
    def test_the_line_follows_selection_model_replies_and_own_windows(self):
        import tempfile
        from ui.app import meta_style
        green, grey = colour_of(meta_style("green")), colour_of(meta_style("grey")) or "●"
        with tempfile.TemporaryDirectory() as folder:
            from test_step17 import Window
            window = Window(folder)
            with Sandbox(FAKE_DELAY="0.03", **window.env()) as box:
                async def scenario(pilot, app):
                    from test_app import until
                    seen = {}
                    await to(pilot, app, "codex")
                    await pilot.pause(0.2)
                    seen["start"] = agents_view(app)
                    await to(pilot, app, "claude")
                    seen["claude"] = agents_view(app)
                    await to(pilot, app, "codex")
                    await pilot.press("tab")
                    await pilot.pause(0.05)
                    await pilot.press("down")
                    await pilot.pause(0.2)
                    seen["model"] = (agents_view(app), app.next_model("codex")[0])
                    await pilot.press("escape")
                    await send(pilot, app, "explain [fake:slow]")
                    await until(pilot, lambda: app.busy_since is not None)
                    await pilot.pause(1.2)
                    seen["working"] = agents_view(app)
                    await pilot.pause(1.0)
                    seen["later"] = agents_view(app)
                    await settle(pilot, app, 1)
                    seen["done"] = agents_view(app)
                    await to(pilot, app, "claude")
                    await pilot.press("tab", "left")
                    await until(pilot, lambda: "codex" in app.windows, timeout=20)
                    await pilot.pause(0.3)
                    seen["window"] = agents_view(app)
                    window.close()
                    await until(pilot, lambda: "codex" not in app.windows, timeout=20)
                    await pilot.pause(0.3)
                    seen["closed"] = agents_view(app)
                    return seen
                seen = run(box, scenario)
        line, looks = seen["start"]
        self.assertRegex(line, r"^── ●  Codex gpt-6.2-astra high ── ●  Claude Code default ─+$")
        self.assertEqual(looks, [(grey, True), (grey, False)])               # nobody working: grey; Codex bold
        self.assertEqual(seen["claude"][1], [(grey, False), (grey, True)])  # bold follows Tab
        (line, _), model = seen["model"]
        self.assertIn(f"●  Codex {model} high ──", line)                     # Tab+Down: at once
        self.assertNotIn("astra", line)
        line, looks = seen["working"]
        self.assertIn(f"●  Codex {model} high working 1s ──", line)
        self.assertEqual(looks[0][0], green)
        self.assertIn("working 2s", seen["later"][0])                       # live
        line, looks = seen["done"]
        self.assertNotIn("working", line)
        self.assertEqual(looks[0][0], grey)
        self.assertIn("⧉  Codex", seen["window"][0])
        self.assertEqual(seen["window"][1][0][0], "⧉")
        self.assertIn("●  Codex", seen["closed"][0])
        self.assertTrue(seen["closed"][0].startswith("── ●  Codex"))

    def test_it_stays_one_line_on_a_narrow_screen(self):
        # Step 26: never a second line; the effort goes first, then shorter names, then "+N".
        from ui.app import AgentsLine
        with Sandbox() as box:
            async def scenario(pilot, app):
                await pilot.pause(0.2)
                line = app.query_one(AgentsLine)
                return {width: [r.plain for r in line.lines(width)] for width in (146, 80, 40, 30, 18)}, app.current
            shapes, current = run(box, scenario)
        for rows in shapes.values():
            self.assertEqual(len(rows), 1)
        self.assertIn("gpt-6.2-astra high", shapes[146][0])
        self.assertIn("Claude Code", shapes[80][0])                          # two agents at 80: in full
        self.assertNotIn(" high", " ".join(shapes[40]))                      # the effort goes first
        self.assertIn("Claude", shapes[40][0])
        self.assertIn("+1", shapes[30][0])                                   # last: the rest as +N
        for width in (30, 18):
            self.assertIn("Codex" if current == "codex" else "Claude", shapes[width][0])   # never the selected one
        for width, rows in shapes.items():
            self.assertTrue(all(len(row) == width for row in rows), (width, rows))   # to the right edge


class UsageColours(unittest.TestCase):
    def test_the_bar_and_the_number_take_the_level_colour(self):
        from agents.base import Status
        from rich.console import Console
        from ui.items import footer_pieces
        from ui.theme import Glyphs
        console = Console(file=io.StringIO(), color_system="truecolor")
        seen = {}
        for percent in (1, 30, 50, 79, 80, 95):
            status = Status("codex", "Codex", True, "", [], [
                {"window": "7d", "percent": float(percent), "status": None, "resets_at": None, "reset": False,
                 "observed": 0, "plan": None, "source": "stream"}])
            text = footer_pieces(status, Glyphs(True), 1)
            bar_at = text.plain.index("▰")
            number_at = text.plain.index(f"{100 - percent}% left")
            colour = lambda at: colour_of(text.get_style_at_offset(console, at))
            seen[percent] = (colour(bar_at), colour(number_at), text.plain.count("▰"),
                             text.get_style_at_offset(console, 0).bold)
        from ui.theme import meta_style
        green, yellow, red = (colour_of(meta_style(n)) for n in ("green", "yellow", "red"))
        self.assertEqual({p: v[:2] for p, v in seen.items()},
                         {1: (green, green), 30: (green, green), 50: (green, green), 79: (green, green),
                          80: (yellow, yellow), 95: (red, red)})
        self.assertEqual(seen[1][2], 10)                                      # 99% left rounds to ten cells
        self.assertTrue(all(v[3] for v in seen.values()))                    # the name bold


class NoNoteInAReply(unittest.TestCase):
    def test_changing_a_model_while_a_reply_runs_puts_no_note_in_that_reply(self):
        with Sandbox(FAKE_DELAY="0.03") as box:
            async def scenario(pilot, app):
                from test_app import until
                from ui.items import Line
                await to(pilot, app, "claude")
                await send(pilot, app, "explain [fake:slow]")
                await until(pilot, lambda: app.busy_since is not None)
                await to(pilot, app, "codex")
                await pilot.press("tab")
                await pilot.pause(0.05)
                await pilot.press("down")
                await pilot.pause(0.3)
                in_block = [w.text.plain for block in app.query("ReplyBlock") for w in block.query(Line)]
                from test_app import agents_row
                return in_block, agents_row(plain_screen(app)), app.next_model("codex")[0]
            in_block, row, model = run(box, scenario)
        self.assertFalse([t for t in in_block if "Model for" in t])
        self.assertIn(f"●  Codex {model}", row)                                # shown at once instead


class ContextReadings(unittest.TestCase):
    def test_codex_reads_its_rollout_tail_and_says_nothing_for_an_odd_file(self):
        import json
        import tempfile
        import agents
        with tempfile.TemporaryDirectory() as home, Sandbox(CODEX_HOME=home):
            session = "019a0000-0000-7000-8000-000000000001"
            folder = Path(home) / "sessions" / "2026" / "11" / "24"
            folder.mkdir(parents=True)
            path = folder / f"rollout-2026-11-24T10-00-00-{session}.jsonl"
            line = {"timestamp": "2026-11-24T10:00:01.000Z", "type": "event_msg", "payload": {
                "type": "token_count", "info": {
                    "total_token_usage": {"input_tokens": 90000, "cached_input_tokens": 80000, "output_tokens": 500},
                    "last_token_usage": {"input_tokens": 27104, "cached_input_tokens": 26880, "output_tokens": 93},
                    "model_context_window": 258400}, "rate_limits": None}}
            path.write_text('{"type":"session_meta","payload":{}}\n' + json.dumps(line) + "\n"
                            + '{"type":"event_msg","payload":{"type":"agent_message","message":"hi"}}\n')
            codex = agents.get("codex")
            self.assertEqual(codex.read_context(session), (27104, 258400))
            path.write_text("not json\n{\"type\":\"event_msg\",\"payload\":{\"type\":\"token_count\",\"info\":null}}\n")
            self.assertIsNone(codex.read_context(session))
            self.assertIsNone(codex.read_context("019a0000-0000-7000-8000-000000000999"))

    def test_short_numbers(self):
        from ui.app import tokens_short
        self.assertEqual([tokens_short(n) for n in (27104, 258400, 1000000, 1200000, 512)],
                         ["27k", "258k", "1M", "1.2M", "512"])


if __name__ == "__main__":
    unittest.main()
