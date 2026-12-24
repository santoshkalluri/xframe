#!/usr/bin/env python3
"""SVG pictures to PNG, and frames.json to demo.gif. Needs playwright with Chromium, and ffmpeg.

    python3 tools/demo/render.py DIR
"""
import json
from pathlib import Path
import re
import subprocess
import sys
import tempfile

from playwright.sync_api import sync_playwright

folder = Path(sys.argv[1]).resolve()
STYLE = "<style>html,body{margin:0;background:transparent}svg{display:block}</style>"


def size(svg):
    width, height = re.search(r'viewBox="0 0 ([\d.]+) ([\d.]+)"', svg).groups()
    return round(float(width)), round(float(height))


with sync_playwright() as pw, tempfile.TemporaryDirectory() as tmp:
    browser = pw.chromium.launch()

    def shoot(page, svg, path, clear):
        page.set_content((STYLE if clear else STYLE.replace("transparent", "#282A36")) + svg)
        page.evaluate("document.fonts.ready")
        page.screenshot(path=str(path), omit_background=clear)

    pictures = sorted(folder.glob("*.svg"))
    width, height = size(pictures[0].read_text())
    sharp = browser.new_page(viewport={"width": width, "height": height}, device_scale_factor=1.5)
    for path in pictures:
        shoot(sharp, path.read_text(), path.with_suffix(".png"), True)
    if (folder / "frames.json").exists():
        page = browser.new_page(viewport={"width": width, "height": height})
        listing = []
        frames = json.loads((folder / "frames.json").read_text())
        for number, (seconds, svg) in enumerate(frames):
            shoot(page, svg, Path(tmp) / f"{number:04}.png", False)
            listing.append(f"file '{tmp}/{number:04}.png'\nduration {seconds:.2f}\n")
        listing.append(f"file '{tmp}/{len(frames) - 1:04}.png'\n")
        (Path(tmp) / "list").write_text("".join(listing))
        subprocess.run(["ffmpeg", "-v", "error", "-y", "-f", "concat", "-safe", "0", "-i", f"{tmp}/list", "-vf",
                        "fps=12,scale=960:-1:flags=lanczos,split[a][b];[a]palettegen=max_colors=96[p];"
                        "[b][p]paletteuse=dither=none:diff_mode=rectangle", str(folder / "demo.gif")], check=True)
