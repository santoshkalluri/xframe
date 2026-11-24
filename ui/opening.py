"""The opening: the pre-rendered "[X]FRAME" logo animation, played in the banner area.

The frames were drawn and rendered at build time (tools/opening: proto.py, export.py, with
PIL and numpy); the app only reads ui/data/opening.bin, never those packages. Format
(tools/opening/play.py is the reference): per set a 16-byte header "<4sHHHHI" (magic
XFO2, columns, rows, frames, fps, compressed size), then zlib of frames * rows * columns
cells of 9 bytes: a quadrant pattern (bit 1 top-left, 2 top-right, 4 bottom-left, 8
bottom-right: QUADRANTS[pattern]) and the foreground and background RGBA. A colour is laid
over the terminal background as channel + background * (255 - A) / 255; A < 6 with
R + G + B < 10 means "leave the terminal's own background". Sets: 116 x 12 (from 120
columns) and 76 x 8 (from 80). The last frame is the still, which stays as the banner.

Played only where it looks right: truecolor (COLORTERM truecolor or 24bit), colour allowed,
fancy glyphs, a dark background (the one the terminal reported; unknown counts as dark).
Elsewhere the solid block banner (terminal_ui.WORDMARK) is used, static.
"""

import json
import os
from pathlib import Path
import struct
import threading
import zlib

from rich.color import Color
from rich.style import Style
from rich.text import Text

DATA = Path(__file__).resolve().parent / "data" / "opening.bin"
DARK = (12, 12, 12)            # assumed when the terminal did not say


def usable(glyphs):
    """Whether the logo can be shown here at all (else the solid banner)."""
    if "NO_COLOR" in os.environ or not glyphs.fancy:
        return False
    if os.environ.get("COLORTERM", "").lower() not in ("truecolor", "24bit"):
        return False
    return not light_background()


def background():
    """The terminal's background as it reported it, or None when it did not say."""
    try:
        colour = json.loads(os.environ.get("XFRAME_COLORS") or "{}").get("bg")
        return tuple(int(colour[i:i + 2], 16) for i in (1, 3, 5))
    except (ValueError, TypeError, AttributeError):
        return None


def light_background():
    if os.environ.get("XFRAME_BACKGROUND") == "light":
        return True
    r, g, b = background() or DARK          # unknown counts as dark
    return 0.2126 * r + 0.7152 * g + 0.0722 * b > 128


def headers():
    """[(columns, rows, frames, fps, offset, size)] without decompressing anything."""
    data = DATA.read_bytes()
    out, pos = [], 0
    while pos + 16 <= len(data):
        magic, columns, rows, frames, fps, size = struct.unpack_from("<4sHHHHI", data, pos)
        if magic != b"XFO2":
            break
        out.append((columns, rows, frames, fps, pos + 16, size))
        pos += 16 + size
    return out


def choose(columns):
    """The set for a screen this wide (its art plus a 2-column gutter each side), or None."""
    try:
        sets = headers()
    except OSError:
        return None
    for entry in sorted(sets, key=lambda e: -e[0]):
        if entry[0] + 4 <= columns:
            return entry
    return None


class Frames:
    """The frames of one set as Text lines, built once (in a thread: the first paint does not
    wait for them). `still()` builds the last frame alone when it is needed first."""

    def __init__(self, entry):
        self.width, self.rows, self.count, self.fps, self.offset, self.size = entry
        self.texts = None
        self._raw = None
        self._still = None
        self._lock = threading.Lock()

    def raw(self):
        with self._lock:
            if self._raw is None:
                data = DATA.read_bytes()
                self._raw = zlib.decompress(data[self.offset:self.offset + self.size])
            return self._raw

    def build(self):
        """Every frame's cells, once (call in a thread)."""
        raw, bg = self.raw(), background()
        self.texts = [frame_text(raw, self.width, self.rows, index, bg) for index in range(self.count)]

    def still(self):
        if self.texts is not None:
            return self.texts[-1]
        if self._still is None:
            self._still = frame_text(self.raw(), self.width, self.rows, self.count - 1, background())
        return self._still


QUADRANTS = " ▘▝▀▖▌▞▛▗▚▐▜▄▙▟█"       # index = bits: 1 top-left, 2 top-right, 4 bottom-left, 8 bottom-right


def over(raw, o, bg):
    """One stored colour laid over the terminal background; None = leave the background.
    When the background is not known (bg None) nothing is mixed with a guess: a colour that
    hides less than half of the background (the soft glow) is left out, a stronger one is
    drawn as its own colour (divided by its coverage). Mixed over a wrong guess the glow
    showed as a dark box around the logo on a terminal that is not black."""
    r, g, b, a = raw[o], raw[o + 1], raw[o + 2], raw[o + 3]
    if bg is None:
        if a < 128:
            return None
        return (min(255, r * 255 // a), min(255, g * 255 // a), min(255, b * 255 // a))
    if a < 6 and r + g + b < 10:
        return None
    k = 255 - a
    return (min(255, r + bg[0] * k // 255), min(255, g + bg[1] * k // 255), min(255, b + bg[2] * k // 255))


def frame_text(raw, columns, rows, index, bg):
    """One frame as [Text] (one per terminal row), exactly as tools/opening/play.py maps it."""
    base = index * columns * rows * 9
    lines = []
    styles = {}

    def style(fg, back):
        key = (fg, back)
        if key not in styles:
            styles[key] = Style(color=Color.from_rgb(*fg) if fg else None,
                                bgcolor=Color.from_rgb(*back) if back else None)
        return styles[key]

    for row in range(rows):
        line = Text()
        for column in range(columns):
            o = base + (row * columns + column) * 9
            pattern = raw[o]
            fg, back = over(raw, o + 1, bg), over(raw, o + 5, bg)
            if pattern == 0 or fg is None:
                line.append(" ", style(None, back) if back else None)
            else:
                line.append(QUADRANTS[pattern], style(fg, back))
        lines.append(line)
    return lines
