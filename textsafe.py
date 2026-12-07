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


# Control characters (category Cc) except newline and tab, lone surrogates (Cs), and the
# bidirectional overrides of _BIDI: one pattern, because a loop over every character made
# opening a long saved chat take a second.
_CONTROLS = re.compile("[\x00-\x08\x0b-\x1f\x7f-\x9f\ud800-\udfff\u202a-\u202e\u2066-\u2069]")


def clean(text, *, tab=4):
    """Return text with escape sequences removed and only newlines kept as controls
    (tabs become `tab` spaces, or stay tabs with tab=None)."""
    text = str(text).replace("\r\n", "\n").replace("\r", "\n")
    text = _CONTROLS.sub("", _SEQUENCES.sub("", text))
    return text if tab is None else text.replace("\t", " " * tab)


def one_line(text, limit=None):
    """Clean text and fold all whitespace runs into single spaces."""
    value = " ".join(clean(text).split())
    if limit is not None and len(value) > limit:
        value = value[: max(0, limit - 1)] + "…"
    return value


_BIDI_CHARS = frozenset("‪‫‬‭‮⁦⁧⁨⁩")


def paint_safe(text):
    """For the screen's last step (ui/safe_output.py): the same string object when it holds
    no control character or bidirectional override, else a copy without them."""
    if text.isprintable() or not any(
            (unicodedata.category(c) in ("Cc", "Cs")) or c in _BIDI_CHARS for c in text):
        return text
    return "".join(c for c in text
                   if unicodedata.category(c) not in ("Cc", "Cs") and c not in _BIDI_CHARS)


def stored(value):
    """The storage boundary: strings (also inside lists and dicts) lose escape sequences,
    control characters (newlines and tabs stay) and bidirectional overrides, so the
    database never holds them."""
    if isinstance(value, str):
        return clean(value, tab=None)
    if isinstance(value, list):
        return [stored(item) for item in value]
    if isinstance(value, tuple):
        return tuple(stored(item) for item in value)
    if isinstance(value, dict):
        return {key: stored(item) for key, item in value.items()}
    return value


class StreamCleaner:
    """clean() for text that arrives in chunks: an escape sequence split across two chunks
    is held back until it is complete (or proves not to be one), so neither its payload
    nor its tail ever shows. feed() returns what is safe to show now; end() the rest."""

    _HOLD_LIMIT = 4096        # a "sequence" longer than this is not one: let the text go

    def __init__(self, *, tab=4):
        self.pending = ""
        self.tab = tab

    def feed(self, chunk):
        text = self.pending + str(chunk)
        self.pending = ""
        cut = _incomplete_tail(text)
        if cut is not None and len(text) - cut <= self._HOLD_LIMIT:
            text, self.pending = text[:cut], text[cut:]
        return clean(text, tab=self.tab)

    def end(self):
        text, self.pending = self.pending, ""
        return clean(text, tab=self.tab)


_INTRODUCERS = "\x1b\x9b\x90\x98\x9d\x9e\x9f"


def _incomplete_tail(text):
    """Index where an unfinished escape sequence (or a lone CR that may become CRLF)
    starts at the end of text, else None."""
    start = max(text.rfind(c) for c in _INTRODUCERS)
    if start >= 0:
        tail = text[start:]
        match = _SEQUENCES.match(tail)
        if match is None or match.end() == len(tail) and not _complete(tail):
            return start
    if text.endswith("\r"):
        return len(text) - 1
    return None


def _complete(sequence):
    """Whether a sequence that runs to the end of the text has its final byte."""
    if sequence.startswith("\x1b["):
        return len(sequence) > 2 and "@" <= sequence[-1] <= "~"
    if sequence.startswith("\x1b]") or sequence[:2] in ("\x1bP", "\x1bX", "\x1b^", "\x1b_") \
            or sequence[0] in "\x90\x98\x9d\x9e\x9f":
        return sequence.endswith(("\x07", "\x1b\\", "\x9c"))
    if sequence.startswith("\x9b"):
        return len(sequence) > 1 and "@" <= sequence[-1] <= "~"
    if sequence == "\x1b":
        return False
    return len(sequence) >= 2 and "0" <= sequence[-1] <= "~"


def out(text="", *, tab=4, **kwargs):
    """Print text after removing terminal controls."""
    print(clean(text, tab=tab), **kwargs)


_PATH_PREFIX = "xframe-path-b64:"


def path_key(path):
    """A folder path as stored in the database: the path itself, or, when it holds control
    characters or bidirectional overrides (a hostile folder name), a reversible base64 form,
    so the database never holds those bytes yet the path still matches exactly."""
    path = str(path)
    if path.isprintable() and not any(c in _BIDI_CHARS for c in path):
        return path
    import base64
    return _PATH_PREFIX + base64.urlsafe_b64encode(path.encode("utf-8", "surrogateescape")).decode()


def path_from_key(key):
    """The real path back from path_key()."""
    key = str(key)
    if not key.startswith(_PATH_PREFIX):
        return key
    import base64
    return base64.urlsafe_b64decode(key[len(_PATH_PREFIX):]).decode("utf-8", "surrogateescape")
