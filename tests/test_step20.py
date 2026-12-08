"""Step 20: fixes from a hands-on tester. Fakes only; timing through the app where it matters."""
import io
import sys
import tempfile
import time
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
sys.path.insert(0, str(Path(__file__).resolve().parent))

from helpers import Sandbox  # noqa: E402
from test_app import agents_row, plain_screen, until  # noqa: E402
from test_step16 import run, send, settle, to, turns  # noqa: E402


def said(app):
    from ui.items import Line
    return [w.text.plain for w in app.query(Line)]


def in_blocks(app):
    from ui.items import Line
    return [w.text.plain for block in app.query("ReplyBlock") for w in block.query(Line)]


class TapThenType(unittest.TestCase):
    def test_tab_then_quick_typing_and_enter_goes_to_the_other_agent(self):
        with Sandbox() as box:
            async def scenario(pilot, app):
                await to(pilot, app, "codex")
                await pilot.press("tab")
                await pilot.pause(0.08)                              # well before the tap would act
                await pilot.press(*"hi there", "enter")
                await settle(pilot, app, 1)
                return app.current
            current = run(box, scenario)
            self.assertEqual(current, "claude")
            self.assertEqual([(a, p) for a, _, p in turns(box)], [("claude", "hi there")])

    def test_an_arrow_after_two_seconds_returns_to_input_history(self):
        with Sandbox() as box:
            async def scenario(pilot, app):
                await to(pilot, app, "codex")
                app.composer.set_value("older line")
                await pilot.press("enter")
                await settle(pilot, app, 1)
                await to(pilot, app, "codex")
                seen = {}
                await pilot.press("tab")                              # a tap ...
                await pilot.pause(2.1)
                await pilot.press("up")                               # after the tap has settled: plain Up
                await pilot.pause(0.2)
                seen["late up"] = (app.current, app.panes["claude"].ws.model(), app.composer.text)
                app.composer.set_value("")
                await to(pilot, app, "codex")
                await pilot.press("tab")                              # held: repeats every 30 ms
                await pilot.pause(0.45)
                end = time.monotonic() + 1.5
                while time.monotonic() < end:
                    await pilot.press("tab")
                    await pilot.pause(0.03)
                await pilot.press("down")
                await pilot.pause(0.2)
                seen["held down"] = (app.agent_of(app.current), app.ws.model())
                return seen
            seen = run(box, scenario)
        current, claude_model, typed = seen["late up"]
        self.assertEqual(current, "claude")                          # the tap selected the other agent
        self.assertIsNone(claude_model)                              # no model changed
        self.assertEqual(typed, "older line")                        # Up recalled the last input
        current, codex_model = seen["held down"]
        self.assertEqual(current, "codex")
        self.assertTrue(codex_model)                                 # a held Tab + Down: Codex's model


class EscTakeBack(unittest.TestCase):
    def test_esc_with_text_in_the_input_keeps_the_waiting_message(self):
        with Sandbox() as box:
            async def scenario(pilot, app):
                await to(pilot, app, "claude")
                await send(pilot, app, "wait [fake:hang]")
                await until(pilot, lambda: app.ws.turn is not None)
                await send(pilot, app, "second")
                app.composer.set_value("draft")
                await pilot.press("escape")                          # two single taps (part 3: a quick double
                await pilot.pause(0.6)                               # tap clears the input)
                await pilot.press("escape")
                await pilot.pause(0.6)
                first = (list(app.queue), app.composer.text, app.ws.busy, said(app))
                app.composer.set_value("")
                await pilot.press("escape")                           # empty input: taken back
                await pilot.pause(0.2)
                second = (list(app.queue), app.composer.text)
                app.composer.set_value("")
                await pilot.press("escape")                           # nothing waits: stops the reply
                await until(pilot, lambda: not app.ws.busy, timeout=15)
                return first, second
            first, second = run(box, scenario)
        queue, text, busy, notes = first
        self.assertEqual((queue, text, busy), ([("claude", "second")], "draft", True))
        self.assertEqual(notes.count("Clear the input to take back a waiting message."), 1)
        self.assertEqual(second, ([], "second"))


class Lines(unittest.TestCase):
    def test_a_reply_that_fails_early_still_ends_with_its_red_line(self):
        for mode in ("exit", "stderr"):
            with self.subTest(mode=mode), Sandbox() as box:
                async def scenario(pilot, app):
                    from ui.items import Line
                    await to(pilot, app, "claude")
                    await send(pilot, app, f"go [fake:{mode}]")
                    await settle(pilot, app, 1)
                    block = list(app.query("ReplyBlock"))[-1]
                    last = block.children[-1]
                    return isinstance(last, Line) and last.glyph.plain + last.text.plain, \
                        isinstance(last, Line) and last.glyph.style
                text, style = run(box, scenario)
                from ui.theme import meta_style
                self.assertRegex(text, r"^ ●  Claude Code  (\S+( [\d.]+)?  )?failed [\d.]+s")
                self.assertEqual(style.color, meta_style("red").color)

    def test_the_default_model_is_named_and_kept(self):
        with Sandbox() as box:
            async def scenario(pilot, app):
                await to(pilot, app, "claude")
                await pilot.pause(0.2)
                before = (agents_row(plain_screen(app)), app.shown_model("claude"))
                await send(pilot, app, "hello")                       # reports claude-haiku-5-5
                await settle(pilot, app, 1)
                after = (agents_row(plain_screen(app)), app.shown_model("claude"))
                names = []
                for _ in range(5):                                    # Tab+Down round the list
                    await pilot.press("tab")
                    await pilot.pause(0.05)
                    await pilot.press("down")
                    await pilot.pause(0.15)
                    names.append(app.shown_model("claude"))
                    await pilot.press("escape")
                return before, after, names
            (row, shown), (row_after, shown_after), names = run(box, scenario)
        self.assertIn("●  Claude Code default", row)                 # never blank
        self.assertEqual(shown, "default")
        self.assertIn("●  Claude Code default · haiku 5.5", row_after)  # what it said, kept
        self.assertEqual(shown_after, "haiku 5.5")                    # step 29: family and version
        self.assertNotIn("", names)
        self.assertIn("haiku 5.5", names)                             # the default entry, named

    def test_a_running_reply_keeps_the_model_it_started_with(self):
        with Sandbox(FAKE_DELAY="0.03") as box:
            async def scenario(pilot, app):
                from ui.app import RunningLine
                await to(pilot, app, "codex")
                await send(pilot, app, "explain [fake:slow]")
                await until(pilot, lambda: app.busy_since is not None)
                await pilot.pause(0.5)
                await pilot.press("tab")
                await pilot.pause(0.05)
                await pilot.press("down")                             # a new model while it runs
                await pilot.pause(0.3)
                running = list(app.query(RunningLine))[0].render().plain
                row = agents_row(plain_screen(app))
                await settle(pilot, app, 1)
                return running, row, agents_row(plain_screen(app)), app.ws.model()
            running, row, after, chosen = run(box, scenario)
        self.assertIn("gpt-6.2-astra", running)                       # the reply's own model
        self.assertIn("●  Codex gpt-6.2-astra", row)
        self.assertIn(f"●  Codex {chosen}", after)                    # the new choice: its own entry
        self.assertNotEqual(chosen, "gpt-6.2-astra")


class AfterTheBlock(unittest.TestCase):
    def test_commands_during_a_reply_go_after_its_block_and_the_view_follows(self):
        with Sandbox(FAKE_DELAY="0.03") as box:
            async def scenario(pilot, app):
                await to(pilot, app, "claude")
                await send(pilot, app, "explain [fake:slow]")
                await until(pilot, lambda: app.busy_since is not None)
                await pilot.pause(0.4)
                app.transcript.scroll_home(animate=False)            # scrolled up ...
                await send(pilot, app, "/help")                       # ... a command brings the view down
                await pilot.pause(0.4)
                at_bottom = app.transcript.scroll_y >= app.transcript.max_scroll_y - 1
                await send(pilot, app, "/usage")
                await pilot.press("tab", "right")                     # Claude Code is replying: refused
                await pilot.pause(0.5)
                inside = in_blocks(app)
                await settle(pilot, app, 1)
                children = list(app.transcript.children)
                kinds = [type(w).__name__ for w in children]
                return inside, at_bottom, kinds
            inside, at_bottom, kinds = run(box, scenario)
        self.assertFalse([t for t in inside if "keys" in t or "usage" in t or "is running" in t], inside)
        self.assertTrue(at_bottom)
        block = kinds.index("ReplyBlock")
        # What was said meanwhile is outside the block, above the running exchange (step 21: a
        # running exchange always sits at the bottom).
        self.assertIn("Line", kinds[:block])


class Trust(unittest.TestCase):
    def test_no_band_for_a_message_that_was_not_sent_and_one_when_it_goes(self):
        # Step 27: it waits for Claude Code's own OK; its band appears when it really goes out.
        import json
        with Sandbox(trusted=False) as box:
            (box.workspace / ".claude").mkdir()
            (box.workspace / ".claude" / "settings.json").write_text(json.dumps({"model": "x"}))

            async def scenario(pilot, app):
                from ui.items import UserMessage
                await to(pilot, app, "claude")
                await send(pilot, app, "hello")
                await until(pilot, lambda: app.queue, timeout=20)             # it waits
                bands = len(app.query(UserMessage))
                await pilot.press("escape")                                   # taken back
                (box.claude_home / ".claude.json").write_text(json.dumps(     # answered in its window
                    {"projects": {str(box.workspace.resolve()): {"hasTrustDialogAccepted": True}}}))
                await pilot.press("enter")                                    # the message, now sent
                await settle(pilot, app, 1)
                return bands, [m.text for m in app.query(UserMessage)]
            bands, after = run(box, scenario)
        self.assertEqual(bands, 0)
        self.assertEqual(after, ["hello"])

    def test_trust_in_a_trusted_folder_says_so_and_asks_nothing(self):
        import json
        with Sandbox() as box:                                        # the agents' own records trust it
            (box.workspace / ".claude").mkdir()                       # and it carries config
            (box.workspace / ".claude" / "settings.json").write_text(json.dumps({"model": "x"}))

            async def scenario(pilot, app):
                await send(pilot, app, "/trust")
                await pilot.pause(1.0)
                return plain_screen(app), app.chooser.is_open
            screen, asking = run(box, scenario)
        self.assertFalse(asking)
        self.assertIn("Claude Code: trusts this folder · loads .claude/settings.json", screen)
        self.assertIn("Codex: trusts this folder", screen)


class WaitingRows(unittest.TestCase):
    def test_up_to_four_rows_numbered_as_places_with_one_heading(self):
        # Codex refuses a send into its reply here, so the messages pile up in the waiting line.
        with Sandbox(FAKE_NO_STEER="1") as box:
            async def scenario(pilot, app):
                await to(pilot, app, "codex")
                await send(pilot, app, "wait [fake:hang]")
                await until(pilot, lambda: app.ws.turn is not None)
                shapes = {}
                for number in range(1, 8):
                    await send(pilot, app, f"message {number}")
                    if number in (6, 7):
                        await pilot.pause(0.2)
                        rows = plain_screen(app).splitlines()
                        shapes[number] = [r for r in rows if "→ Codex" in r and "message" in r
                                          or "more waiting" in r]
                await pilot.press("ctrl+c")
                await until(pilot, lambda: not app.ws.busy, timeout=15)
                return shapes
            shapes = run(box, scenario)
        six = shapes[6]
        self.assertEqual(len(six), 4)                               # past four: the three oldest and one summary
        self.assertRegex(six[0], r"^  waiting  Codex 1  message 1 +→ Codex")
        self.assertRegex(six[2], r"^ {11}Codex 3  message 3 +→ Codex")
        self.assertIn("+3 more waiting", six[-1])
        self.assertEqual(sum(row.startswith("  waiting") for row in six), 1)   # one heading, not a count
        seven = shapes[7]
        self.assertEqual(len(seven), 4)
        self.assertIn("+4 more waiting", seven[-1])


class Help(unittest.TestCase):
    def test_help_is_plain(self):
        with Sandbox() as box:
            async def scenario(pilot, app):
                return app.help_text()[0].plain
            text = run(box, scenario)
        for word in ("turns via", "stream-json", "app-server", "XFRAME_", "NO_COLOR", "environment"):
            self.assertNotIn(word, text)
        self.assertIn("open Codex in its own window", text)


class OwnWindowKeys(unittest.TestCase):
    def test_ctrl_t_and_native_open_the_own_window_and_xframe_stays(self):
        from test_step17 import Window
        with tempfile.TemporaryDirectory() as folder:
            window = Window(folder)
            with Sandbox(**window.env()) as box:
                async def scenario(pilot, app):
                    await to(pilot, app, "codex")
                    await pilot.press("ctrl+t")
                    await until(pilot, lambda: "codex" in app.windows, timeout=20)
                    await until(pilot, lambda: "FAKE CODEX INTERACTIVE" in window.screen(), timeout=20)
                    await to(pilot, app, "claude")
                    await send(pilot, app, "/native")
                    await until(pilot, lambda: "claude" in app.windows, timeout=20)
                    await pilot.pause(0.5)
                    seen = len(window.calls()), agents_row(plain_screen(app))
                    for _ in range(2):                               # one window closes per signal
                        count = len(app.windows)
                        window.close()
                        await until(pilot, lambda: len(app.windows) < count, timeout=30)
                    return seen
                calls, row = run(box, scenario)
        self.assertEqual(calls, 2)
        self.assertIn("⧉  Codex", row)
        self.assertIn("⧉  Claude Code", row)

    def test_no_in_place_takeover_is_left_and_the_tip_says_the_keys(self):
        import ui.app
        from ui import banners
        self.assertFalse(hasattr(ui.app.XframeApp, "native_handoff"))
        tips = " ".join(banners.TIPS if hasattr(banners, "TIPS") else [banners.tip() for _ in range(50)])
        self.assertNotIn("ctrl+t opens the agent's own terminal", tips)


if __name__ == "__main__":
    unittest.main()
