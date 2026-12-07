"""Read the plain terminal's draft before deciding whether Enter submits it."""

import codecs
from contextlib import contextmanager
import os
import re
import select
import sys
import termios

import redact
from textsafe import clean, one_line, out

_START = "\x1b[200~"
_END = "\x1b[201~"
_LINE_BREAK = re.compile(r"\r\n|[\r\n]")
_KEYS = re.compile(r"\x1b\[[ABCDHF]|[\x04\x08\x15\x7f]")
_BURST_SECONDS = .03


def _marker_tail(value, marker):
    return next((n for n in range(len(marker) - 1, 0, -1) if value.endswith(marker[:n])), 0)


@contextmanager
def _input_mode(fd):
    original = termios.tcgetattr(fd)
    mode = termios.tcgetattr(fd)
    mode[0] &= ~(termios.ICRNL | termios.INLCR | termios.IGNCR)
    mode[3] &= ~(termios.ECHO | termios.ICANON)
    mode[6][termios.VMIN] = 1
    mode[6][termios.VTIME] = 0
    termios.tcsetattr(fd, termios.TCSANOW, mode)
    try:
        yield
    finally:
        termios.tcsetattr(fd, termios.TCSANOW, original)


class TerminalInput:
    def __init__(self):
        self.history = []
        self.fd = sys.stdin.fileno()
        # Input already queued before the startup banner and input typed in response
        # to it arrived separately, even if the agent checks delay reading the latter.
        with _input_mode(self.fd):
            chunks = []
            while select.select([self.fd], [], [], 0)[0]:
                chunk = os.read(self.fd, 65536)
                if not chunk:
                    break
                chunks.append(chunk)
        self.typeahead = b"".join(chunks)

    def read(self, draft):
        with _input_mode(self.fd):
            sys.stdout.write("\x1b[?2004h")
            try:
                return self._read(self.fd, clean(draft, tab=None))
            finally:
                sys.stdout.write("\x1b[?2004l")
                sys.stdout.flush()

    def _read(self, fd, draft):
        def paint(value, cursor, *, submit=False):
            width = os.get_terminal_size(fd).columns or 80
            left = one_line(value[:cursor])
            shown = one_line(value)
            start = max(0, len(left) - max(1, width - 4))
            sys.stdout.write("\r\x1b[2K")
            if submit:
                out("> " + one_line(redact.terminal(value)), flush=True)
            else:
                out("> " + shown[start:start + max(1, width - 4)], end="", flush=True)
                if back := min(len(shown) - len(left), max(0, width - 4)):
                    sys.stdout.write(f"\x1b[{back}D")
                    sys.stdout.flush()

        cursor = len(draft)
        decoder = codecs.getincrementaldecoder(sys.stdin.encoding or "utf-8")("replace")
        pending = ""
        paste = None
        position = len(self.history)
        paint(draft, cursor)
        while True:
            startup = bool(self.typeahead)
            if startup:
                data, self.typeahead = self.typeahead, b""
            else:
                data = os.read(fd, 65536)
            if not data:
                raise EOFError
            # One write may be delivered in several tty reads. Treat closely spaced
            # reads as one burst, so its line breaks cannot submit it.
            if not startup and (b"\n" in data or b"\r" in data or b"\x1b" in data or paste is not None):
                blocks = [data]
                while select.select([fd], [], [], _BURST_SECONDS)[0]:
                    more = os.read(fd, 65536)
                    if not more:
                        break
                    blocks.append(more)
                data = b"".join(blocks)
            text = pending + decoder.decode(data)
            pending = ""
            while text:
                if paste is not None:
                    body, end, text = text.partition(_END)
                    if not end:
                        hold = _marker_tail(body, _END)
                        if hold:
                            body, pending = body[:-hold], body[-hold:]
                        paste.append(body)
                        break
                    paste.append(body)
                    words = clean("".join(paste), tab=None)
                    draft = draft[:cursor] + words + draft[cursor:]
                    cursor += len(words)
                    paste = None
                    continue

                before, start, after = text.partition(_START)
                if start:
                    words = clean(before, tab=None)
                    draft = draft[:cursor] + words + draft[cursor:]
                    cursor += len(words)
                    paste, text = [], after
                    continue

                hold = _marker_tail(text, _START)
                if hold:
                    text, pending = text[:-hold], text[-hold:]
                breaks = list(_LINE_BREAK.finditer(text))
                if breaks and (len(breaks) > 1 or breaks[0].end() < len(text)):
                    words = clean(text, tab=None)
                    draft = draft[:cursor] + words + draft[cursor:]
                    cursor += len(words)
                    break
                typed, submit = (text[:breaks[0].start()], True) if breaks else (text, False)
                end = 0
                for key in [*_KEYS.finditer(typed), None]:
                    words = clean(typed[end:key.start() if key else None], tab=None)
                    draft = draft[:cursor] + words + draft[cursor:]
                    cursor += len(words)
                    if key is None:
                        break
                    end = key.end()
                    char = key[0][-1]
                    if char == "\x04" and not draft:
                        raise EOFError
                    if char in "\x08\x7f" and cursor:
                        draft = draft[:cursor - 1] + draft[cursor:]
                        cursor -= 1
                    if char == "\x15":
                        draft, cursor = draft[cursor:], 0
                    if char in "CD":
                        cursor = max(0, min(len(draft), cursor + (1 if char == "C" else -1)))
                    if char in "HF":
                        cursor = 0 if char == "H" else len(draft)
                    if char in "AB" and self.history:
                        position = max(0, min(len(self.history), position + (-1 if char == "A" else 1)))
                        draft = self.history[position] if position < len(self.history) else ""
                        cursor = len(draft)
                if submit:
                    from saved_find import command
                    if draft.strip() and command(draft) is None:
                        self.history.append(draft)
                    paint(draft, cursor, submit=True)
                    return draft
                break
            paint(draft, cursor)
