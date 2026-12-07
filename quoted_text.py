"""Frame saved text as data for another agent."""

from unicodedata import category

import redact
from reply_pack import bounded_owner
from textsafe import clean


def quote(text, *, inline=False, command=False, filename=False, limit=None):
    """Keep saved text inside a quoted field, even if it contains its own markers."""
    if limit is not None and limit < 2:
        return ""
    text = clean(text).replace("\u2028", "\n").replace("\u2029", "\n")
    if not text.isascii():
        text = "".join(c for c in text if category(c) != "Cf" and c not in
                       "\u034f\u115f\u1160\u17b4\u17b5\u2800\u3164\uffa0"
                       and not ("\ufe00" <= c <= "\ufe0f" or "\U000e0100" <= c <= "\U000e01ef"))
    mask = redact.path if filename else redact.command if command else redact.text
    text = mask(text)
    if inline:
        text = " ".join(text.split()).replace("“", "‘").replace("”", "’")
        if limit is not None and len(text) > limit - 2:
            text = text[:limit - 3] + "…"
        return f"“{text}”"
    # Every saved line gets a prefix, including lines that look like headings.
    if limit is not None and len(text) + 2 * (text.count("\n") + 1) > limit:
        room = limit
        excerpt = bounded_owner(text, room)
        while (extra := len(excerpt) + 2 * (excerpt.count("\n") + 1) - limit) > 0:
            room -= extra
            excerpt = bounded_owner(text, room)
        text = excerpt
    return "\n".join("> " + line for line in text.split("\n"))
