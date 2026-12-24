#!/usr/bin/env python3
"""Draw docs/images/architecture.svg and .png (the PNG step needs playwright with Chromium)."""
from html import escape
from pathlib import Path

OUT = Path(__file__).resolve().parents[2] / "docs/images"
ORANGE, CYAN, GREEN, VIOLET, GREY, TEXT = "#FFB86C", "#8BE9FD", "#50FA7B", "#BD93F9", "#9AA0B8", "#F8F8F2"
parts = []


def text(x, y, words, size=15, colour=TEXT, weight=400, anchor="middle", mono=False):
    family = "'DejaVu Sans Mono',monospace" if mono else "'Noto Sans','DejaVu Sans',sans-serif"
    parts.append(f'<text x="{x}" y="{y}" font-size="{size}" fill="{colour}" font-weight="{weight}" '
                 f'text-anchor="{anchor}" font-family="{family}">{escape(words)}</text>')


def box(x, y, w, h, title, lines=(), files="", colour=VIOLET):
    parts.append(f'<rect x="{x}" y="{y}" width="{w}" height="{h}" rx="12" fill="#343746" stroke="{colour}" '
                 'stroke-width="2"/>')
    middle, row = x + w / 2, y + 32
    text(middle, row, title, 19, colour, 700)
    for line in lines:
        row += 24
        text(middle, row, line, 15)
    if files:
        text(middle, y + h - 14, files, 12.5, GREY, mono=True)


def arrow(points, colour=GREY, both=False, dashed=False):
    path = "M" + " L".join(f"{x},{y}" for x, y in points)
    name = colour.strip("#")
    parts.append(f'<path d="{path}" fill="none" stroke="{colour}" stroke-width="2.5" stroke-linejoin="round" '
                 f'marker-end="url(#a{name})"' + (f' marker-start="url(#a{name})"' if both else "")
                 + (' stroke-dasharray="7 6"' if dashed else "") + "/>")


# you, and the xframe frame
box(490, 24, 220, 62, "You", (), "", TEXT)
text(600, 74, "type once, in one place", 13.5, GREY)
parts.append('<rect x="40" y="132" width="1120" height="456" rx="18" fill="#21222C" stroke="#6272A4" stroke-width="2"/>')
text(64, 162, "xframe", 20, TEXT, 700, "start")
text(140, 162, "runs on your computer", 14, GREY, 400, "start")
box(400, 176, 400, 92, "The window", ("your messages, both agents' replies",), "ui/   linemode.py")
box(400, 312, 400, 116, "One chat", ("who gets the next message, the waiting line,", "what the other agent has missed"),
    "workspace.py   catchup.py")
box(72, 312, 268, 116, "Checks", ("what changed, what ran,", "a review by the other agent"),
    "chat_evidence.py  review.py", GREEN)
box(860, 312, 268, 116, "Saved chats", ("kept on your computer in SQLite,", "searchable with /find"), "history.py  sessions.py", GREEN)
box(290, 472, 270, 92, "Claude adapter", ("speaks Claude Code's format",), "agents/claude.py", ORANGE)
box(640, 472, 270, 92, "Codex adapter", ("speaks Codex's format",), "agents/codex.py", CYAN)
# outside xframe
box(290, 640, 270, 92, "Claude Code", ("your program, your sign-in",), "claude -p", ORANGE)
box(640, 640, 270, 92, "Codex", ("your program, your sign-in",), "codex app-server", CYAN)
box(400, 790, 400, 66, "Your project folder", ("the agents edit files and run commands here",), "", TEXT)

arrow([(600, 88), (600, 170)], both=True)
arrow([(600, 270), (600, 306)], both=True)
arrow([(394, 370), (346, 370)], GREEN, both=True)
arrow([(806, 370), (854, 370)], GREEN, both=True)
arrow([(480, 430), (425, 466)], ORANGE, both=True)
arrow([(720, 430), (775, 466)], CYAN, both=True)
arrow([(425, 566), (425, 634)], ORANGE, both=True)
arrow([(775, 566), (775, 634)], CYAN, both=True)
arrow([(425, 734), (470, 784)], ORANGE)
arrow([(775, 734), (730, 784)], CYAN)
arrow([(206, 430), (206, 823), (394, 823)], GREEN, dashed=True)
text(192, 700, "looks at the files", 14, GREEN, 400, "end")
text(192, 720, "before and after", 14, GREEN, 400, "end")
text(192, 740, "each reply", 14, GREEN, 400, "end")

markers = "".join(f'<marker id="a{c.strip("#")}" viewBox="0 0 10 10" refX="8" refY="5" markerWidth="6" markerHeight="6" '
                  f'orient="auto-start-reverse"><path d="M0,0 L10,5 L0,10 z" fill="{c}"/></marker>'
                  for c in (ORANGE, CYAN, GREEN, GREY))
svg = (f'<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 1200 880" width="1200" height="880">'
       f'<title>How xframe works</title><defs>{markers}</defs>'
       f'<rect width="1200" height="880" rx="18" fill="#282A36"/>{"".join(parts)}</svg>\n')
OUT.mkdir(parents=True, exist_ok=True)
(OUT / "architecture.svg").write_text(svg)
from playwright.sync_api import sync_playwright  # noqa: E402
with sync_playwright() as pw:
    page = pw.chromium.launch().new_page(viewport={"width": 1200, "height": 880}, device_scale_factor=1.6)
    page.set_content("<style>body{margin:0;background:transparent}svg{display:block}</style>" + svg)
    page.screenshot(path=str(OUT / "architecture.png"), omit_background=True)
