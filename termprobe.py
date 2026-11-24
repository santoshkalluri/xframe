"""Ask the terminal for its background colour before the app starts, without losing typed keys.

The reply to the OSC 11 query arrives on the same input as the user's keys. Anything
read while waiting that is not the reply was typed by the user: it is handed to the
app, which puts it in the input. The terminal is restored with TCSANOW, never
TCSAFLUSH, so keys still in the queue stay there for the app to read.

Kept out of the UI package on purpose: the theme picks its grey levels when it is
imported, so the answer must be known before that import.
"""

import os
import re
import select
import time

REPLY = re.compile(rb"\x1b\]11;([^\x07\x1b]*)(?:\x07|\x1b\\)")
STARTED = re.compile(rb"\x1b\]11;[^\x07\x1b]*\x1b?$")


PASTE = re.compile(rb"\x1b\[200~(.*?)(?:\x1b\[201~|$)", re.S)


def typed_text(data):
    """Text from raw bytes read before the app started: a bracketed paste is kept whole (its
    lines and all, escapes stripped); typed keys keep printable characters and line breaks
    (backspace edits; an Enter becomes a new line in the input, never a send)."""
    from textsafe import clean
    out = []
    position = 0
    for match in PASTE.finditer(data):
        out.append(_keys(data[position:match.start()]))
        out.append(clean(match.group(1).decode("utf-8", "ignore")))
        position = match.end()
    out.append(_keys(data[position:]))
    return "".join(out)


def _keys(data):
    from textsafe import clean
    text = []
    # Enter (CR) before the app runs, or a paste the terminal could not mark as one yet,
    # becomes a line break in the input; nothing is ever sent from here.
    for char in data.decode("utf-8", "ignore").replace("\r\n", "\n").replace("\r", "\n"):
        if char in "\x7f\x08":
            if text:
                text.pop()
        else:
            text.append(char)
    return clean("".join(text))


QUERY = b"\x1b]10;?\x07\x1b]11;?\x07\x1b]4;1;?\x07\x1b]4;2;?\x07\x1b]4;3;?\x07\x1b[c"
COLOR = re.compile(rb"\x1b\](10|11|4;(\d+));rgb:([0-9a-fA-F]+)/([0-9a-fA-F]+)/([0-9a-fA-F]+)(?:\x07|\x1b\\)")
ANY_REPLY = re.compile(rb"\x1b\][0-9][^\x07\x1b]*(?:\x07|\x1b\\)|\x1b\[\?[0-9;]*c")
PARTIAL = re.compile(rb"(?:\x1b\][0-9][^\x07\x1b]*|\x1b\[\?[0-9;]*|\x1b\]?|\x1b\[)$")
DEVICE = re.compile(rb"\x1b\[\?[0-9;]*c")


def _hex(parts):
    return "#" + "".join(f"{round(int(p, 16) / (16 ** len(p) - 1) * 255):02x}" for p in parts)


def probe_colors(timeout=0.2):
    """({"fg", "bg", "1", "2", "3"} as "#rrggbb" for what the terminal reported, text the
    user typed meanwhile). Asks for the foreground, background, red, green and yellow, then
    for the device attributes: every terminal answers that last one, so once its answer is
    in, every colour answer the terminal gives is in too. A terminal that answers nothing
    leaves the dict empty (XFRAME then uses only the dim attribute for quiet text)."""
    try:
        import termios
        import tty
        fd = os.open("/dev/tty", os.O_RDWR | os.O_NOCTTY)
    except (OSError, ImportError):
        return {}, ""
    data = b""
    try:
        saved = termios.tcgetattr(fd)
        tty.setraw(fd, termios.TCSANOW)
        try:
            os.write(fd, QUERY)
            while not DEVICE.search(data) and select.select([fd], [], [], timeout)[0]:
                chunk = os.read(fd, 1024)
                if not chunk:
                    break
                data += chunk
            # Answers have started but not ended (a slow link splits them): they are clearly
            # on their way, so wait a little longer rather than leave half of one to be read
            # as typed keys. (Answers that come later still are dropped by
            # ui.paste.TerminalReplies.)
            late = time.monotonic() + 1.0
            while not DEVICE.search(data) and (COLOR.search(data) or PARTIAL.search(data)) and \
                    time.monotonic() < late and select.select([fd], [], [], max(0.0, late - time.monotonic()))[0]:
                chunk = os.read(fd, 1024)
                if not chunk:
                    break
                data += chunk
        finally:
            termios.tcsetattr(fd, termios.TCSANOW, saved)
    except (OSError, termios.error):
        return {}, typed_text(ANY_REPLY.sub(b"", data))
    finally:
        os.close(fd)
    colors = {}
    for match in COLOR.finditer(data):
        key = {b"10": "fg", b"11": "bg"}.get(match.group(1)) or match.group(2).decode()
        colors[key] = _hex(match.groups()[2:])
    return colors, typed_text(PARTIAL.sub(b"", ANY_REPLY.sub(b"", data)))


def luminance(color):
    channels = [int(color[i:i + 2], 16) / 255 for i in (1, 3, 5)]
    lin = [c / 12.92 if c <= 0.03928 else ((c + 0.055) / 1.055) ** 2.4 for c in channels]
    return 0.2126 * lin[0] + 0.7152 * lin[1] + 0.0722 * lin[2]


def probe_background(timeout=0.2):
    """("light" | "dark", text the user typed meanwhile), and XFRAME_COLORS set to what the
    terminal reported (JSON). XFRAME_BACKGROUND and COLORFGBG win (no question is asked)."""
    import json
    override = os.environ.get("XFRAME_BACKGROUND")
    if override in ("light", "dark"):
        return override, ""
    colorfgbg = os.environ.get("COLORFGBG", "")
    if re.fullmatch(r"\d+;(?:\d+;)?\d+", colorfgbg):
        return ("light" if int(colorfgbg.split(";")[-1]) in (7, 15) else "dark"), ""
    colors, typed = probe_colors(timeout)
    if colors:
        os.environ["XFRAME_COLORS"] = json.dumps(colors)
    if "bg" not in colors:
        return "dark", typed
    return ("light" if luminance(colors["bg"]) > 0.18 else "dark"), typed
