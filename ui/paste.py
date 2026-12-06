"""A guard around Textual's input parser for bracketed pastes that contain ESC.

Textual 8.2.8's parser treats an ESC inside a bracketed paste as the start of an
escape sequence: the characters after it leave the paste buffer, and when they do
not form a known sequence they are "reissued" as key presses. A pasted log line
with a colour code and a newline therefore pressed Enter and sent the message, and
the rest of the paste was lost.

This wrapper sees the raw input before Textual's parser does. Between the paste
start and end markers it replaces ESC with a private placeholder, so the whole paste
stays one Paste event; the input then turns the placeholder back into ESC and strips
the escape sequences (textsafe.clean).

It also swallows the terminal's own replies (TerminalReplies): the answer to the
background-colour query (OSC 11) and any other OSC, DCS or APC string the terminal sends,
whenever it arrives and however it is split across reads. Measured by the fourth tester:
over a slow link the OSC 11 answer came after the start-up probe had stopped waiting and
was typed into the input as "]11;rgb:3030/0a0a/2424", one Enter away from the agent.
"""

import os
import re
import selectors
import time
from threading import local

from textual import _xterm_parser
from textual import constants, events

START = "\x1b[200~"
END = "\x1b[201~"
PLACEHOLDER = ""        # a private-use character: stands for an ESC inside a paste


ESC = "\x1b"
CSI = re.compile(r"\x1b\[[0-?]*[ -/]*[@-~]")
ORPHAN_SECONDS = 5
# The rest of a reply after its ESC: OSC (] digits ; ... BEL or ST) or a private report ([ ? or > ... c or u).
ORPHAN_REPLY = re.compile(r"\A(?:\][0-9]+;[^\x00-\x1f\x7f]*(?:\x07|\x1b\\)|\[[?>][0-9;]*[cu])")
INTRODUCERS = {"]": "]", "P": "P", "_": "_", "\x9d": "]", "\x90": "P", "\x9f": "_"}
HOLD_PARTIAL = 1.0          # seconds an unfinished reply is held before it counts as typed
_input_thread = local()


class _EscapeSelector(selectors.SelectSelector):
    """Let the driver tick at the lone Esc deadline, even if the terminal goes quiet."""

    def __init__(self):
        super().__init__()
        self.parser = None
        _input_thread.selector = self

    def select(self, timeout=None):
        parser = self.parser
        if parser is not None and parser._replies.pending == ESC:
            remaining = max(0.0, parser._replies.since + constants.ESCAPE_DELAY - time.monotonic())
            timeout = remaining if timeout is None else min(timeout, remaining)
        return super().select(timeout)

    def close(self):
        if getattr(_input_thread, "selector", None) is self:
            del _input_thread.selector
        self.parser = None
        super().close()


class _EscapeSelectors:
    """Replace SelectSelector for the Textual Linux module only."""

    SelectSelector = _EscapeSelector

    def __getattr__(self, name):
        return getattr(selectors, name)


class TerminalReplies:
    """Removes terminal reply strings from input: OSC (ESC ] digits ...), DCS (ESC P ...) and
    APC (ESC _ G ...), ended by BEL or ST, also in their 8-bit forms, and reports with a
    private marker ending in c or u (ESC [ ? ... c, ESC [ > ... c, ESC [ ? ... u). A reply split across
    reads is held until its end arrives. Something that only looks like the start of one
    (Alt+] then text, a control character inside, no end within HOLD_PARTIAL s or 4 KB) is
    given back unchanged: typed keys are never lost. A lone ESC at the end of a read is held
    for Textual's own escape delay, then given back as the Esc key."""

    def __init__(self):
        self.pending = ""
        self.since = 0.0

    @staticmethod
    def _starts(intro, first):
        if first is None:
            return True                       # nothing after the introducer yet
        if intro == "]":
            return first.isdigit()
        if intro == "P":
            return first.isdigit() or first in "$>=+!|"
        return first == "G"                   # APC: kitty graphics replies

    def strip(self, text):
        buf, self.pending = self.pending + text, ""
        out = []
        index = 0
        while index < len(buf):
            char = buf[index]
            intro = start = None
            if char == ESC:
                if index + 1 == len(buf):
                    self._hold(buf[index:])
                    break
                if buf[index + 1] in "]P_":
                    intro, start = INTRODUCERS[buf[index + 1]], index + 2
                elif buf[index + 1] == "[" and (index + 2 == len(buf) or buf[index + 2] in "?>"):
                    # A report with a private marker: device attributes (ESC [ ? 6 2 ; ... c,
                    # secondary ESC [ > 0 ; 10 ; 1 c) and the kitty keyboard flags (ESC [ ? 1 u).
                    # XFRAME asks for the first at start; an agent opened with ctrl+t may ask for
                    # the others and leave before the answer comes. A key never has such a
                    # marker (a kitty-encoded key is ESC [ number ; mods u, without one).
                    scan = index + 3
                    while scan < len(buf) and (buf[scan].isdigit() or buf[scan] == ";"):
                        scan += 1
                    if scan >= len(buf):
                        self._hold(buf[index:])
                        break
                    if buf[scan] in "cu" and index + 2 < len(buf):
                        index = scan + 1
                        continue
            elif char in "\x9d\x90\x9f":
                intro, start = INTRODUCERS[char], index + 1
            if intro is None:
                out.append(char)
                index += 1
                continue
            end, valid, scan = None, True, start
            while scan < len(buf):
                ch = buf[scan]
                if ch in "\x07\x9c":
                    end = scan + 1
                    break
                if ch == ESC:
                    if scan + 1 < len(buf):
                        if buf[scan + 1] == "\\":
                            end = scan + 2
                        else:
                            valid = False
                    break
                if ord(ch) < 0x20 or scan - start > 4096:
                    valid = False
                    break
                scan += 1
            if not valid or not self._starts(intro, buf[start] if start < len(buf) else None):
                out.append(char)              # not a reply: parsed as typed input
                index += 1
                continue
            if end is None:
                self._hold(buf[index:])       # the rest of the reply is still on its way
                break
            index = end                       # a whole reply: dropped
        return "".join(out)

    def _hold(self, text):
        if not self.pending:
            self.since = time.monotonic()
        self.pending = text

    def expired(self):
        """Held text whose time is up (given back as typed), else ""."""
        if not self.pending:
            return ""
        limit = constants.ESCAPE_DELAY if len(self.pending) <= 2 else HOLD_PARTIAL
        if time.monotonic() - self.since < limit:
            return ""
        text, self.pending = self.pending, ""
        return text


class SafePasteParser(_xterm_parser.XTermParser):
    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self._inside = False
        self._carry = ""
        self._replies = TerminalReplies()
        selector = getattr(_input_thread, "selector", None)
        if selector is not None:
            selector.parser = self

    def _sequence_to_key_events(self, sequence, alt=False):
        if sequence == ESC + "\r":
            yield events.Key("alt+enter", None)
            return
        if sequence == ESC:
            # Textual emits a real Esc separately. This path is its fallback for an
            # unknown sequence, where it would replace the ESC byte with a printable ^.
            return
        mapped = list(super()._sequence_to_key_events(sequence, alt=alt))
        for key in mapped:
            if key.key.startswith("alt+"):
                yield events.Key(key.key, None)
            elif not alt or not key.is_printable:
                yield key
        if mapped:
            return
        if len(sequence) == 2 and sequence[0] == ESC:
            letter = sequence[1]
            # SS3 (Esc O) still introduces arrows and function keys.
            if letter.isalpha() and letter != "O":
                modifier = "shift+" if letter.isupper() else ""
                yield events.Key(f"alt+{modifier}{letter.lower()}", None)
        elif CSI.fullmatch(sequence) and sequence not in (ESC + "[[", ESC + "[M"):
            # Textual checks mouse and mode reports after key mappings. An unknown
            # complete CSI key must not fall through to retyping its raw bytes.
            if not (_xterm_parser._re_mouse_event.match(sequence)
                    or _xterm_parser._re_terminal_mode_response.match(sequence)):
                yield events.Key(_xterm_parser.Keys.Ignore, sequence)

    def feed(self, data):
        if not data:
            rest = self._replies.pending
            self._replies.pending = ""
            if self._carry or rest:
                yield from super().feed(rest + self._carry)
                self._carry = ""
            yield from super().feed(data)
            return
        if self._replies.pending == ESC and self._replies.expired():
            # A key in a later read only joins Esc within the usual escape delay.
            yield from self._feed_expired_escape()
            yield from super().tick()
        if time.monotonic() - getattr(self, "_escape_given", -ORPHAN_SECONDS) < ORPHAN_SECONDS:
            # The Esc just given back was the first byte of a terminal's reply: its rest arrives whole in
            # one read (nobody types "]11;rgb:...BEL" in one read), and is not text for the input.
            self._escape_given = -ORPHAN_SECONDS
            data = ORPHAN_REPLY.sub("", data, count=1)
            if not data:
                return
        guarded = self._guard(self._carry + data)
        if guarded:                           # "" would tell Textual's parser the input ended
            yield from super().feed(guarded)

    def tick(self):
        late = self._replies.expired()
        if late == ESC:
            yield from self._feed_expired_escape()
        elif late:
            yield from super().feed(late)
        yield from super().tick()

    def _feed_expired_escape(self):
        self._escape_given = time.monotonic()
        yield from super().feed(ESC)
        if self._timeout_time is not None:
            # The byte already waited out the delay in the reply guard.
            self._timeout_time -= constants.ESCAPE_DELAY

    def _guard(self, data):
        out = []
        index = 0
        self._carry = ""
        while index < len(data):
            if not self._inside:
                found = data.find(START, index)
                if found < 0 or self._replies.pending:
                    # Terminal replies go; a lone ESC is held only for the escape delay.
                    out.append(self._replies.strip(data[index:]))
                    break
                out.append(self._replies.strip(data[index:found]) + START)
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
    try:
        from textual.drivers import linux_driver
    except ImportError:
        return

    parser = getattr(linux_driver, "XTermParser", None)
    if parser is _xterm_parser.XTermParser:
        linux_driver.XTermParser = SafePasteParser
    elif parser is not SafePasteParser:
        return

    # A slow link or an unknown terminal can pause after the first byte of
    # a key or a reply. Keep the old waits outside the local Tilix path.
    if not os.environ.get("TILIX_ID") or os.environ.get("SSH_CONNECTION"):
        return

    driver = getattr(linux_driver, "LinuxDriver", None)
    run = getattr(getattr(driver, "run_input_thread", None), "__code__", None)
    if (getattr(linux_driver, "selectors", None) is selectors and run is not None
            and {"selectors", "SelectSelector", "XTermParser", "tick"}.issubset(run.co_names)):
        linux_driver.selectors = _EscapeSelectors()
