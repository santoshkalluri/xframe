"""The XFRAME banner: several original designs, one picked per launch.

Every design spells XFRAME from the same letter shapes (FONT, 5 x 7 cells), drawn in a
different way, so each reads as the name at a glance. Each has a normal form (fits 80
columns) and a wide form (fits 120). "solid" is the owner's own lettering (terminal_ui).
The pick changes every launch and is never the same twice in a row (the last one is
remembered in the state folder); XFRAME_BANNER=<name> pins one.
"""

import os
import random

from terminal_ui import WORDMARK

FONT = {
    "X": ("#...#", "#...#", ".#.#.", "..#..", ".#.#.", "#...#", "#...#"),
    "F": ("#####", "#....", "#....", "####.", "#....", "#....", "#...."),
    "R": ("####.", "#...#", "#...#", "####.", "#.#..", "#..#.", "#...#"),
    "A": (".###.", "#...#", "#...#", "#####", "#...#", "#...#", "#...#"),
    "M": ("#...#", "##.##", "#.#.#", "#.#.#", "#...#", "#...#", "#...#"),
    "E": ("#####", "#....", "#....", "####.", "#....", "#....", "#####"),
}
WORD = "XFRAME"


def bitmap(gap):
    """The word as rows of booleans, letters `gap` cells apart."""
    rows = []
    for r in range(7):
        row = []
        for index, letter in enumerate(WORD):
            if index:
                row += [False] * gap
            row += [c == "#" for c in FONT[letter][r]]
        rows.append(row)
    return rows


def _lit(bits, r, c):
    return 0 <= r < len(bits) and 0 <= c < len(bits[r]) and bits[r][c]


def blocks(scale):
    """Solid blocks, each cell `scale` characters wide."""
    return ["".join(("█" if on else " ") * scale for on in row).rstrip() for row in bitmap(1)]


def slant(scale):
    """Leaning blocks: each row one step further right than the row below it."""
    rows = blocks(scale)
    return [" " * (len(rows) - 1 - r) + line for r, line in enumerate(rows)]


def shadow(scale):
    """Blocks with a 3D shadow one cell down and right."""
    bits = bitmap(1)
    out = []
    for r in range(len(bits) + 1):
        line = []
        for c in range(len(bits[0]) + 1):
            if _lit(bits, r, c):
                line.append("█" * scale)
            elif _lit(bits, r - 1, c - 1):
                line.append("░" * scale)
            else:
                line.append(" " * scale)
        out.append("".join(line).rstrip())
    return out


SINGLE = {(0, 1, 0, 1): "─", (1, 0, 1, 0): "│", (0, 1, 1, 0): "┌", (0, 0, 1, 1): "┐", (1, 1, 0, 0): "└",
          (1, 0, 0, 1): "┘", (1, 1, 1, 0): "├", (1, 0, 1, 1): "┤", (0, 1, 1, 1): "┬", (1, 1, 0, 1): "┴",
          (1, 1, 1, 1): "┼", (0, 1, 0, 0): "╶", (0, 0, 0, 1): "╴", (1, 0, 0, 0): "╵", (0, 0, 1, 0): "╷"}
DOUBLE = {(0, 1, 0, 1): "═", (1, 0, 1, 0): "║", (0, 1, 1, 0): "╔", (0, 0, 1, 1): "╗", (1, 1, 0, 0): "╚",
          (1, 0, 0, 1): "╝", (1, 1, 1, 0): "╠", (1, 0, 1, 1): "╣", (0, 1, 1, 1): "╦", (1, 1, 0, 1): "╩",
          (1, 1, 1, 1): "╬"}


def strokes(scale, table, end, diagonal):
    """Letters drawn as lines through their cells: each lit cell joins its lit neighbours
    (up, right, down, left); a lit cell with only diagonal neighbours (the X, the M) is a
    diagonal stroke; a cell with one neighbour is a line end (`end`)."""
    bits = bitmap(1)
    out = []
    for r, row in enumerate(bits):
        line = []
        for c, on in enumerate(row):
            if not on:
                line.append(" " * scale)
                continue
            key = tuple(int(_lit(bits, r + dr, c + dc)) for dr, dc in ((-1, 0), (0, 1), (1, 0), (0, -1)))
            if sum(key) == 0:
                down_right = _lit(bits, r + 1, c + 1) or _lit(bits, r - 1, c - 1)
                down_left = _lit(bits, r + 1, c - 1) or _lit(bits, r - 1, c + 1)
                glyph = "╳" if down_right and down_left else ("╲" if down_right else ("╱" if down_left else end))
            elif sum(key) == 1 and end and (key[1] or key[3]):
                glyph = end                       # a horizontal stroke ends in a dot
            elif sum(key) == 1:
                glyph = table.get((1, 0, 1, 0), "│")
            else:
                glyph = table.get(key, "┼")
            fill = table.get((0, 1, 0, 1), "─") if key[1] else " "
            line.append(glyph + fill * (scale - 1))
        out.append("".join(line).rstrip())
    return out


def led(scale):
    """A dot-matrix sign: one round lamp per lit cell."""
    return ["".join(("●" if on else " ") + " " * (scale - 1) for on in row).rstrip() for row in bitmap(1)]


def scan(scale):
    """Blocks drawn in scan lines, like an old monitor."""
    return ["".join(("▀" if on else " ") * scale for on in row).rstrip() for row in bitmap(1)]


def framed(scale):
    """The word in half blocks inside a double frame with an X in each corner."""
    bits = bitmap(1)
    rows = []
    for r in range(0, 8, 2):
        top, bottom = bits[r], bits[r + 1] if r + 1 < len(bits) else [False] * len(bits[0])
        rows.append("".join({(1, 1): "█", (1, 0): "▀", (0, 1): "▄", (0, 0): " "}[(int(a), int(b))] * scale
                            for a, b in zip(top, bottom)))
    inner = max(len(row) for row in rows) + 4
    out = ["╳" + "═" * inner + "╳"]
    out += ["║  " + row.ljust(inner - 2) + "║" for row in rows]
    out.append("╳" + "═" * inner + "╳")
    return out


DESIGNS = {
    "solid": {"normal": lambda: list(WORDMARK), "wide": lambda: list(WORDMARK)},
    "slant": {"normal": lambda: slant(2), "wide": lambda: slant(3)},
    "shadow": {"normal": lambda: shadow(2), "wide": lambda: shadow(3)},
    "led": {"normal": lambda: led(2), "wide": lambda: led(3)},
    "scan": {"normal": lambda: scan(2), "wide": lambda: scan(3)},
    "framed": {"normal": lambda: framed(2), "wide": lambda: framed(3)},
}
NAMES = tuple(DESIGNS)


def art(name, form):
    return DESIGNS[name][form]()


def width(lines):
    return max(len(line) for line in lines)


def fit(name, columns):
    """The art of `name` for a screen this wide: the wide form, else the normal one, else None."""
    for form in ("wide", "normal"):
        lines = art(name, form)
        if width(lines) + 2 <= columns:
            return lines
    return None


def pick(state_dir, rng=random):
    """This launch's design: XFRAME_BANNER when set, else a random one that is not the last."""
    pinned = os.environ.get("XFRAME_BANNER")
    if pinned in DESIGNS:
        return pinned
    memory = state_dir / "last-banner"
    try:
        last = memory.read_text().strip()
    except OSError:
        last = ""
    choice = rng.choice([name for name in NAMES if name != last])
    try:
        state_dir.mkdir(parents=True, exist_ok=True)
        memory.write_text(choice)
    except OSError:
        pass
    return choice


TIPS = (
    "ctrl+t opens the agent's own terminal on the same chat",
    "/sessions brings back any saved chat with its history",
    "/new starts a clean chat; the old one stays in /sessions",
    "/claude and /codex switch agents in one step",
    "/tasks keeps job cards: a named job, its chat, notes, done or not",
    "/usage shows each plan's week and 5-hour use with reset times",
    "/trust shows everything a folder would make the agent load",
    "/model and /effort change what the next message uses",
    "esc stops a reply; a message stopped before it reached the agent comes back",
    "//text sends a message that starts with a slash",
    "ctrl+j adds a new line without sending",
    "/help lists every key and command",
    "a large paste stays one piece in the input; backspace removes it whole",
)


def tip(rng=random):
    return rng.choice(TIPS)
