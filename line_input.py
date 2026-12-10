"""Read plain terminal input in order, with a draft for bracketed paste."""

import asyncio
import codecs
from collections import deque
from contextlib import contextmanager
import os
import re
import select
import sys
import termios
import time
import unicodedata

import redact
from textsafe import clean, out

try:
    from wcwidth import wcswidth
except ImportError:  # Plain mode also works without the terminal UI dependencies.
    def wcswidth(text):
        return sum(0 if unicodedata.category(char) in ("Mn", "Me", "Cf")
                   else 2 if unicodedata.east_asian_width(char) in ("W", "F")
                   else 1 for char in text)


_START = "\x1b[200~"
_END = "\x1b[201~"
_SPECIAL = re.compile(r"\r\n|[\r\n\x1b\x01\x04\x05\x08\x12\x15\x17\x7f]")
_ESCAPE = re.compile(r"\x1b(?:\[[0-?]*[ -/]*[@-~]|O[ABCDHF]"
                     r"|\][^\x07\x1b]*(?:\x07|\x1b\\)|[PX^_][^\x1b]*\x1b\\)")
_ESCAPE_PREFIX = re.compile(r"\x1b(?:\[[0-?]*[ -/]*|O|\][^\x07\x1b]*\x1b?|[PX^_][^\x1b]*\x1b?)?")
_ESCAPE_WAIT = .05
_KEYS = {
    **{prefix + char: key for prefix in ("\x1b[", "\x1bO")
       for char, key in zip("ABCDHF", ("up", "down", "right", "left", "home", "end"))},
    "\x1b[1~": "home", "\x1b[7~": "home", "\x1b[4~": "end", "\x1b[8~": "end", "\x1b[3~": "delete",
    "\x01": "home", "\x05": "end", "\x04": "eof", "\x08": "backspace", "\x7f": "backspace",
    "\x12": "review", "\x15": "clear", "\x17": "word",
    "\r": "enter", "\n": "enter", "\r\n": "enter",
}


def _display(text):
    return text.replace("\n", " ").replace("\t", "    ")


def _paint(fd, draft, cursor, *, submit=False):
    sys.stdout.write("\r\x1b[2K")
    if submit:
        out("> " + _display(redact.terminal(draft)), flush=True)
        return
    room = max(1, (os.get_terminal_size(fd).columns or 80) - 3)
    left = _display(draft[:cursor])[-room:]
    right = _display(draft[cursor:])[:room]
    right_room = max(room // 2, room - wcswidth(left))
    while wcswidth(right) > right_room:
        right = right[:-1]
    while wcswidth(left + right) > room:
        left = left[1:]
    out("> " + left + right, end="", flush=True)
    if (back := wcswidth(left + right) - wcswidth(left)) > 0:
        sys.stdout.write(f"\x1b[{back}D")
        sys.stdout.flush()


def _next_character(text, cursor):
    """Keep a base character and following combining marks together."""
    cursor = min(len(text), cursor + 1)
    while cursor < len(text) and unicodedata.category(text[cursor]) in ("Mn", "Me"):
        cursor += 1
    return cursor


def _previous_character(text, cursor):
    cursor = max(0, cursor - 1)
    while cursor and unicodedata.category(text[cursor]) in ("Mn", "Me"):
        cursor -= 1
    return cursor


class TerminalInput:
    REVIEW = object()

    def __init__(self):
        self.fd = sys.stdin.fileno()
        self.original = termios.tcgetattr(self.fd)
        self.settings = termios.tcgetattr(self.fd)
        self.settings[0] &= ~(termios.ICRNL | termios.INLCR | termios.IGNCR | termios.IXON)
        self.settings[3] &= ~(termios.ECHO | termios.ICANON)
        self.settings[3] |= termios.NOFLSH
        self.settings[6][termios.VMIN] = 1
        self.settings[6][termios.VTIME] = 0
        self.decoder = codecs.getincrementaldecoder(sys.stdin.encoding or "utf-8")("replace")
        self.keys = deque()
        self.history = []
        self.pending = ""
        self.paste = None
        self.draft_text = ""
        self.closed = False
        self.editor = None
        self.lines = deque()
        self.edit_deadline = None
        self.edited_text = None
        self.on_parked = None
        self.on_enter = self.on_edit = self.on_escape = self.collecting = None

    def _set_mode(self, enabled):
        termios.tcsetattr(self.fd, termios.TCSANOW, self.settings if enabled else self.original)
        sys.stdout.write("\x1b[?2004h" if enabled else "\x1b[?2004l")
        sys.stdout.flush()

    @contextmanager
    def mode(self, enabled=True):
        self._set_mode(enabled)
        try:
            yield
        finally:
            try:
                self._set_mode(not enabled)
            except (termios.error, OSError):
                if os.isatty(self.fd):
                    raise

    def _feed(self, chunk, *, escape=None, expired=False):
        text, self.pending = self.pending + self.decoder.decode(chunk), ""
        while text:
            if self.paste is not None:
                body, end, after = text.partition(_END)
                if not end:
                    hold = next((n for n in range(len(_END) - 1, 0, -1) if body.endswith(_END[:n])), 0)
                    if hold:
                        body, self.pending = body[:-hold], body[-hold:]
                    self.paste.append(body)
                    return
                self.paste.append(body)
                self.keys.append(("text", clean("".join(self.paste), tab=None)))
                self.paste, text = None, after
                continue
            key = _SPECIAL.search(text)
            if not key:
                self.keys.append(("text", clean(text, tab=None)))
                return
            if key.start():
                self.keys.append(("text", clean(text[:key.start()], tab=None)))
                text = text[key.start():]
            sequence = key[0]
            if sequence == "\x1b":
                if match := _ESCAPE.match(text):
                    sequence = match[0]
                elif not expired and len(text) <= 4096 and _ESCAPE_PREFIX.fullmatch(text):
                    self.pending = text
                    return
                elif escape is not None:
                    replacement = escape()
                    if isinstance(replacement, str):
                        self.keys.append(("restore", replacement))
                expired = False
            if sequence == _START:
                self.paste = []
            elif sequence in _KEYS:
                self.keys.append((_KEYS[sequence], ""))
            text = text[len(sequence):]

    def _take_input(self, escape=None):
        data = os.read(self.fd, 65536)
        if data:
            self._feed(data, escape=escape)
        else:
            self.closed = True

    def _waiting_for_escape(self):
        return bool(self.pending and self.paste is None)

    async def collect(self, operation, *, escape=None):
        """Drain terminal input while a command prints, without running any of its keys."""
        loop = asyncio.get_running_loop()
        timeout = None
        edit_timer = None

        def flush():
            nonlocal edit_timer
            edit_timer = None
            self.flush_edit()

        def collect_lines():
            nonlocal edit_timer
            self._collect_lines()
            if self.edit_deadline is not None and edit_timer is None:
                edit_timer = loop.call_later(max(0, self.edit_deadline - time.monotonic()), flush)

        def expire():
            self._feed(b"", escape=escape, expired=True)
            collect_lines()

        def schedule_escape():
            if self._waiting_for_escape():
                return loop.call_later(_ESCAPE_WAIT, expire)
            return None

        def ready():
            nonlocal timeout
            if timeout is not None:
                timeout.cancel()
            self._take_input(escape)
            collect_lines()
            timeout = schedule_escape()
            if self.closed:
                loop.remove_reader(self.fd)

        loop.call_soon(collect_lines)
        if not self.closed:
            loop.add_reader(self.fd, ready)
            timeout = schedule_escape()
        try:
            return await operation
        finally:
            loop.remove_reader(self.fd)
            if edit_timer is not None:
                edit_timer.cancel()
            # A key typed while output was printing cannot accept its next review action.
            if self.keys:
                self.keys = deque(item for item in self.keys if item[0] != "review")
            if timeout is not None:
                timeout.cancel()

    def _collect_lines(self):
        if self.on_enter is None or not self.collecting():
            return
        while self.keys:
            if self.editor is None:
                self.editor = self._edit("")
            try:
                next(self.editor)
            except StopIteration as done:
                self.editor = None
                if done.value is self.REVIEW:    # a review key cannot be accepted while a reply prints
                    continue
                line = self.on_enter(done.value)
                if line is not None:
                    self.lines.append(line)

    def read(self, draft, *, notice=None, idle=None):
        if self.lines:
            line = self.lines.popleft()
            _paint(self.fd, getattr(line, "shown", line), len(line), submit=True)
            return line
        if self.editor is None:
            self.editor = self._edit(draft)
        while True:
            try:
                text, cursor = next(self.editor)
            except StopIteration as done:
                self.editor = None
                if done.value is not self.REVIEW:    # the editor already painted the empty line
                    _paint(self.fd, done.value, len(done.value), submit=True)
                return done.value
            _paint(self.fd, text, cursor)
            if self.closed:
                raise EOFError
            escape_at = time.monotonic() + _ESCAPE_WAIT if self._waiting_for_escape() else None
            while True:
                now = time.monotonic()
                if notice is not None and (words := notice()):
                    sys.stdout.write("\r\x1b[2K")
                    out("  " + words)
                    _paint(self.fd, text, cursor)
                if self.edit_deadline is not None and now >= self.edit_deadline:
                    self.flush_edit()
                if escape_at is not None and now >= escape_at:
                    self._feed(b"", escape=self.on_escape, expired=True)
                    break
                if idle is not None:
                    if message := idle(not self.draft_waiting()):
                        _paint(self.fd, "", 0, submit=True)
                        return message
                deadlines = [t for t in (escape_at, self.edit_deadline) if t is not None]
                timeout = max(0, min(deadlines) - now) if deadlines else None
                if notice is not None or idle is not None:
                    timeout = .5 if timeout is None else min(.5, timeout)
                if select.select([self.fd], [], [], timeout)[0]:
                    self._take_input(self.on_escape)
                    break

    def draft_waiting(self):
        return (bool(self.draft_text or self.pending or self.keys or self.lines or self.paste is not None)
                or bool(select.select([self.fd], [], [], 0)[0]))

    def flush_edit(self):
        if self.edit_deadline is not None:
            self.on_edit(self.edited_text)
            self.edit_deadline = self.edited_text = None

    def _edit(self, draft):
        from saved_find import command

        draft = clean(draft, tab=None)
        cursor = len(draft)
        end = position = len(self.history)
        previous = draft
        saved = draft, cursor
        while True:
            while self.keys:
                key, words = self.keys.popleft()
                if key == "review" and not draft:
                    _paint(self.fd, draft, cursor, submit=True)
                    return self.REVIEW
                if key == "enter":
                    self.draft_text = ""
                    if draft.strip() and command(draft) is None:
                        self.history.append(draft)
                    if not draft and self.on_edit and (previous or self.edit_deadline is not None):
                        self.on_edit("")  # Enter can arrive in the same read as the final backspace.
                    self.edit_deadline = self.edited_text = None
                    return draft
                if key == "restore":
                    draft, cursor = words, len(words)
                elif key == "text":
                    draft = draft[:cursor] + words + draft[cursor:]
                    cursor += len(words)
                elif key in ("up", "down"):
                    if key == "up" and not draft and self.on_parked:
                        parked = self.on_parked()
                        if parked is not None:
                            draft, cursor = parked, len(parked)
                            continue
                    if key == "up" and position > 0:
                        if position == end:
                            saved = draft, cursor
                        position -= 1
                    elif key == "down" and position < end:
                        position += 1
                    else:
                        continue
                    if position == end:
                        draft, cursor = saved
                    else:
                        draft = self.history[position]
                        cursor = len(draft)
                elif key == "home":
                    cursor = 0
                elif key == "end":
                    cursor = len(draft)
                elif key == "left":
                    cursor = _previous_character(draft, cursor)
                elif key == "right":
                    cursor = _next_character(draft, cursor)
                elif key == "backspace":
                    start = _previous_character(draft, cursor)
                    draft, cursor = draft[:start] + draft[cursor:], start
                elif key in ("delete", "eof"):
                    if key == "eof" and not draft:
                        raise EOFError
                    draft = draft[:cursor] + draft[_next_character(draft, cursor):]
                elif key == "clear":
                    draft, cursor = draft[cursor:], 0
                elif key == "word":
                    left = draft[:cursor].rstrip()
                    start = len(left) - len(left.split()[-1]) if left else 0
                    draft, cursor = draft[:start] + draft[cursor:], start

            if self.on_edit and draft != previous:
                self.edited_text = previous = draft
                if self.edit_deadline is None:
                    self.edit_deadline = time.monotonic() + .2
            self.draft_text = draft
            yield draft, cursor
