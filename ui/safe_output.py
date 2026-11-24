"""The one place every character drawn on the screen passes through.

Textual turns each screen line into a Strip of (text, style) segments and renders it
with Strip.render just before writing to the terminal. Wrapping that method means no
string can reach the terminal with its own control characters, whatever its source: a
folder name, a session title, a model or plan name from an agent, a database row, a
reply. Only the escape codes Textual makes itself for colours and cursor moves (style
and control segments) are written; text segments lose C0/C1 control characters, DEL
and bidirectional overrides, and styles lose hyperlinks (an OSC 8 link could carry an
address the user cannot see).

Text is cleaned earlier too (textsafe.clean when it arrives, and at the storage
boundary); this layer is the guarantee if any of those is missed.
"""

from textual.strip import Strip

import textsafe

_original = Strip.render


def _safe_render(self, console):
    if self._render_cache is None:
        segments = []
        changed = False
        for segment in self._segments:
            text, style, control = segment
            if control is None:
                safe = textsafe.paint_safe(text)
                if style is not None and style._link:
                    style = style.update_link(None)
                    changed = True
                if safe is not text:
                    changed = True
                segments.append(type(segment)(safe, style, control))
            else:
                segments.append(segment)
        if changed:
            self._segments = segments
    return _original(self, console)


def install():
    if Strip.render is not _safe_render:
        Strip.render = _safe_render
