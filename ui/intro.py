"""The opening: boot lines as the real checks finish, then the banner decodes into place.

1. Boot lines (truth, not theatre): "[+] state  ready" at once, then one line per agent at
   the moment its real start-up check ends, in that order ([+] ready, [!] needs attention
   with the real reason, [-] failed). No made-up delays.
2. When every check is done (or after BOOT_CAP seconds, whichever is first) the banner
   decodes: its cells start as random glyphs and settle left to right, brighter at the
   sweep edge. DECODE seconds at 30 frames per second, drawn in place (no clears).
3. Then the screen is exactly the static welcome.

Any key ends it at once (the key still reaches the input). It is not played when it would
look wrong or is not wanted: NO_COLOR, ASCII glyphs, a screen too small for the big art,
not a terminal, or XFRAME_NO_ANIMATION=1.
"""

import os
import random
import time

BOOT_CAP = 1.5      # seconds the banner waits for slow checks before it starts decoding
DECODE = 1.0        # seconds the decode sweep takes
HOLD = 0.15         # the finished art stays this long before the opening ends
EDGE = 6            # columns at the sweep front drawn bright
NOISE = "▓▒░█╳#%&@$+=*"


def wanted(glyphs):
    return not (os.environ.get("XFRAME_NO_ANIMATION") or "NO_COLOR" in os.environ or not glyphs.fancy)


class Intro:
    def __init__(self, clock=time.monotonic):
        self.clock = clock
        self.started = clock()
        self.boot = []                  # (mark, name, words, kind): kind "ok", "warn", "fail"
        self.checks_done_at = None
        self.done = False

    def add(self, mark_kind, name, words):
        self.boot.append(({"ok": "[+]", "warn": "[!]", "fail": "[-]"}[mark_kind], name, words, mark_kind))

    def checks_done(self):
        if self.checks_done_at is None:
            self.checks_done_at = self.clock()

    def decode_start(self):
        cap = self.started + BOOT_CAP
        return min(self.checks_done_at, cap) if self.checks_done_at is not None else cap

    def frame(self):
        """("boot", 0.0) while the checks run, ("decode", progress 0..1) while the art
        settles, ("done", 1.0) after."""
        if self.done:
            return "done", 1.0
        now = self.clock()
        start = self.decode_start()
        if now < start:
            return "boot", 0.0
        progress = (now - start) / DECODE
        if progress >= 1.0 + HOLD / DECODE:
            self.done = True
            return "done", 1.0
        return "decode", min(1.0, progress)

    def frame_number(self):
        return int((self.clock() - self.started) * 30)

    def finish(self):
        self.done = True


def decoded(lines, progress, frame, width):
    """[(text, kind)] per art line at a decode progress: kind per character run: "final" (in
    place), "edge" (just settled, bright), "noise" (still random). Spaces stay spaces."""
    rng = random.Random(frame)
    sweep = progress * (width + EDGE)
    out = []
    for line in lines:
        runs = []
        for column, char in enumerate(line):
            if char == " ":
                kind, shown = "space", " "
            elif column < sweep - EDGE or progress >= 1.0:
                kind, shown = "final", char
            elif column < sweep:
                kind, shown = "edge", char
            else:
                kind, shown = "noise", rng.choice(NOISE)
            if runs and runs[-1][1] == kind:
                runs[-1][0] += shown
            else:
                runs.append([shown, kind])
        out.append(runs)
    return out
