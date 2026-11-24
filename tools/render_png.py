#!/usr/bin/env python3
"""Render ANSI screen captures to PNG through xterm.js in headless Chrome.

xterm.js with its canvas renderer draws box and block characters as real
cells, like VTE does, so the wordmark looks the way it does in a terminal.

Usage: python3 tools/render_png.py JOBS.json
JOBS.json: [{"ansi": path, "cols": 120, "rows": 34, "theme": "aubergine", "out": path}, ...]
Needs XTERM_DIR pointing at an unpacked @xterm/xterm 5.5 package that also
holds lib/addon-canvas.js (@xterm/addon-canvas 0.7) and lib/addon-unicode11.js
(@xterm/addon-unicode11 0.8), and the Python
playwright package with its Chromium.
"""

import json
import os
from pathlib import Path
import sys

from playwright.sync_api import sync_playwright

TANGO = ["#2E3436", "#CC0000", "#4E9A06", "#C4A000", "#3465A4", "#75507B", "#06989A", "#D3D7CF",
         "#555753", "#EF2929", "#8AE234", "#FCE94F", "#729FCF", "#AD7FA8", "#34E2E2", "#EEEEEC"]
NAMES = ["black", "red", "green", "yellow", "blue", "magenta", "cyan", "white"]
THEMES = {
    # Ubuntu's terminal profile: aubergine background, Tango palette.
    "aubergine": {"background": "#300A24", "foreground": "#FFFFFF"},
    "black": {"background": "#000000", "foreground": "#D3D7CF"},
    "light": {"background": "#FFFFFF", "foreground": "#171421"},
}


def theme(name):
    colors = dict(THEMES[name])
    for index, color in enumerate(TANGO):
        key = NAMES[index % 8]
        colors[("bright" + key.capitalize()) if index >= 8 else key] = color
    colors["cursor"] = colors["foreground"]
    return colors


def main():
    jobs = json.loads(Path(sys.argv[1]).read_text())
    base = Path(os.environ["XTERM_DIR"])
    css = (base / "css/xterm.css").read_text()
    script = "\n".join((base / "lib" / name).read_text()
                       for name in ("xterm.js", "addon-canvas.js", "addon-unicode11.js"))
    with sync_playwright() as pw:
        browser = pw.chromium.launch()
        for job in jobs:
            page = browser.new_page(device_scale_factor=1)
            colors = theme(job["theme"])
            with open(job["ansi"], newline="") as handle:     # keep \r\n as written
                raw = handle.read()
            data = "\x1b[?25l" + raw.replace("\r\n", "\n").replace("\n", "\r\n")
            html = f"""<!doctype html><html><head><meta charset="utf-8"><style>{css}
            html, body {{ margin: 0; background: {colors['background']}; }}
            #frame {{ padding: 14px 16px; width: 4000px; }}
            </style></head><body><div id="frame"><div id="t"></div></div>
            <script>{script}</script>
            <script>
            const term = new Terminal({{cols: {job['cols']}, rows: {job['rows']}, theme: {json.dumps(colors)},
                fontFamily: "'DejaVu Sans Mono', monospace", fontSize: 15, lineHeight: 1.0,
                drawBoldTextInBrightColors: false, cursorBlink: false, allowProposedApi: true,
                scrollback: 0}});
            term.open(document.getElementById('t'));
            term.loadAddon(new CanvasAddon.CanvasAddon());
            term.loadAddon(new Unicode11Addon.Unicode11Addon());
            term.unicode.activeVersion = '11';     // the widths modern terminals (VTE) use
            term.write({json.dumps(data)}, () => {{ window.rendered = true; }});
            </script></body></html>"""
            page.set_content(html)
            page.wait_for_function("window.rendered === true")
            page.wait_for_timeout(150)
            box = page.locator(".xterm-screen").bounding_box()
            page.set_viewport_size({"width": int(box["x"] + box["width"] + 40),
                                    "height": int(box["y"] + box["height"] + 40)})
            page.screenshot(path=job["out"], clip={"x": box["x"] - 16, "y": box["y"] - 14,
                                                   "width": box["width"] + 32,
                                                   "height": box["height"] + 28})
            page.close()
            print(job["out"])
        browser.close()


if __name__ == "__main__":
    main()
