"""The opening (step 12 design): the pre-rendered "[X]FRAME" logo plays in the banner area and
its last frame stays; the solid banner where truecolor or a dark background is missing. The
facts block and one tip (step 11) stay."""

import asyncio
import os
import re
import subprocess
import sys
import unittest
from unittest import mock

from helpers import ROOT, Sandbox

from test_app import ready, until  # noqa: E402
from ui import banners  # noqa: E402

TIP = "tab+left or tab+right opens an agent in its own window"
TRUECOLOR = {"COLORTERM": "truecolor"}


def welcome_text(app):
    return app.welcome.render().plain


def run_app(box, scenario, animated=True, size=(120, 34)):
    from ui.app import XframeApp

    async def main():
        if animated:
            os.environ.pop("XFRAME_NO_ANIMATION", None)
        else:
            os.environ["XFRAME_NO_ANIMATION"] = "1"
        with mock.patch.object(banners, "tip", lambda rng=None: TIP):
            app = XframeApp(box.db, box.workspace)
            async with app.run_test(size=size) as pilot:
                await ready(pilot, app)
                return await scenario(pilot, app)
    return asyncio.run(main())


class Opening(unittest.TestCase):
    def test_any_key_skips_and_is_kept(self):
        with Sandbox(**TRUECOLOR) as box:
            async def scenario(pilot, app):
                playing = app.welcome.intro is not None
                await pilot.press("h", "i")
                await pilot.pause(0.1)
                return playing, app.welcome.intro, app.composer.text
            playing, intro, typed = run_app(box, scenario)
            self.assertTrue(playing, "the opening was not playing when the keys came")
            self.assertIsNone(intro)                          # skipped at once
            self.assertEqual(typed, "hi")                     # and the keys are in the input

    def test_the_end_is_exactly_the_static_welcome(self):
        for size in ((120, 34), (80, 24)):
            with self.subTest(size=size):
                async def settled(pilot, app):
                    await until(pilot, lambda: app.welcome.intro is None and all(
                        s.state != "checking" for s in app.welcome.facts["agents"]), timeout=30)
                    await pilot.pause(0.3)
                    return app.welcome.render(), welcome_text(app)
                with Sandbox(**TRUECOLOR) as box:
                    animated, animated_plain = run_app(box, settled, size=size)
                with Sandbox(**TRUECOLOR) as box:
                    static, static_plain = run_app(box, settled, animated=False, size=size)
                clean = lambda text: re.sub(r"\S*work\b", "W", text)   # noqa: E731  (temp folder names)
                self.assertEqual(clean(animated_plain), clean(static_plain))
                self.assertEqual([s.style for s in animated.spans][:400], [s.style for s in static.spans][:400])
                self.assertIn("▀", static_plain)                             # the logo, not the solid banner
                self.assertIn("Claude Code and Codex. One window. One chat.", static_plain)
                self.assertIn(f"tip        {TIP}", static_plain)

    def test_where_the_logo_cannot_show_one_line_mark(self):
        for env in ({"COLORTERM": "", "TERM": "xterm"}, {"COLORTERM": "truecolor", "NO_COLOR": "1"},
                    {"COLORTERM": "truecolor", "XFRAME_ASCII": "1"},
                    {"COLORTERM": "truecolor", "XFRAME_COLORS": '{"fg": "#000000", "bg": "#ffffff"}'}):
            with self.subTest(env=env), Sandbox(**env) as box:
                async def scenario(pilot, app):
                    return app.welcome.intro, welcome_text(app)
                intro, text = run_app(box, scenario)
                self.assertIsNone(intro)
                self.assertEqual(text.splitlines()[0].strip(), "[X] FRAME")
                self.assertNotIn("██╗", text)                                # never the old block banner


class Sizes(unittest.TestCase):
    """Step 13: the set is chosen by width and height, the whole welcome fits, the first logo
    row is on screen, and the old block banner never shows."""
    CASES = {(146, 32): (46, 5), (124, 34): (46, 5), (100, 30): (46, 5), (80, 24): (46, 5), (64, 20): (46, 5),
             (50, 16): (40, 4), (50, 14): None, (40, 12): None}   # 5 rows from 20 screen rows, 4 from 14

    def look(self, size, long_lists=False, env=None):
        import tasks
        import sessions
        import time
        with Sandbox(**(env or TRUECOLOR)) as box:
            if long_lists:
                sessions.initialize(box.db)
                tasks.initialize(box.db)
                for index in range(6):
                    tasks.create(box.db, f"job number {index}", str(box.workspace), "claude")
                    box.db.execute("INSERT INTO agent_sessions(native_id, agent, workspace, title, updated) "
                                   "VALUES (?, 'claude', ?, ?, ?)",
                                   (f"0000000{index}-0000-4000-8000-000000000000",
                                    __import__("textsafe").path_key(str(box.workspace)), f"chat {index}", time.time()))
                box.db.commit()

            async def scenario(pilot, app):
                await until(pilot, lambda: all(s.state != "checking" for s in app.welcome.facts["agents"]), timeout=30)
                await pilot.pause(0.3)
                logo = app.welcome.logo()
                from test_app import plain_screen
                return ((logo.width, logo.rows) if logo else None), plain_screen(app), \
                    [line.plain for line in (logo.still() if logo else [])]
            return run_app(box, scenario, animated=False, size=size)

    def test_every_size(self):
        for size, expected in self.CASES.items():
            with self.subTest(size=size):
                chosen, screen, still = self.look(size)
                self.assertEqual(chosen, expected)
                self.assertNotIn("██╗", screen)
                if still:
                    top = next(line for line in still if line.strip())
                    self.assertIn(top.rstrip(), screen)                       # the first logo row is on screen
                else:
                    self.assertIn("[X] FRAME", screen)

    def test_long_lists_at_80x24(self):
        chosen, screen, still = self.look((80, 24), long_lists=True)
        self.assertEqual(chosen, (46, 5))
        self.assertIn(next(line for line in still if line.strip()).rstrip(), screen)
        self.assertNotIn("██╗", screen)


class LogoData(unittest.TestCase):
    def test_the_app_ships_the_same_frames_as_the_tools(self):
        self.assertEqual((ROOT / "tools/opening/opening.bin").read_bytes(), (ROOT / "ui/data/opening.bin").read_bytes())

    def test_unknown_background_has_no_glow_and_no_box(self):
        """No background answer: a stored colour hiding less than half the background is left
        out (no guessed mixing): those cells carry no background colour, and a cell with nothing
        strong in it is a plain space."""
        from ui import opening
        with mock.patch.dict(os.environ, {"XFRAME_COLORS": ""}):
            self.assertIsNone(opening.background())
            for columns in (120, 80):
                frames = opening.Frames(opening.choose(columns))
                raw, rows, cols = frames.raw(), frames.rows, frames.width
                still = frames.still()
                base = (frames.count - 1) * rows * cols * 9
                for row in range(rows):
                    cells = []
                    for span_text, style in ((seg.text, seg.style) for seg in still[row].render(__import__("rich.console").console.Console())):
                        cells.extend((ch, style) for ch in span_text)
                    for col in range(cols):
                        o = base + (row * cols + col) * 9
                        fg_a, bg_a, pattern = raw[o + 4], raw[o + 8], raw[o]
                        char, style = cells[col]
                        if bg_a < 128:
                            self.assertTrue(style is None or style.bgcolor is None, (columns, row, col))
                        if (pattern == 0 or fg_a < 128) and bg_a < 128:
                            self.assertEqual(char, " ")
                            self.assertTrue(style is None or (style.color is None and style.bgcolor is None))


class NoBuildToolsAtRunTime(unittest.TestCase):
    def test_the_app_never_imports_pil_or_numpy(self):
        code = ("import sys; sys.path.insert(0, %r); sys.modules['PIL'] = None; sys.modules['numpy'] = None\n"
                "import ui.app, ui.opening, ui.intro\n"
                "from ui import opening\n"
                "frames = opening.Frames(opening.choose(120)); frames.build(); print(len(frames.texts))" % str(ROOT))
        out = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True, timeout=60)
        self.assertEqual(out.returncode, 0, out.stderr)
        self.assertGreater(int(out.stdout.strip()), 10)
        for path in (ROOT / "ui").rglob("*.py"):
            text = path.read_text()
            self.assertNotRegex(text, r"^\s*(import|from)\s+(PIL|numpy)\b", path)


class Tips(unittest.TestCase):
    def test_every_tip_names_a_real_command_or_key(self):
        from ui.app import ALIASES, COMMANDS, HIDDEN, agent_commands
        with Sandbox() as box:
            async def scenario(pilot, app):
                return app.help_text()[0]
            help_text = run_app(box, scenario, animated=False)
        commands = {name for name, _, _ in COMMANDS} | set(ALIASES) | set(agent_commands()) | set(HIDDEN)
        keys = {"ctrl+t", "ctrl+j", "esc", "ctrl+c", "ctrl+d", "enter", "backspace", "//text", "tab"}
        self.assertGreaterEqual(len(banners.TIPS), 12)
        for tip in banners.TIPS:
            named = re.findall(r"(?<![\w/])/[a-z]+", tip)
            pressed = [k for k in keys if k in tip]
            self.assertTrue(named or pressed, tip)
            for command in named:
                self.assertIn(command, commands, tip)
            for key in pressed:
                if key not in ("backspace",):
                    self.assertIn(key, help_text, tip)              # the key is one /help lists


if __name__ == "__main__":
    unittest.main()
