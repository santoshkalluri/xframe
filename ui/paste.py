"""A guard around Textual's input parser for bracketed pastes that contain ESC.

Textual 8.2.8's parser treats an ESC inside a bracketed paste as the start of an
escape sequence: the characters after it leave the paste buffer, and when they do
not form a known sequence they are "reissued" as key presses. A pasted log line
with a colour code and a newline therefore pressed Enter and sent the message, and
the rest of the paste was lost.

This wrapper sees the raw input before Textual's parser does. Between the paste
start and end markers it replaces ESC with a private placeholder, so the whole paste
stays one Paste event; the input then turns the placeholder back into ESC and strips
the escape sequences (textsafe.clean). Nothing else is changed.
"""

from textual import _xterm_parser
from textual.drivers import linux_driver

START = "\x1b[200~"
END = "\x1b[201~"
PLACEHOLDER = ""        # a private-use character: stands for an ESC inside a paste


class SafePasteParser(_xterm_parser.XTermParser):
    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self._inside = False
        self._carry = ""

    def feed(self, data):
        if not data:
            if self._carry:
                yield from super().feed(self._carry)
                self._carry = ""
            yield from super().feed(data)
            return
        yield from super().feed(self._guard(self._carry + data))

    def _guard(self, data):
        out = []
        index = 0
        self._carry = ""
        while index < len(data):
            if not self._inside:
                found = data.find(START, index)
                if found < 0:
                    # Never hold input back here: a lone ESC is the Esc key and must arrive now.
                    out.append(data[index:])
                    break
                out.append(data[index:found + len(START)])
                index = found + len(START)
                self._inside = True
            else:
                found = data.find(END, index)
                chunk = data[index:] if found < 0 else data[index:found]
                tail = _partial(chunk, END) if found < 0 else ""
                body = chunk[:len(chunk) - len(tail)] if tail else chunk
                out.append(body.replace("\x1b", PLACEHOLDER))
                if found < 0:
                    self._carry = tail
                    break
                out.append(END)
                index = found + len(END)
                self._inside = False
        return "".join(out)


def _partial(text, marker):
    """The end of text that could be the start of marker (to wait for the next chunk)."""
    for size in range(min(len(marker) - 1, len(text)), 0, -1):
        if marker.startswith(text[-size:]):
            return text[-size:]
    return ""


def install():
    linux_driver.XTermParser = SafePasteParser
