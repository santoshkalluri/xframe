"""Look of the XFRAME app: one theme on the terminal's own colours, and glyphs.

Colour rules:
  - The terminal's default background and foreground everywhere. Nothing paints a background.
  - One accent (green), used sparingly. Red only for errors, yellow (amber) only for warnings
    and permission.
  - Two quiet text levels below normal, plus bold. They never use a palette slot a theme
    may redefine: Solarized Dark makes ANSI bright black the background colour, and text
    in it vanished (fourth tester). When the terminal reports its foreground and background
    (termprobe), the quiet levels are mixed from those two, as far toward the background as
    a fixed contrast allows (4.5:1 and 3:1, never under 3:1 unless the theme's own text is);
    the accent, warning and error colours are the terminal's own red, green and yellow,
    moved toward the foreground only when one would fall under 3:1. When the terminal
    reports nothing, quiet text is the normal text colour (the dim attribute falls under
    3:1 on low-contrast themes); with NO_COLOR it is the dim attribute.
"""

import json
import os

from rich.style import Style
from textual.theme import Theme


def _channels(color):
    return [int(color[i:i + 2], 16) for i in (1, 3, 5)]


def luminance(color):
    lin = [c / 12.92 if c <= 0.03928 else ((c + 0.055) / 1.055) ** 2.4 for c in (v / 255 for v in _channels(color))]
    return 0.2126 * lin[0] + 0.7152 * lin[1] + 0.0722 * lin[2]


def contrast(a, b):
    high, low = sorted((luminance(a), luminance(b)), reverse=True)
    return (high + 0.05) / (low + 0.05)


def mix(a, b, t):
    """a moved toward b by t (0..1)."""
    return "#" + "".join(f"{round(x + (y - x) * t):02x}" for x, y in zip(_channels(a), _channels(b)))


def quiet(fg, bg, target, start=0.0):
    """The colour furthest from fg toward bg (at least `start`) that keeps `target` contrast."""
    best = mix(fg, bg, start)
    step = start
    while step <= 0.8:
        candidate = mix(fg, bg, step)
        if contrast(candidate, bg) < target:
            break
        best = candidate
        step += 0.01
    return best, step


def readable(color, fg, bg, target=3.0):
    """color, moved toward fg only as far as needed to reach `target` against bg."""
    step = 0.0
    while contrast(mix(color, fg, step), bg) < target and step < 1.0:
        step += 0.02
    return mix(color, fg, min(step, 1.0))


try:
    REPORTED = json.loads(os.environ.get("XFRAME_COLORS") or "{}")
except ValueError:
    REPORTED = {}
KNOWN = all(isinstance(REPORTED.get(k), str) and len(REPORTED[k]) == 7 for k in ("fg", "bg")) and \
    "NO_COLOR" not in os.environ
LIGHT = (luminance(REPORTED["bg"]) > 0.18) if KNOWN else os.environ.get("XFRAME_BACKGROUND") == "light"

META_COLOURS = {"green": "#51cf66", "grey": "#8a8a8a", "red": "#ff6b6b", "violet": "#b197fc",
                "yellow": "#ffd43b"}

# CSS colour names for Textual and Rich colour names for code.
if KNOWN:
    _fg, _bg = REPORTED["fg"], REPORTED["bg"]
    _base = contrast(_fg, _bg)
    _floor = min(3.0, _base)                         # nothing quiet goes under 3:1
    DIM_COLOR, _t = quiet(_fg, _bg, max(_floor, min(4.5, _base * 0.85)), 0.0)
    DIMMER_COLOR, _ = quiet(_fg, _bg, _floor, _t)
    MUTED_CSS = DIMMER_COLOR

    def _role(slot, ansi):
        own = REPORTED.get(slot)
        if not own:
            if slot == "1" and not LIGHT:
                fixed = readable(META_COLOURS["red"], _fg, _bg)
                return fixed, fixed
            return ansi, f"ansi_{ansi}"
        if contrast(own, _bg) >= 3.0:
            return ansi, f"ansi_{ansi}"            # the theme's own colour is readable: keep it
        fixed = readable(own, _fg, _bg)
        return fixed, fixed
    GREEN, GREEN_CSS = _role("2", "green")
    YELLOW, YELLOW_CSS = _role("3", "yellow")
    RED, RED_CSS = _role("1", "red")
else:
    DIM_COLOR = DIMMER_COLOR = None
    MUTED_CSS = "ansi_default"
    GREEN, GREEN_CSS = "green", "ansi_green"
    YELLOW, YELLOW_CSS = "yellow", "ansi_yellow"
    RED, RED_CSS = "red", "ansi_red"

SELECTION_BACKGROUND = "#3d5a80"      # the mouse selection (Rich downgrades it on 256 colours)
SELECTION_FOREGROUND = "#ffffff"


THEME = Theme(
    name="xframe",
    primary=GREEN_CSS,
    secondary=GREEN_CSS,
    accent=GREEN_CSS,
    warning=YELLOW_CSS,
    error=RED_CSS,
    success=GREEN_CSS,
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
        "border": MUTED_CSS,
        "border-blurred": MUTED_CSS,
        "xf-muted": MUTED_CSS,
        "xf-quiet-color": DIM_COLOR or "ansi_default",
        "xf-quiet-style": "dim" if "NO_COLOR" in os.environ else "none",
        "xf-accent": GREEN_CSS,
        "block-cursor-foreground": "ansi_default",
        "block-cursor-background": "ansi_default",
        "block-cursor-text-style": "reverse",
        "input-cursor-background": "ansi_default",
        "input-cursor-foreground": "ansi_default",
        "input-cursor-text-style": "reverse",
        "input-selection-background": "ansi_default",
        "input-selection-foreground": "ansi_default",
        # What the mouse selects: a clear blue under readable white text, on every background.
        "screen-selection-background": SELECTION_BACKGROUND,
        "screen-selection-foreground": SELECTION_FOREGROUND,
        "scrollbar": MUTED_CSS,
        "scrollbar-hover": "ansi_default",
        "scrollbar-active": GREEN_CSS,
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
        "footer-key-foreground": GREEN_CSS,
    },
)

# Styles used when building text in code. Rich Style objects, not strings: Textual
# re-parses string styles with its own parser, which does not know every Rich name.
PLAIN = Style()
BOLD = Style(bold=True)
ACCENT = Style(color=GREEN)
ACCENT_BOLD = Style(color=GREEN, bold=True)
if KNOWN:
    DIM = Style(color=DIM_COLOR)
    DIMMER = Style(color=DIMMER_COLOR)
elif "NO_COLOR" in os.environ:
    DIM = DIMMER = Style(dim=True)       # no colour asked for: the dim attribute only
else:
    # Nothing reported: no palette slot is safe (a theme may make bright black its
    # background), and the dim attribute falls under 3:1 on low-contrast themes
    # (Solarized: 2.2:1, measured with tools/contrast_check.py). Quiet text is then the
    # normal text colour: less hierarchy, readable on every theme.
    DIM = DIMMER = PLAIN
ERROR = Style(color=RED)
ERROR_BOLD = Style(color=RED, bold=True)
WARN = Style(color=YELLOW)
WARN_BOLD = Style(color=YELLOW, bold=True)
WARN_DIM = Style(color=YELLOW)
# The same quiet level as a style string (Pygments token styles) and for thin lines.
QUIET_STRING = DIM_COLOR if KNOWN else ("dim" if "NO_COLOR" in os.environ else "none")
LINE = Style(color=MUTED_CSS) if KNOWN else (Style(dim=True) if "NO_COLOR" in os.environ else PLAIN)


def unicode_ok():
    """UTF-8 glyphs only when the locale says UTF-8.

    Python switches to UTF-8 even under LANG=C (PEP 538), so its stdout encoding
    says nothing about the terminal; the locale variables do.
    """
    if os.environ.get("XFRAME_ASCII"):
        return False
    if os.environ.get("TERM", "") in ("dumb", "linux", "vt100", "vt220"):
        return False
    return locale_is_utf8()


def locale_is_utf8(environ=None):
    """From the locale the USER set. Python itself rewrites LC_CTYPE to C.UTF-8 when the
    locale is C (PEP 538 coercion), so the launcher saves the user's values first
    (XFRAME_USER_LOCALE); without it, a C.UTF-8 next to a C or POSIX LANG is taken to be
    that coercion."""
    env = os.environ if environ is None else environ
    if "XFRAME_USER_LOCALE" in env:
        value = env["XFRAME_USER_LOCALE"]
    else:
        value = env.get("LC_ALL") or env.get("LC_CTYPE") or env.get("LANG") or ""
        coerced = env.get("LC_CTYPE", "").lower() in ("c.utf-8", "c.utf8") and not env.get("LC_ALL") \
            and env.get("LANG", "C") in ("C", "POSIX", "")
        if coerced:
            value = env.get("LANG", "C")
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
        self.half = "◐" if fancy else "~"
        self.tab_on = "━" if fancy else "="
        self.tab_off = "─" if fancy else "-"
        self.left_right = "←→" if fancy else "left/right"
        self.reply_bar = "▎" if fancy else "|"
        self.bar = "│" if fancy else "|"
        self.dash = "—" if fancy else "-"
        # Usage bars: full and empty cells (welcome, /usage) and the small ones (status line).
        # ASCII: "[####------]" (the brackets and the words carry the meaning without colour).
        self.bar_full, self.bar_empty = ("█", "░") if fancy else ("#", "-")
        self.meter_full, self.meter_empty = ("▰", "▱") if fancy else ("#", "-")

    def spin(self, frame):
        """One spinner frame; the app ticks every 80 ms, a frame lasts two ticks."""
        return self.spinner[(frame // 2) % len(self.spinner)]


_AGENT_COLOURS = {}
# API providers run on the Claude Code or the Codex program, but each is its own entry on screen:
# The extended ANSI slots keep these distinct on a 256-colour terminal too.
PROVIDER_COLOURS = (
    ("#5fafff", 75), ("#af87ff", 141), ("#ff87ff", 213), ("#ff5f87", 204),
    ("#ff8700", 208), ("#87d787", 114), ("#afff5f", 155), ("#00d7af", 43),
    ("#8787af", 103), ("#d75f5f", 167), ("#ffd7ff", 225), ("#d0d0d0", 252),
)


def provider_place(key):
    """Use saved creation order. Assign unused colours to collisions and retired entries."""
    import agents
    from agents.profiles import Provider
    palette_size = len(PROVIDER_COLOURS)
    entry = agents.get(key)
    if not entry.retired and entry.colour_place < palette_size:
        return entry.colour_place
    entries = sorted((adapter for adapter in map(agents.get, agents.ids()) if isinstance(adapter, Provider)),
                     key=lambda adapter: (adapter.retired, adapter.colour_place, adapter.id))
    taken = set()
    for adapter in entries:
        place = adapter.colour_place % palette_size
        if place in taken and len(taken) < palette_size:
            place = next(free for free in range(palette_size) if free not in taken)
        if adapter is entry:
            return place
        taken.add(place)


def agent_colour(key):
    """The agent's own accent as a Rich colour, or None without colour (NO_COLOR). From the
    adapter's starting point, moved toward the text colour only as far as needed for 3:1 on
    the reported background; with no colours reported, the adapter's ANSI slot (the theme's
    own cyan or yellow)."""
    if "NO_COLOR" in os.environ:
        return None
    import agents
    from rich.color import Color
    from agents.profiles import Provider
    adapter = agents.get(key) if agents.known(key) else None
    if isinstance(adapter, Provider):
        start, slot = PROVIDER_COLOURS[provider_place(key)]
        return (Color.parse(readable(start, REPORTED["fg"], REPORTED["bg"])) if KNOWN
                else Color.from_ansi(slot))
    if key not in _AGENT_COLOURS:
        start, slot = (adapter.colour, adapter.colour_slot) if adapter else ("#a0a0a0", 7)
        if KNOWN:
            _AGENT_COLOURS[key] = Color.parse(readable(start, REPORTED["fg"], REPORTED["bg"]))
        else:
            _AGENT_COLOURS[key] = Color.from_ansi(slot)
    return _AGENT_COLOURS[key]


def agent_style(key, bold=False):
    colour = agent_colour(key)
    return Style(color=colour, bold=bold) if colour is not None else (BOLD if bold else PLAIN)


def agent_css(key):
    """The same colour for Textual CSS (borders)."""
    colour = agent_colour(key)
    if colour is None:
        return "ansi_default"
    if colour.triplet is not None:
        return colour.triplet.hex
    if colour.number >= 16:
        return colour.get_truecolor().hex
    return f"ansi_{['black', 'red', 'green', 'yellow', 'blue', 'magenta', 'cyan', 'white'][colour.number % 8]}"


def meta_style(name, bold=False):
    """A colour of a reply's last line, made readable on the terminal's background (the same
    rule as the other colours); with NO_COLOR none at all."""
    if "NO_COLOR" in os.environ:
        return Style(bold=bold) if bold else PLAIN
    if not KNOWN:
        # The terminal said nothing about its colours: its own palette slots (which its theme
        # keeps readable) rather than fixed values that may vanish on a light background.
        slot = {"green": "green", "yellow": "yellow", "red": "red", "violet": "magenta"}.get(name)
        return Style(color=slot, bold=bold) if slot else (Style(bold=bold) if bold else PLAIN)
    colour = readable(META_COLOURS[name], REPORTED["fg"], REPORTED["bg"])
    return Style(color=colour, bold=bold)


def fill_style(used, size):
    """How full something is (a context window, a plan's usage): green under half, yellow from
    50%, red from 80%."""
    share = used / size if size else 0
    return meta_style("green" if share < 0.5 else "yellow" if share < 0.8 else "red")
