"""Look of the XFRAME app: one theme on the terminal's own colours, and glyphs.

Colour rules:
  - The terminal's default background and foreground everywhere. Nothing paints a background.
  - One accent, the wordmark green (the terminal's ANSI green), used sparingly.
  - Text levels: normal, dim (SGR 2), dimmer (ANSI bright black), plus bold.
  - Red only for errors, yellow (amber) only for warnings and permission.
"""

import os
import re
import select

from rich.style import Style
from textual.theme import Theme

LIGHT = os.environ.get("XFRAME_BACKGROUND") == "light"

THEME = Theme(
    name="xframe",
    primary="ansi_green",
    secondary="ansi_green",
    accent="ansi_green",
    warning="ansi_yellow",
    error="ansi_red",
    success="ansi_green",
    foreground="ansi_default",
    background="ansi_default",
    surface="ansi_default",
    panel="ansi_default",
    boost="ansi_default",
    dark=not LIGHT,
    ansi=True,
    variables={
        "ansi-background": "ansi_default",
        "ansi-foreground": "ansi_default",
        "border": "ansi_bright_black",
        "border-blurred": "ansi_bright_black",
        "block-cursor-foreground": "ansi_default",
        "block-cursor-background": "ansi_default",
        "block-cursor-text-style": "reverse",
        "input-cursor-background": "ansi_default",
        "input-cursor-foreground": "ansi_default",
        "input-cursor-text-style": "reverse",
        "input-selection-background": "ansi_default",
        "input-selection-foreground": "ansi_default",
        "screen-selection-background": "ansi_default",
        "screen-selection-foreground": "ansi_default",
        "scrollbar": "ansi_bright_black",
        "scrollbar-hover": "ansi_white",
        "scrollbar-active": "ansi_green",
        "scrollbar-background": "ansi_default",
        "scrollbar-background-hover": "ansi_default",
        "scrollbar-background-active": "ansi_default",
        "scrollbar-corner-color": "ansi_default",
        "markdown-h1-color": "ansi_default",
        "markdown-h1-background": "ansi_default",
        "markdown-h1-text-style": "bold",
        "markdown-h2-color": "ansi_default",
        "markdown-h2-background": "ansi_default",
        "markdown-h2-text-style": "bold",
        "markdown-h3-color": "ansi_default",
        "markdown-h3-background": "ansi_default",
        "markdown-h3-text-style": "bold",
        "markdown-h4-color": "ansi_default",
        "markdown-h4-background": "ansi_default",
        "markdown-h4-text-style": "bold",
        "markdown-h5-color": "ansi_default",
        "markdown-h5-background": "ansi_default",
        "markdown-h5-text-style": "bold",
        "markdown-h6-color": "ansi_default",
        "markdown-h6-background": "ansi_default",
        "markdown-h6-text-style": "bold",
        "link-color": "ansi_default",
        "link-background": "ansi_default",
        "link-style": "underline",
        "link-color-hover": "ansi_default",
        "link-background-hover": "ansi_default",
        "link-style-hover": "underline",
        "footer-background": "ansi_default",
        "footer-key-foreground": "ansi_green",
    },
)

# Styles used when building text in code. Rich Style objects, not strings: Textual
# re-parses string styles with its own parser, which does not know every Rich name.
# Two grey levels. SGR dim blends toward the background; the palette's bright black
# is a fixed grey. On a dark background bright black is the fainter of the two, on
# a light one it is the darker, so the levels swap to keep the same hierarchy.
PLAIN = Style()
BOLD = Style(bold=True)
ACCENT = Style(color="green")
ACCENT_BOLD = Style(color="green", bold=True)
DIM = Style(color="bright_black") if LIGHT else Style(dim=True)
DIMMER = Style(dim=True) if LIGHT else Style(color="bright_black")
ERROR = Style(color="red")
ERROR_BOLD = Style(color="red", bold=True)
WARN = Style(color="yellow")
WARN_BOLD = Style(color="yellow", bold=True)
WARN_DIM = Style(color="yellow", dim=True)


def unicode_ok():
    """UTF-8 glyphs only when the locale says UTF-8.

    Python switches to UTF-8 even under LANG=C (PEP 538), so its stdout encoding
    says nothing about the terminal; the locale variables do.
    """
    if os.environ.get("XFRAME_ASCII"):
        return False
    if os.environ.get("TERM", "") in ("dumb", "linux", "vt100", "vt220"):
        return False
    value = (os.environ.get("LC_ALL") or os.environ.get("LC_CTYPE") or os.environ.get("LANG") or "")
    return "utf-8" in value.lower() or "utf8" in value.lower()


class Glyphs:
    def __init__(self, fancy):
        self.fancy = fancy
        self.prompt = "❯" if fancy else ">"
        self.select = "❯" if fancy else ">"
        self.ok = "✓" if fancy else "+"
        self.fail = "✗" if fancy else "x"
        self.warn = "!"
        self.denied = "⊘" if fancy else "-"
        self.stop = "■" if fancy else "#"
        self.dot = "·" if fancy else "-"
        self.rule = "─" if fancy else "-"
        self.ellipsis = "…" if fancy else "..."
        self.up_down = "↑↓" if fancy else "up/down"
        self.enter = "enter"
        # Geometric quarter circles read well in common monospace fonts (braille dots do not).
        self.spinner = "◐◓◑◒" if fancy else "|/-\\"
        self.dot_on = "●" if fancy else "*"
        self.dot_off = "○" if fancy else "o"
        self.bar = "│" if fancy else "|"
        self.dash = "—" if fancy else "-"

    def spin(self, frame):
        """One spinner frame; the app ticks every 80 ms, a frame lasts two ticks."""
        return self.spinner[(frame // 2) % len(self.spinner)]


def detect_background(timeout=0.2):
    """Return "light" or "dark": XFRAME_BACKGROUND, else COLORFGBG, else ask the terminal (OSC 11)."""
    override = os.environ.get("XFRAME_BACKGROUND")
    if override in ("light", "dark"):
        return override
    colorfgbg = os.environ.get("COLORFGBG", "")
    if re.fullmatch(r"\d+;(?:\d+;)?\d+", colorfgbg):
        return "light" if int(colorfgbg.split(";")[-1]) in (7, 15) else "dark"
    try:
        import termios
        import tty
        fd = os.open("/dev/tty", os.O_RDWR | os.O_NOCTTY)
    except (OSError, ImportError):
        return "dark"
    try:
        saved = termios.tcgetattr(fd)
        tty.setraw(fd)
        try:
            os.write(fd, b"\x1b]11;?\x07")
            reply = b""
            while select.select([fd], [], [], timeout)[0]:
                reply += os.read(fd, 64)
                if reply.endswith((b"\x07", b"\x1b\\")):
                    break
        finally:
            termios.tcsetattr(fd, termios.TCSAFLUSH, saved)
    except (OSError, termios.error):
        return "dark"
    finally:
        os.close(fd)
    match = re.search(rb"rgb:([0-9a-fA-F]+)/([0-9a-fA-F]+)/([0-9a-fA-F]+)", reply)
    if not match:
        return "dark"
    red, green, blue = (int(part, 16) / (16 ** len(part) - 1) for part in match.groups())
    return "light" if 0.2126 * red + 0.7152 * green + 0.0722 * blue > 0.5 else "dark"
