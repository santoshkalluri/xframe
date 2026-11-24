"""The opening animation: the wordmark wipes in, then the subtitle and the overview settle.

About 1.1 s in total, played once per launch. The layout is reserved from the
first frame, so nothing below it moves while it plays. Any key ends it at once
(the key still reaches the input). It is skipped when it would look wrong or is
not wanted: NO_COLOR, ASCII glyphs, the compact one-line mark (small terminal),
or XFRAME_NO_ANIMATION=1.
"""

import os
import time

WIPE = 0.55          # wordmark columns appear left to right
SUBTITLE = 0.15      # subtitle and version: dim, then normal
ROW_STEP = 0.045     # each overview row, one after another
EDGE = 3             # columns at the wipe front drawn dim


def wanted(glyphs):
    return not (os.environ.get("XFRAME_NO_ANIMATION") or "NO_COLOR" in os.environ or not glyphs.fancy)


class Intro:
    def __init__(self, width, rows):
        self.started = time.monotonic()
        self.width = width          # wordmark width in columns
        self.rows = rows            # overview rows below the wordmark
        self.done = False

    def frame(self):
        """(wordmark columns shown, subtitle state, overview rows shown, newest row dim)."""
        if self.done:
            return self.width, "full", self.rows, False
        t = time.monotonic() - self.started
        columns = min(self.width, int(self.width * min(1.0, t / WIPE) ** 0.8) + 1)
        if t < WIPE:
            return columns, "hidden", 0, False
        t -= WIPE
        subtitle = "dim" if t < SUBTITLE * 0.6 else "full"
        if t < SUBTITLE:
            return self.width, subtitle, 0, False
        t -= SUBTITLE
        shown = min(self.rows, int(t / ROW_STEP) + 1)
        fresh = shown < self.rows or t < ROW_STEP * self.rows
        if t >= ROW_STEP * self.rows + 0.1:
            self.done = True
        return self.width, "full", shown, fresh

    def finish(self):
        self.done = True
