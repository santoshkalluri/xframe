"""Make untrusted agent or user text safe to show in a terminal.

Agent output can contain terminal escape sequences (clear screen, set title,
hyperlinks, cursor moves) and control characters. None of that may reach the
terminal. The UI never parses this text as markup either; it builds plain
text objects from it.
"""

import re
import unicodedata

_SEQUENCES = re.compile(
    r"""
      \x1b\[[0-?]*[ -/]*[@-~]?           # CSI: colours, cursor moves, clear screen
    | \x1b\][^\x07\x1b\x9c]*(?:\x07|\x1b\\|\x9c)?   # OSC: window title, hyperlinks
    | \x1b[PX^_][^\x1b\x9c]*(?:\x1b\\|\x9c)?        # DCS, SOS, PM, APC strings
    | \x1b[ -/]*[0-~]?                   # other two- and three-byte escapes
    | \x9b[0-?]*[ -/]*[@-~]?             # 8-bit CSI
    | [\x90\x98\x9d\x9e\x9f][^\x07\x9c]*(?:\x07|\x9c)?  # 8-bit string introducers
    """,
    re.VERBOSE,
)

# Bidirectional overrides can make text read differently from what it is.
_BIDI = dict.fromkeys(map(ord, "‪‫‬‭‮⁦⁧⁨⁩"), None)


def clean(text, *, tab=4):
    """Return text with escape sequences removed and only newlines kept as controls."""
    text = str(text).replace("\r\n", "\n").replace("\r", "\n")
    text = _SEQUENCES.sub("", text).translate(_BIDI)
    out = []
    for char in text:
        if char == "\n":
            out.append(char)
        elif char == "\t":
            out.append(" " * tab)
        elif unicodedata.category(char) in ("Cc", "Cs"):
            continue
        else:
            out.append(char)
    return "".join(out)


def one_line(text, limit=None):
    """Clean text and fold all whitespace runs into single spaces."""
    value = " ".join(clean(text).split())
    if limit is not None and len(value) > limit:
        value = value[: max(0, limit - 1)] + "…"
    return value
