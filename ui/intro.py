"""The opening's timeline: the pre-rendered logo animation (ui/opening.py) plays once per
launch in the banner area, at its own frame rate, and its last frame stays as the banner.

It starts when its frames are ready (they are built in a thread after the first paint, so
opening XFRAME does not wait for them); until then the banner rows are empty. Any key ends
it at once (the key still reaches the input), and the screen is then exactly the static
welcome. Not played with XFRAME_NO_ANIMATION=1, NO_COLOR, ASCII glyphs, without truecolor,
on a light background or a screen too small for the logo (the static banner is shown).
"""

import os
import time

HOLD = 0.2          # the last frame stays this long before the opening counts as over


def wanted(glyphs):
    return not (os.environ.get("XFRAME_NO_ANIMATION") or "NO_COLOR" in os.environ or not glyphs.fancy)


class Intro:
    def __init__(self, frames, clock=time.monotonic):
        self.frames = frames            # ui.opening.Frames
        self.clock = clock
        self.started = None             # when playing began (frames ready)
        self.done = False

    def frame(self):
        """The frame index to show now, None while the frames are not ready, or -1 when over."""
        if self.done:
            return -1
        if self.frames.texts is None:
            return None
        now = self.clock()
        if self.started is None:
            self.started = now
        index = int((now - self.started) * self.frames.fps)
        if index >= self.frames.count + HOLD * self.frames.fps:
            self.done = True
            return -1
        return min(index, self.frames.count - 1)

    def finish(self):
        self.done = True
