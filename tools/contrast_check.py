#!/usr/bin/env python3
"""Contrast of every piece of text XFRAME draws, against what is behind it, by number.

    python3 tools/contrast_check.py PALETTE [--unreported]

Runs the app (fake agents) through its main screens as a terminal with that palette would
show them: the welcome block, a turn with tools, an error, a warning and the trust
question, /help, /usage, the status line and the input. By default the terminal reports
its colours (as termprobe reads them); --unreported is a terminal that answers nothing.
Every visible character's colour is worked out the way the terminal draws it (default
colour, palette slot, exact colour, dim as half way to the background, reverse) and its
WCAG contrast ratio with what is behind it is computed. Prints one JSON line:
{"palette", "reported", "base", "worst": [[ratio, text, style], ...], "failures": [...]}.
A failure: below 3:1 for any text, or below min(4.5, the theme's own text contrast) for
normal text. Run per palette in its own process (the theme is fixed at import).
"""

import asyncio
import json
import os
from pathlib import Path
import sys

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "tools"))
sys.path.insert(0, str(ROOT / "tests"))

from palettes import PALETTES, reported  # noqa: E402

NAME = sys.argv[1]
REPORTED = "--unreported" not in sys.argv
os.environ.pop("XFRAME_BACKGROUND", None)
os.environ.pop("COLORFGBG", None)
os.environ.pop("NO_COLOR", None)
if REPORTED:
    os.environ["XFRAME_COLORS"] = json.dumps(reported(NAME))
else:
    os.environ.pop("XFRAME_COLORS", None)
    os.environ["XFRAME_BACKGROUND"] = "dark"       # what termprobe falls back to


def _ch(color):
    return [int(color[i:i + 2], 16) for i in (1, 3, 5)]


def lum(color):
    lin = [c / 12.92 if c <= 0.03928 else ((c + 0.055) / 1.055) ** 2.4 for c in (v / 255 for v in _ch(color))]
    return 0.2126 * lin[0] + 0.7152 * lin[1] + 0.0722 * lin[2]


def ratio(a, b):
    high, low = sorted((lum(a), lum(b)), reverse=True)
    return (high + 0.05) / (low + 0.05)


def mix(a, b, t):
    return "#" + "".join(f"{round(x + (y - x) * t):02x}" for x, y in zip(_ch(a), _ch(b)))


def resolve(style, palette):
    """(text colour, background colour) as the terminal draws this style."""
    def one(color, default):
        if color is None or color.is_default:
            return default.lower()
        if color.number is not None and color.number < 16 and color.triplet is None:
            return palette["ansi"][color.number].lower()
        return color.get_truecolor().hex.lower()
    fg = one(style.color, palette["fg"])
    bg = one(style.bgcolor, palette["bg"])
    if style.reverse:
        fg, bg = bg, fg
    if style.dim:
        fg = mix(fg, bg, 0.5)          # how xterm.js and VTE draw faint text
    return fg, bg


def measure(app, palette, found):
    from rich.console import Console
    import io
    width, height = app.size
    console = Console(width=width, height=height, file=io.StringIO(), force_terminal=True,
                      color_system="truecolor", legacy_windows=False)
    for segment in console.render(app.screen._compositor.render_update(full=True)):
        if segment.control or not segment.text.strip() or segment.style is None:
            continue
        fg, bg = resolve(segment.style, palette)
        plain = (segment.style.color is None or segment.style.color.is_default) and not segment.style.dim
        found.append((round(ratio(fg, bg), 2), segment.text.strip()[:40], str(segment.style), plain))


async def scenes(found):
    from helpers import Sandbox
    from test_app import ready, until
    from ui.app import XframeApp
    palette = PALETTES[NAME]
    with Sandbox(trusted=False) as box:
        import time
        import usage
        usage.initialize(box.db)                # usage bars in every level: amber and a limit
        usage.store(box.db, "claude", [
            {"window": "7d", "percent": 85, "resets_at": time.time() + 86400, "status": "allowed", "plan": "max"},
            {"window": "5h", "percent": 100, "resets_at": time.time() + 3600, "status": "rejected", "plan": "max"}],
            "stream")
        app = XframeApp(box.db, box.workspace)
        async with app.run_test(size=(120, 40)) as pilot:
            await ready(pilot, app)
            await until(pilot, lambda: all(s.state != "checking" for s in app.welcome.facts["agents"]), timeout=60)
            await pilot.pause(1.0)
            measure(app, palette, found)                      # welcome (usage bars), status line, input
            finished = app.turns_finished
            app.composer.set_value("Show me the parser [fake:showcase]")
            await pilot.press("enter")
            await until(pilot, lambda: app.turns_finished > finished, timeout=30)
            await pilot.pause(0.3)
            measure(app, palette, found)                      # reply, tool rows, footer
            finished = app.turns_finished
            app.composer.set_value("crash [fake:exit]")
            await pilot.press("enter")
            await until(pilot, lambda: app.turns_finished > finished, timeout=30)
            await pilot.pause(0.3)
            measure(app, palette, found)                      # an error
            for command in ("/help", "/usage"):
                app.composer.set_value(command)
                await pilot.press("enter")
                await pilot.pause(0.5)
                measure(app, palette, found)
            (box.workspace / ".claude").mkdir()
            (box.workspace / ".claude" / "settings.json").write_text(json.dumps(
                {"hooks": {"Stop": [{"hooks": [{"type": "command", "command": "echo hi"}]}]}, "model": "x"}))
            app.composer.set_value("hello")
            await pilot.press("enter")
            await until(pilot, lambda: app.chooser.picker is not None, timeout=30)
            await pilot.pause(0.3)
            measure(app, palette, found)                      # warning, trust question, picker
    # Two frames of the opening: boot lines while the checks run, and the banner mid-decode.
    os.environ.pop("XFRAME_NO_ANIMATION", None)
    with Sandbox(trusted=False, XFRAME_BANNER="scan") as box:
        os.environ.pop("XFRAME_NO_ANIMATION", None)
        app = XframeApp(box.db, box.workspace)
        async with app.run_test(size=(120, 40)) as pilot:
            await ready(pilot, app)
            current = app.welcome.intro
            clock = [current.started]
            current.clock = lambda: clock[0]
            app.intro_timer.pause()
            await until(pilot, lambda: len(current.boot) >= 3, timeout=60)
            current.checks_done_at = None
            current.add("warn", "Codex", "not logged in")             # every mark colour
            current.add("fail", "Other", "cannot start")
            app.welcome.refresh()
            await pilot.pause(0.1)
            measure(app, palette, found)                              # boot lines
            current.checks_done_at = current.started
            clock[0] = current.started + 0.5
            app.welcome.refresh()
            await pilot.pause(0.1)
            measure(app, palette, found)                              # the decode sweep


def main():
    found = []
    asyncio.run(scenes(found))
    palette = PALETTES[NAME]
    base = ratio(palette["fg"].lower(), palette["bg"].lower())
    failures = [f for f in found if f[0] < 3.0 or (f[3] and f[0] < min(4.5, base) - 0.01)]
    worst = sorted(set(found))[:8]
    print(json.dumps({"palette": NAME, "reported": REPORTED, "base": round(base, 2), "worst": worst,
                      "failures": sorted(set(failures))[:40], "pieces": len(found)}))


if __name__ == "__main__":
    main()
