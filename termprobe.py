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

REPLY = re.compile(rb"\x1b\]11;([^\x07\x1b]*)(?:\x07|\x1b\\)")


def typed_text(data):
    """Printable text from raw typed bytes; backspace edits, escape sequences and controls are dropped."""
    from textsafe import clean
    text = []
    for char in data.decode("utf-8", "ignore"):
        if char in "\x7f\x08":
            if text:
                text.pop()
        else:
            text.append(char)
    return clean("".join(text)).replace("\n", "")


def probe_background(timeout=0.2):
    """("light" | "dark", text the user typed meanwhile). XFRAME_BACKGROUND and COLORFGBG win."""
    override = os.environ.get("XFRAME_BACKGROUND")
    if override in ("light", "dark"):
        return override, ""
    colorfgbg = os.environ.get("COLORFGBG", "")
    if re.fullmatch(r"\d+;(?:\d+;)?\d+", colorfgbg):
        return ("light" if int(colorfgbg.split(";")[-1]) in (7, 15) else "dark"), ""
    try:
        import termios
        import tty
        fd = os.open("/dev/tty", os.O_RDWR | os.O_NOCTTY)
    except (OSError, ImportError):
        return "dark", ""
    data = b""
    match = None
    try:
        saved = termios.tcgetattr(fd)
        tty.setraw(fd, termios.TCSANOW)
        try:
            os.write(fd, b"\x1b]11;?\x07")
            while not match and select.select([fd], [], [], timeout)[0]:
                chunk = os.read(fd, 1024)
                if not chunk:
                    break
                data += chunk
                match = REPLY.search(data)
        finally:
            termios.tcsetattr(fd, termios.TCSANOW, saved)
    except (OSError, termios.error):
        return "dark", typed_text(data)
    finally:
        os.close(fd)
    typed = typed_text(REPLY.sub(b"", data))
    rgb = re.search(rb"rgb:([0-9a-fA-F]+)/([0-9a-fA-F]+)/([0-9a-fA-F]+)", match.group(0)) if match else None
    if not rgb:
        return "dark", typed
    red, green, blue = (int(part, 16) / (16 ** len(part) - 1) for part in rgb.groups())
    return ("light" if 0.2126 * red + 0.7152 * green + 0.0722 * blue > 0.5 else "dark"), typed
