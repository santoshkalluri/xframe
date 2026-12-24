#!/usr/bin/env python3
"""Make the README pictures: the real window, a real small project, scripted agents (demo_agent.py).

    .venv/bin/python tools/demo/pictures.py [OUTDIR]      # writes NAME.svg and frames.json
    python3 tools/demo/render.py OUTDIR                   # SVG to PNG and demo.gif (playwright, ffmpeg)

Everything happens in a temporary home folder. No real agent is started and no plan is used.
"""
import asyncio
import io
import json
import os
from pathlib import Path
import sqlite3
import sys
import tempfile
import time

ROOT = Path(__file__).resolve().parents[2]
OUT = Path(sys.argv[1] if len(sys.argv) > 1 else ROOT / "docs/images").resolve()
HOME = Path(tempfile.mkdtemp(prefix="xframe-demo-"))
SHOP = HOME / "shop"
for folder in (SHOP, HOME / "cc", HOME / "cx", HOME / "state", OUT):
    folder.mkdir(parents=True, exist_ok=True)
(SHOP / "cart.py").write_text('"""The shopping cart."""\n\n\ndef total(prices, discount=0):\n    result = 0\n'
                              "    for price in prices:\n        result += price - discount\n    return result\n")
(SHOP / "test_cart.py").write_text(
    "import unittest\n\nfrom cart import total\n\n\nclass Cart(unittest.TestCase):\n"
    "    def test_plain(self):\n        self.assertEqual(total([10, 20]), 30)\n\n"
    "    def test_empty(self):\n        self.assertEqual(total([]), 0)\n\n"
    "    def test_discount_once(self):\n        self.assertEqual(total([10, 20], discount=5), 25)\n\n\n"
    'if __name__ == "__main__":\n    unittest.main()\n')
(HOME / "cc/.claude.json").write_text(json.dumps({"projects": {str(SHOP): {"hasTrustDialogAccepted": True}}}))
(HOME / "cx/config.toml").write_text(f'[projects."{SHOP}"]\ntrust_level = "trusted"\n')
os.environ.update(HOME=str(HOME), CLAUDE_CONFIG_DIR=str(HOME / "cc"), CODEX_HOME=str(HOME / "cx"),
                  XFRAME_STATE_DIR=str(HOME / "state"), FAKE_STATE=str(HOME / "fake"), FAKE_DELAY="0.01",
                  XFRAME_NO_ANIMATION="1", COLORTERM="truecolor", XFRAME_NO_DISK="1",
                  XFRAME_NO_NOTICE="1", XFRAME_NO_VOICE="1",
                  PATH=str(ROOT / "tools/demo") + os.pathsep + "/usr/bin:/bin")
sys.path[:0] = [str(ROOT), str(ROOT / "tools")]
from palettes import PALETTES, reported  # noqa: E402
THEME = "dracula"
os.environ["XFRAME_COLORS"] = json.dumps(reported(THEME))
os.chdir(SHOP)
import history  # noqa: E402
import sessions  # noqa: E402
import tasks  # noqa: E402
import usage  # noqa: E402
from rich.color import Color  # noqa: E402
from rich.console import Console  # noqa: E402
from rich.terminal_theme import TerminalTheme  # noqa: E402
from ui.app import XframeApp  # noqa: E402


def picture(app):
    """The window as an SVG in the theme's own colours."""
    rgb = [tuple(Color.parse(c).triplet) for c in PALETTES[THEME]["ansi"]]
    theme = TerminalTheme(tuple(Color.parse(PALETTES[THEME]["bg"]).triplet),
                          tuple(Color.parse(PALETTES[THEME]["fg"]).triplet), rgb[:8], rgb[8:])
    width, height = app.size
    console = Console(width=width, height=height, file=io.StringIO(), force_terminal=True,
                      color_system="truecolor", record=True, legacy_windows=False, safe_box=False)
    console.print(app.screen._compositor.render_update(full=True))
    return console.export_svg(title="xframe", theme=theme, unique_id="xframe")


async def until(pilot, check, seconds=20):
    end = time.monotonic() + seconds
    while time.monotonic() < end:
        await pilot.pause(0.05)
        if check():
            return
    raise TimeoutError


async def main():
    db = sqlite3.connect(HOME / "state.db")
    db.row_factory = sqlite3.Row
    for part in (sessions, tasks, history):
        part.initialize(db)
    sessions.migrate_conversations(db)
    usage.initialize(db)
    usage.store(db, "claude", [{"window": "7d", "percent": 34.0, "resets_at": time.time() + 3 * 86400,
                                "status": "allowed", "plan": None}], "stream")
    app = XframeApp(db, SHOP)
    frames = []                             # [seconds shown, svg]

    def frame(seconds):
        svg = picture(app)
        if frames and frames[-1][1] == svg:
            frames[-1][0] += seconds
        else:
            frames.append([seconds, svg])

    def save(name):
        (OUT / f"{name}.svg").write_text(picture(app))
        print("saved", name)

    async with app.run_test(size=(104, 34)) as pilot:
        async def say(text, *, hold, typed=True):
            """Type it, send it, and film until the reply is complete."""
            for end in range(3, len(text) + 3, 3) if typed else ():
                app.composer.set_value(text[:end])
                await pilot.pause(0.01)
                frame(0.07)
            app.composer.set_value(text)
            await pilot.pause(0.05)
            frame(0.6)
            done = app.turns_finished
            await pilot.press("enter")
            end = time.monotonic() + 30
            while not (app.turns_finished > done and not app.ws.busy):
                assert time.monotonic() < end, "the reply did not finish"
                await pilot.pause(0.12)
                frame(0.12)
            await pilot.pause(1.2)
            frame(hold)

        await until(pilot, lambda: app.welcome.agents is not None)
        app.ws.set_agent("claude")
        await pilot.pause(1.5)
        save("welcome")
        frame(1.2)
        await say("The cart total is wrong when there is a discount. Please fix it.", hold=2.5)
        save("fix")
        await say("/review", hold=4)
        save("review")
        await say("/review revise", hold=4)
        save("revise")
        (OUT / "frames.json").write_text(json.dumps(frames))
        print("frames", len(frames), "seconds", round(sum(f[0] for f in frames), 1))
        for name, text in (("evidence", "/evidence"), ("find", "/find discount")):
            app.composer.set_value(text)
            await pilot.press("enter")
            await pilot.pause(1.2)
            save(name)
            await pilot.press("escape")
        app.composer.set_value("/")
        await pilot.pause(0.6)
        save("commands")


asyncio.run(main())
