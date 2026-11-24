"""Plain-terminal helpers: the wordmark and the numbered fallback menu for TERM=dumb."""

import os
import select
import shutil
import sys
import termios
import tty
import unicodedata


def styled(text, code):
    if os.environ.get("TERM", "dumb") == "dumb" or "NO_COLOR" in os.environ:
        return text
    return f"\033[{code}m{text}\033[0m"


WORDMARK = (
    "██╗  ██╗███████╗██████╗  █████╗ ███╗   ███╗███████╗",
    " ╚██╗██╔╝██╔════╝██╔══██╗██╔══██╗████╗ ████║██╔════╝",
    "  ╚███╔╝ █████╗  ██████╔╝███████║██╔████╔██║█████╗",
    "  ██╔██╗ ██╔══╝  ██╔══██╗██╔══██║██║╚██╔╝██║██╔══╝",
    " ██╔╝ ██╗██║     ██║  ██║██║  ██║██║ ╚═╝ ██║███████╗",
    " ╚═╝  ╚═╝╚═╝     ╚═╝  ╚═╝╚═╝  ╚═╝╚═╝     ╚═╝╚══════╝",
)
SUBTITLE = "AGENT ORCHESTRATION FRAMEWORK"


def symbol(unicode_text, ascii_text):
    encoding = (sys.stdout.encoding or "").lower().replace("-", "")
    return unicode_text if encoding == "utf8" and os.environ.get("TERM") != "dumb" else ascii_text


def fit(text, cells):
    """Keep terminal controls out of labels and truncate at a display-cell boundary."""
    result = []
    used = 0
    for char in str(text):
        if not char.isprintable():
            char = " "
        size = 0 if unicodedata.combining(char) else 1 + (unicodedata.east_asian_width(char) in ("W", "F"))
        if used + size > cells:
            break
        result.append(char)
        used += size
    return "".join(result), used


def choose(title, labels):
    """Return the selected index, or None when the user goes back."""
    print(f"\n  {styled(title, '1')}")
    if os.environ.get("TERM", "dumb") == "dumb" or not sys.stdin.isatty():
        for i, label in enumerate(labels, 1):
            print(f"  {i}. {label}")
        while True:
            value = input("Number (q to leave): ").strip()
            if value.lower() == "q":
                return None
            if value.isascii() and value.isdecimal() and 1 <= int(value) <= len(labels):
                return int(value) - 1

    index = 0
    # Scroll long lists within the same small menu.
    size = min(8, len(labels), max(1, shutil.get_terminal_size().lines - 5))
    fd = sys.stdin.fileno()
    saved = termios.tcgetattr(fd)
    try:
        tty.setcbreak(fd, termios.TCSANOW)
        while True:
            first = min(max(0, index - size + 1), len(labels) - size)
            width = max(1, shutil.get_terminal_size().columns - 1)
            for offset, label in enumerate(labels[first:first + size], first):
                selected = offset == index
                number = f" {offset + 1} "
                prefix = ("  > " if selected else "    ") + number + "  "
                text = fit(label, max(0, width - len(prefix)))[0]
                keycap = styled(number, "1;36" if selected else "2")
                item = prefix[:4] + keycap + "  " + (styled(text, "1") if selected else text)
                print("\033[2K" + item)
            hint = "  Arrows move   Enter selects   q back" if width >= 38 else "  Arrows / Enter / q"
            print("\033[2K" + styled(hint[:width], "2"))
            sys.stdout.flush()
            key = os.read(fd, 1)
            if key in (b"q", b"Q", b"\x04", b""):
                return None
            if key in (b"\r", b"\n"):
                return index
            if key in b"123456789" and int(key) <= len(labels):
                return int(key) - 1
            if key == b"\x1b" and select.select([fd], [], [], 0.1)[0]:
                prefix = os.read(fd, 1)
                if prefix in (b"[", b"O") and select.select([fd], [], [], 0.1)[0]:
                    key = os.read(fd, 1)
                    if key == b"A":
                        index = (index - 1) % len(labels)
                    elif key == b"B":
                        index = (index + 1) % len(labels)
            print(f"\033[{size + 1}A", end="")
    finally:
        termios.tcsetattr(fd, termios.TCSADRAIN, saved)
        print(f"\033[{size + 2}A\r\033[J", end="", flush=True)
