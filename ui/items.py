"""Transcript items. Every item has the same 2-column gutter for its glyph.

All agent and user text arrives here already cleaned (textsafe.clean) and is
always wrapped in rich Text objects, so markup in it is never interpreted.
Each item can describe itself as a history record and be rebuilt from one.
"""

import io
import os
import re
import time

from pygments.token import Token
from rich.segment import Segment, Segments
from rich.style import Style
from rich.text import Text
from textual.containers import Horizontal, Vertical, VerticalScroll
from textual.geometry import Region
from textual.highlight import HighlightTheme
from textual.layout import DockArrangeResult
from textual.scrollbar import ScrollBarRender
from textual.widget import Widget
from textual.widgets import Markdown, Static
from textual.widgets._markdown import MarkdownFence

from textsafe import clean, one_line
from terminal_ui import SUBTITLE
from ui.theme import (ACCENT, ACCENT_BOLD, BOLD, DIM, DIMMER, ERROR, ERROR_BOLD, LINE, PLAIN, QUIET_STRING, WARN,
                      WARN_BOLD, WARN_DIM)
from version import VERSION
from workspace import relative_time, tilde


# How a stored task state looks: (label, style). Unknown states show as stored, dim.
TASK_LOOK = {"open": ("open", ACCENT), "closed": ("done", DIMMER)}


WINDOW_WORDS = {"7d": "week", "5h": "5 hours"}


def window_word(window):
    """ "week", "5 hours"; any other window an agent reports gets a plain label with its raw
    name, never a guess at what it means (Claude's "seven_day_overage_included": XFRAME cannot
    tell from the event what it counts)."""
    if window in WINDOW_WORDS:
        return WINDOW_WORDS[window]
    return f"other limit ({str(window).replace(' ', '_')})"


def footer_rows(rows):
    """The windows the footer shows: the week and 5 hours, plus any other window that is at
    its limit or nearly (95% or more, or reached): a limit is never left out."""
    import usage as _usage
    return [r for r in rows if r["window"] in WINDOW_WORDS or (not r.get("reset") and (
        r["status"] in _usage.LIMITED or r["percent"] >= 95))]


def bar_cells(percent, cells, limited=False):
    """How many of `cells` are filled, honest at the edges: none at 0%, at least one for
    any use above 0 (1% is visibly more than nothing), all of them only at 100% or when the
    agent says the limit is reached."""
    if limited or percent >= 100:
        return cells
    if percent <= 0:
        return 0
    return min(cells - 1, max(1, round(percent / 100 * cells)))


def usage_bar(g, percent, level, cells, small=False, tone=None):
    """A bar as Text: filled cells in the level's colour (normal, amber, red), the rest in the
    quiet colour (`tone` sets the filled colour instead). Without fancy glyphs: "[####------]"."""
    import os
    plain = not g.fancy or "NO_COLOR" in os.environ     # no colour: the shape alone must say it
    full, empty = (("#", "-") if plain else (g.meter_full, g.meter_empty) if small else (g.bar_full, g.bar_empty))
    filled = 0 if percent is None else bar_cells(percent, cells, level == "limit" and percent >= 100)
    if tone is not None and not plain:
        pass                                             # the caller's colour (the disk)
    elif not plain and percent is not None:
        from ui.theme import fill_style
        tone = fill_style(100 if level == "limit" else percent, 100)    # green, yellow from 50%, red from 80%
    else:
        tone = {"limit": ERROR, "warn": WARN}.get(level, PLAIN)
    out = Text()
    if plain:
        out.append("[", style=DIMMER)
    out.append(full * filled, style=tone)
    out.append(empty * (cells - filled), style=DIMMER)
    if plain:
        out.append("]", style=DIMMER)
    return out


def usage_entries(status, g, now=None):
    """What the usage block says for one agent: [(window word, percent or None, level, words)].
    Never a made-up number: no reading gives no percent and the plain reason."""
    import time as _time
    import usage as _usage
    now = now or _time.time()
    rows = list(status.usage or [])
    if not rows:
        return [("", None, "none", status.usage_note or "not known yet")]
    out = []
    # A window other than the week and 5 hours is listed only from 80% up (or at its limit).
    rows = [r for r in rows if r["window"] in WINDOW_WORDS or r.get("reset") is False and (
        r["status"] in _usage.LIMITED or r["percent"] >= 80)]
    for row in sorted(rows, key=lambda r: (r["window"] != "7d", r["window"])):     # the week first
        word = window_word(row["window"])
        resets = row["resets_at"] and row["resets_at"] > now
        when = f" {g.dot} resets {_usage.when_text(row['resets_at'])}" if resets else ""
        if row.get("reset"):
            out.append((word, None, "none", "reset, no reading since"))
        elif row["status"] in _usage.LIMITED or row["percent"] >= 100:
            out.append((word, 100.0, "limit", "limit reached" + when))
        else:
            seen = ""
            if now - row["observed"] > 3600:
                seen = f" {g.dot} seen {relative_time(row['observed'])}"
            out.append((word, row["percent"], _usage.level(row), f"{row['percent']:.0f}% used{when}{seen}"))
    return out


def footer_pieces(status, g, level, compact=False, clock=True):
    """One agent's part of the usage line at a level of detail: 0 with bars and reset times,
    1 without reset times, 2 without bars, 3 short ("week 34%"). Compact (when the disk item
    shares the line): one space after the name, no "used", and the reset day without its
    clock time unless `clock`."""
    import time as _time
    import usage as _usage
    from ui.theme import agent_style
    out = Text()
    out.append(status.name, style=agent_style(status.id, bold=True))    # the name bold, in the agent's colour
    if status.credit_balance:
        out.append(f"  {status.credit_balance}", style=DIMMER)
        return out
    rows = sorted(footer_rows(status.usage or []), key=lambda r: (r["window"] != "7d", r["window"]))
    if not rows and status.usage:
        out.append("  other limits in /usage", style=DIMMER)      # only windows the footer leaves out
        return out
    if not rows:
        words = "usage not shown" if (status.usage_note or "").startswith("not shown") else "no reading yet"
        out.append("  ")
        if level <= 1:
            out.append_text(usage_bar(g, None, "none", 10, small=True))
            out.append(" ")
        out.append(words, style=DIMMER)
        return out
    for number, row in enumerate(rows):
        word = window_word(row["window"])
        out.append(f"{' ' if compact and not number else '  '}{word} ", style=DIM)
        if row.get("reset"):
            percent, tone, words = None, DIMMER, ("reset, no reading since" if level <= 2 else "reset")
        elif row["status"] in _usage.LIMITED or row["percent"] >= 100:
            percent, tone, words = 100.0, ERROR, "limit reached"
        else:
            percent = row["percent"]
            tone = {"limit": ERROR, "warn": WARN}.get(_usage.level(row), PLAIN)
            words = f"{percent:.0f}% used" if level <= 2 and not compact else f"{percent:.0f}%"
        level_name = "limit" if percent == 100.0 and tone is ERROR else _usage.level(row)
        if level <= 1:
            out.append_text(usage_bar(g, percent, level_name, 10, small=True))
            out.append(" ")
        if percent is not None and not row.get("reset") and words.endswith(" used") and "NO_COLOR" not in os.environ:
            from ui.theme import fill_style
            out.append(words.removesuffix(" used"), style=fill_style(percent, 100))   # the number coloured
            out.append(" used", style=DIM)
        elif percent is not None and not row.get("reset") and "NO_COLOR" not in os.environ \
                and words.endswith("%"):
            from ui.theme import fill_style
            out.append(words, style=fill_style(percent, 100))
        else:
            out.append(words, style=tone)
        if level == 0 and not row.get("reset") and row["resets_at"] and row["resets_at"] > _time.time():
            when = _usage.when_text(row["resets_at"]) if clock else _usage.when_day(row["resets_at"])
            out.append(f" {g.dot} resets {when}", style=DIMMER)
    return out


def disk_amount(count):
    """Free space in words: whole GB from 10 GB, one decimal below, MB below 1 GB."""
    gb = count / 1e9
    if gb >= 10:
        return f"{gb:.0f} GB"
    if gb >= 1:
        return f"{gb:.1f} GB"
    return f"{max(0, count) / 1e6:.0f} MB"


def disk_change(change):
    """'1.2 GB gone' (less free space than when XFRAME started) or '0.4 GB freed'; nothing
    under 0.1 GB."""
    size = abs(change) / 1e9
    if size < 0.1:
        return ""
    amount = f"{size:.0f} GB" if size >= 10 else f"{size:.1f} GB"
    return f"{amount} {'gone' if change > 0 else 'freed'}"


def disk_tone(used):
    """The disk's colour by the share used: green below 80%, yellow from 80%, red from 90%."""
    from ui.theme import meta_style
    return meta_style("green" if used < 80 else "yellow" if used < 90 else "red")


def footer_disk(disk, g, level=0):
    """The disk item of the usage line: 0 'disk ▰▰▰ 74 GB free · 1.2 GB gone', 1 without the
    change, 2 without the bar ('disk 74 GB free')."""
    out = Text("disk ", style=DIM)
    tone = disk_tone(disk["used"])
    if level <= 1:
        out.append_text(usage_bar(g, disk["used"], "ok", 10, small=True, tone=tone))
        out.append(" ")
    plain = "NO_COLOR" in os.environ
    out.append(disk_amount(disk["free"]), style=PLAIN if plain else tone)
    out.append(" free", style=DIM)
    change = disk_change(disk.get("change", 0)) if level == 0 else ""
    if change:
        out.append(f" {g.dot} {change}", style=DIMMER)
    return out


def footer_usage(statuses, g, width, disk=None, simple=None):
    """The second footer line: every installed agent's usage, each with its name, always, and
    the disk to the right of them when its reading is known; with `simple` (True/False) "simple
    on" (green) or "simple off" (dim) at the right end. Narrow: with the disk, first the reset
    clock times go, then the disk's change, then its bar, then "simple", then the disk item;
    then (as without the disk) reset times, bars; "Claude Code week 34% · Codex week 19%" stays.
    Without the disk, "simple" is the first to go."""
    shown = [s for s in statuses if s.installed]
    if not shown and not disk:
        return Text("")
    tail = None if simple is None else Text("simple on" if simple else "simple off",
                                            style=ACCENT if simple else DIMMER)
    # (week level, compact, reset clock time, disk level or None, with "simple")
    ladder = [(level, False, True, None, False) for level in (0, 1, 2, 3)]
    if disk:
        ladder = [(0, True, True, 0, True), (0, True, False, 0, True), (0, True, False, 1, True),
                  (0, True, False, 2, True), (0, True, False, 2, False),
                  (0, True, False, None, False)] + [(level, True, False, None, False) for level in (1, 2, 3)]
    else:
        ladder = [(0, False, True, None, True)] + ladder
    for step, (level, compact, clock, disk_level, with_simple) in enumerate(ladder):
        with_simple = with_simple and tail is not None       # no item: the same steps without it
        parts = [footer_pieces(status, g, level, compact, clock) for status in shown]
        if disk_level is not None:
            parts.append(footer_disk(disk, g, disk_level))
        gap = f" {g.dot} " if level == 3 else "   " if compact else "     "
        line = Text("  ")
        for index, part in enumerate(parts):
            if index:
                line.append(gap, style=DIMMER)
            line.append_text(part)
        if with_simple:
            if line.cell_len + 3 + tail.cell_len > width:
                continue
            line.append(" " * (width - line.cell_len - tail.cell_len - 1))
            line.append_text(tail)
        if line.cell_len <= width or step == len(ladder) - 1:
            if line.cell_len > width:
                line.truncate(width, overflow="ellipsis")
            return line
    return line


def usage_text(rows, g, ages=True, limit=2):
    """'7d 18%' per reported window (shortest first), coloured by level; age when old. Empty if unknown."""
    import time as _time
    import usage as _usage
    out = Text()
    for row in list(rows)[:limit]:
        if out:
            out.append("  ")
        tone = {"limit": ERROR, "warn": WARN, "ok": DIM}[_usage.level(row)]
        out.append(f"{row['window']}\u00a0", style=DIMMER)     # "7d" and "1%" never split by a wrap
        if row.get("reset"):
            out.append("reset, no reading since", style=DIMMER)  # the old percent says nothing now
            continue
        out.append(f"{row['percent']:.0f}%", style=tone)
    current = [row for row in list(rows)[:limit] if not row.get("reset")]
    if out and ages and current:
        newest = max(row["observed"] for row in current)
        if _time.time() - newest > 3600:
            out.append(f" {g.dot} {relative_time(newest)}", style=DIMMER)
    return out


def task_look(state):
    return TASK_LOOK.get(state, (str(state).lower().replace("_", " "), DIM))


def plain(text, style=PLAIN):
    """Agent or user text as a Text object: never parsed as markup."""
    return Text(clean(text), style=style)


def cells(text):
    return Text(str(text)).cell_len


def cut(text, width, ellipsis="…"):
    """Fit text into width display cells, ending with an ellipsis when cut."""
    value = Text(str(text))
    if value.cell_len <= width:
        return value.plain
    value.truncate(max(0, width - cells(ellipsis)))
    return value.plain + ellipsis


def pad(text, width, ellipsis="…"):
    value = cut(text, width, ellipsis)
    return value + " " * max(0, width - cells(value))


def left_cut(text, width, ellipsis="…"):
    """Shorten from the left (for folders): the end of a path is the part that tells them apart."""
    text = str(text)
    if cells(text) <= width:
        return text
    out = ""
    for char in reversed(text):
        if cells(out) + cells(char) + cells(ellipsis) > width:
            break
        out = char + out
    return ellipsis + out


def middle(text, width, ellipsis="…"):
    """Shorten in the middle (for paths): keep the start and the end."""
    text = str(text)
    if cells(text) <= width:
        return text
    keep = max(1, width - cells(ellipsis))
    head = keep // 3
    tail = keep - head
    start = cut(text, head, "")
    end = text
    while cells(end) > tail:
        end = end[1:]
    return start + ellipsis + end


class OutsideSelection:
    """A part of the frame, not of the chat: a mouse selection that runs over it neither
    highlights nor copies it (Textual selects every widget between the two ends)."""
    ALLOW_SELECT = False

    @property
    def text_selection(self):
        return None

    def get_selection(self, selection):
        return None


class Gutter(Static):
    DEFAULT_CSS = "Gutter { width: 2; height: 1; }"
    ALLOW_SELECT = False          # a selection copies the words, not the glyph in front


class Item(Horizontal):
    """Base: gutter glyph + body."""
    DEFAULT_CSS = """
    Item { height: auto; margin-top: 1; }
    Item.tight { margin-top: 0; }
    Item > .body { width: 1fr; height: auto; }
    Item > .raw > Static { width: 1fr; height: auto; }
    """


class ReplyBlock(Vertical):
    """Everything one agent turn shows (replies, tools, notes, its footer), with a thin bar in
    the agent's own colour down its left edge."""
    DEFAULT_CSS = """
    ReplyBlock { height: auto; width: 1fr; margin-top: 1; }
    ReplyBlock > Item:first-child { margin-top: 0; }
    """

    def __init__(self, agent, glyphs, *children):
        super().__init__(*children)
        from ui.theme import agent_css
        self.agent = agent
        self.styles.border_left = ("wide" if glyphs.fancy else "ascii", agent_css(agent))


class UserMessage(Widget):
    """What you sent, as a full-width band: "❯ " in mid grey, the text in the normal text colour,
    and on the band's first line, at its right end, "→ Codex" (the arrow grey, the name in the
    agent's colour). A long or multi-line message wraps inside the band, continuation lines
    under the text; the text never runs under the tag. Without colour: today's plain line. A
    very long message (a large paste) is shown as its start and its size: it was sent in full.
    Selecting it gives the plain message."""
    DEFAULT_CSS = "UserMessage { height: auto; width: 1fr; margin-top: 1; }"
    SHOWN_LINES = 6

    def __init__(self, text, glyphs, agent=None, terminal=False, relay=None, label=None):
        super().__init__()
        self.text = text
        self.label = label              # the entry's name when it is not just the agent's ("Codex gpt-6.2-sol")
        self.relay = relay              # "Codex": "↪ with Codex's reply" after the text, in yellow
        self.glyphs = glyphs
        self.agent = agent              # who it went to: "→ Codex" at the right of the first line
        self.terminal = terminal        # a terminal-mode command: "$ " and "terminal", in green

    def shown_text(self):
        """The message as drawn (cleaned: nothing in it reaches the terminal as a control)."""
        from ui.composer import is_large, size_words
        if is_large(self.text):
            head = "\n".join(self.text[:4000].splitlines()[:self.SHOWN_LINES])
            return clean(head), f"{self.glyphs.ellipsis} {size_words(self.text)} in all, sent in full"
        return clean(self.text), ""

    def styles_of_band(self):
        """(band, prompt, text) styles, or None for the plain line (no colour allowed)."""
        if "NO_COLOR" in os.environ:
            return None
        band = self.band_colour()
        light = band == "#e4e4e4"
        mid, text = ("#6a6a6a", "#1c1c1c") if light else ("#8a8a8a", "#f0f0f0")   # the band sets its own text colour
        return Style(bgcolor=band), Style(color=mid, bgcolor=band), Style(color=text, bgcolor=band)

    @staticmethod
    def band_colour():
        from ui import theme
        return "#e4e4e4" if theme.LIGHT else "#3a3a3a"

    def lines(self, width):
        import agents
        from rich.console import Console
        from ui.theme import agent_style
        g = self.glyphs
        width = max(12, width)
        text, extra = self.shown_text()
        looks = self.styles_of_band()
        arrow = "→" if g.fancy else "->"
        tag = Text()
        prompt, prompt_look = g.prompt, None
        if self.terminal:
            from ui.theme import meta_style
            prompt = "$"
            prompt_look = meta_style("green", bold=True) + (looks[0] if looks else PLAIN)
            tag.append("terminal", style=meta_style("green") + (looks[0] if looks else PLAIN))
            tag.append(" ", style=looks[0] if looks else PLAIN)
        elif self.agent:
            tag.append(arrow + " ", style=looks[1] if looks else DIMMER)
            name_style = agent_style(self.agent)
            if looks:
                from ui import theme
                colour = name_style.color.triplet.hex if name_style.color and name_style.color.triplet else None
                if theme.KNOWN and colour:       # readable on the band's grey, not only on the terminal
                    name_style = Style(color=theme.readable(colour, theme.REPORTED["fg"], self.band_colour()))
                name_style = name_style + looks[0]
            label = self.label() if callable(self.label) else self.label     # live: names follow the entries
            tag.append(label or agents.name(self.agent), style=name_style)
            tag.append(" ", style=looks[0] if looks else PLAIN)
        console = Console(width=width, file=io.StringIO(), legacy_windows=False)
        mark = Text()
        if self.relay:
            from ui.theme import meta_style
            mark.append("   ")
            mark.append(f"{'↪' if g.fancy else '->'} with {self.relay}'s reply",
                        style=meta_style("yellow") + (looks[0] if looks else PLAIN))
        first_room = max(4, width - 2 - tag.cell_len - 2 - mark.cell_len)
        rest_room = max(4, width - 2)
        rows = []                       # plain text of each visual line
        for paragraph in text.split("\n"):
            remaining = paragraph
            while True:
                room = first_room if not rows else rest_room
                if not remaining:
                    if remaining == paragraph:
                        rows.append("")         # an empty line of the message
                    break
                piece = Text(remaining).wrap(console, room, overflow="fold")[0].plain
                rows.append(piece.rstrip())
                remaining = remaining[len(piece):].lstrip(" ") if len(piece) else ""
        out = []
        for index, row in enumerate(rows):
            line = Text(no_wrap=True)
            if looks is None:
                line.append((prompt + " ") if index == 0 else "  ", style=prompt_look or ACCENT_BOLD)
                line.append(row)
                if index == 0 and mark.plain:
                    line.append_text(mark)
                if index == 0 and tag.plain:
                    line.append("  ")
                    line.append_text(tag)
            else:
                band, prompt_style, text_style = looks
                line.append((prompt + " ") if index == 0 else "  ", style=prompt_look or prompt_style)
                line.append(row, style=text_style)
                if index == 0 and mark.plain:
                    if looks:
                        mark.stylize(looks[0], 0, 3)
                    line.append_text(mark)
                fill = width - line.cell_len - (tag.cell_len if index == 0 else 0)
                line.append(" " * max(0, fill), style=band)
                if index == 0:
                    line.append_text(tag)
            out.append(line)
        if extra:
            line = Text(no_wrap=True)
            line.append("  " + extra, style=(looks[1] if looks else DIMMER))
            if looks:
                line.append(" " * max(0, width - line.cell_len), style=looks[0])
            out.append(line)
        return out

    def render(self):
        return Text("\n", no_wrap=True).join(self.lines(self.size.width or self.app.size.width))

    def get_content_height(self, container, viewport, width):
        return len(self.lines(width))

    def get_selection(self, selection):
        """The plain message, not the band: all of it when the whole band is selected, else
        the selected part of the drawn lines without "❯ ", the indent and the "→ Codex" tag."""
        from ui.clipboard import plain_selection
        if selection.start is None and selection.end is None:
            return self.text, "\n"
        drawn = "\n".join(line.plain for line in self.lines(self.size.width or 80))
        return plain_selection(selection.extract(drawn), band=True), "\n"


class MonoCode(HighlightTheme):
    """One-accent rule: no colours in code, only weight and the dim level."""
    STYLES = {
        Token.Keyword: "bold",
        Token.Keyword.Constant: "bold",
        Token.Keyword.Namespace: "bold",
        Token.Keyword.Type: "bold",
        Token.Comment: f"{QUIET_STRING} italic",
        Token.Literal.String: QUIET_STRING,
        Token.Literal.String.Doc: f"{QUIET_STRING} italic",
        Token.Generic.Strong: "bold",
        Token.Generic.Emph: "italic",
    }


class MonoFence(MarkdownFence):
    @classmethod
    def highlight(cls, code, language, ansi=False, dark=False):
        from textual.highlight import highlight
        return highlight(code, language=language or None, theme=MonoCode)


class QuietMarkdown(Markdown):
    """Agent replies: headings and emphasis by weight only, quiet code blocks."""
    BLOCKS = {**Markdown.BLOCKS, "fence": MonoFence, "code_block": MonoFence}
    # One blank line between top-level blocks, put above each block except the first.
    # ':first-child' stays true while a reply streams in (':last-child' went stale and
    # dropped gaps). The '.level-0' class outranks Textual's own 'Markdown > MarkdownParagraph'.
    DEFAULT_CSS = """
    QuietMarkdown { padding: 0; margin: 0; }
    QuietMarkdown > MarkdownBlock.level-0 { margin: 1 0 0 0; }
    QuietMarkdown > MarkdownBlock.level-0:first-child { margin: 0 0 0 0; }
    QuietMarkdown MarkdownH1 { content-align: left top; text-style: bold underline; }
    QuietMarkdown MonoFence, QuietMarkdown MonoFence:ansi {
        padding: 0 0 0 2; background: ansi_default; color: ansi_default; }
    QuietMarkdown MonoFence > Label, QuietMarkdown MonoFence:ansi > Label { padding: 0; }
    QuietMarkdown MarkdownBlockQuote { border-left: outer $xf-muted !important; padding: 0 0 0 1;
                                       background: ansi_default; }
    QuietMarkdown MarkdownBullet { color: $xf-muted !important; }
    QuietMarkdown MarkdownHorizontalRule { border-bottom: solid $xf-muted; }
    QuietMarkdown MarkdownBlock:dark > .code_inline,
    QuietMarkdown MarkdownBlock:light > .code_inline,
    QuietMarkdown MarkdownBlock > .code_inline { text-style: bold; color: ansi_default; background: ansi_default; }
    QuietMarkdown MarkdownTableContent > .header { color: ansi_default; }
    QuietMarkdown MarkdownTable, QuietMarkdown MarkdownTable:light { background: ansi_default; }
    QuietMarkdown MarkdownTableContent { keyline: thin $xf-muted; }
    QuietMarkdown.ascii MarkdownBlockQuote { border-left: ascii $xf-muted !important; }
    QuietMarkdown.ascii MarkdownHorizontalRule { border-bottom: ascii $xf-muted; }
    QuietMarkdown.ascii MarkdownTableContent { keyline: none; }
    """
    ASCII_BULLETS = ["- ", "* ", "+ ", "- ", "* "]


def parser():
    """GFM-like Markdown for agent replies.

    No auto-linking ('worker.py' is a file name, not a web address), and a single
    newline is a line break, as terminal agents show it (Markdown would join the lines).
    """
    from markdown_it import MarkdownIt

    def line_breaks(state):
        for token in state.tokens:
            for child in token.children or ():
                if child.type == "softbreak":
                    child.type = "hardbreak"
    md = MarkdownIt("gfm-like", {"linkify": False})
    md.core.ruler.push("xframe_line_breaks", line_breaks)
    return md


class Reply(Item):
    """One segment of agent text, streamed as Markdown.

    The view keeps at most LIMIT characters of one segment so a runaway agent cannot
    freeze the screen; the full text still goes to the history log (up to its own cap).
    """
    LIMIT = 200_000

    RAW_EVERY = 0.1                # while it streams, the plain text is redrawn at most this often (s)
    RAW_PIECE = 1200               # finished lines are kept in pieces of about this many characters
    RAW_SPARE = 10                 # spare rows under the growing tail (each new height is a layout)

    def __init__(self, streaming):
        super().__init__()
        self.streaming = streaming     # opened by deltas, waiting for its final text
        self.source = ""
        self.markdown = QuietMarkdown(open_links=False, classes="body", parser_factory=parser)
        # While the text arrives it is shown plain (Markdown re-parsed on every delta is what
        # made typing lag); when the segment is finished it becomes Markdown (finish).
        # Finished lines go into pieces that are never redrawn; only the growing tail is.
        self.raw = Vertical(Static(""), classes="body raw") if streaming else None
        self.raw_done = 0              # characters of source already in the fixed pieces
        self.raw_at = 0.0
        self.raw_timer = None

    def on_mount(self):
        if not self.app.glyphs.fancy:
            self.markdown.BULLETS = QuietMarkdown.ASCII_BULLETS
            self.markdown.add_class("ascii")

    def compose(self):
        yield Gutter("")
        yield self.raw if self.raw is not None else self.markdown

    async def write(self, delta):
        before = len(self.source)
        self.source += delta
        if before >= self.LIMIT or self.raw is None:
            return
        wait = self.RAW_EVERY - (time.monotonic() - self.raw_at)
        if wait <= 0:
            self.show_raw()
        elif self.raw_timer is None:
            self.raw_timer = self.set_timer(wait, self.show_raw)

    def show_raw(self):
        """The text so far, plain (the raw characters), wrapped under the same gutter: finished
        lines in fixed pieces, the growing tail in the last one."""
        self.raw_timer = None
        self.raw_at = time.monotonic()
        raw = self.raw
        if raw is None or not raw.is_attached or not raw.children:
            return
        text = self.source[: self.LIMIT]
        tail = raw.children[-1]
        width = tail.size.width

        def rows(shown):
            return len(shown.wrap(self.app.console, width)) if width else 0
        shown = Text(text[self.raw_done:])
        if width and rows(shown) <= getattr(tail, "room", 0):
            tail.update(shown, layout=False)                 # most updates: a repaint, no layout
            return
        # A new height: a layout of the whole chat (what made typing lag). Done once for many
        # updates: finished lines go into a fixed piece, and the tail gets spare rows again.
        cut = text.rfind("\n", self.raw_done)
        if cut - self.raw_done >= self.RAW_PIECE:
            raw.mount(Static(Text(text[self.raw_done:cut])), before=tail)
            self.raw_done = cut + 1
            shown = Text(text[self.raw_done:])
        if width:
            tail.room = rows(shown) + self.RAW_SPARE
            tail.styles.height = tail.room
        tail.update(shown)
        follow = getattr(getattr(self.app, "transcript", None), "follow", None)
        if follow is not None:                               # taller now: the view follows it at once
            self.app.transcript.call_after_refresh(follow)

    def shown(self, text):
        if len(text) <= self.LIMIT:
            return text
        hidden = len(text) - self.LIMIT
        return text[: self.LIMIT] + f"\n\n*… {hidden:,} more characters not shown here*\n"

    async def finish(self, text=None):
        """The segment is finished: its plain text becomes Markdown (the final text, when given,
        is authoritative)."""
        if self.raw_timer is not None:
            self.raw_timer.stop()
            self.raw_timer = None
        raw, self.raw = self.raw, None
        if raw is not None and raw.is_attached:
            # The Markdown goes in under the plain text and is filled before the plain text
            # goes: the reply never shrinks to nothing in between (no jump).
            await self.mount(self.markdown, after=raw)
            await self.markdown.update(self.shown(text if text is not None else self.source))
            if text is not None:
                self.source = text
            await raw.remove()
            self.streaming = False
            return
        if text is not None and text != self.source:
            self.source = text
            await self.markdown.update(self.shown(text))
        elif self.source and self.markdown.source != self.shown(self.source):
            await self.markdown.update(self.shown(self.source))
        self.streaming = False


class ToolRow(Item):
    """name  summary   with a live state glyph; failed calls show their first output lines."""
    DEFAULT_CSS = """
    ToolRow > Vertical { width: 1fr; height: auto; }
    ToolRow .head { width: 1fr; height: 1; text-wrap: nowrap; text-overflow: ellipsis; }
    ToolRow .output { width: 1fr; height: auto; border-left: solid $xf-muted; padding: 0 0 0 1; }
    ToolRow.ascii .output { border-left: ascii $xf-muted; }
    """

    def __init__(self, event, glyphs):
        super().__init__()
        self.glyphs = glyphs
        self.tool_id = event.id
        self.tool_name = event.name or "tool"
        self.summary = event.summary
        self.state = "running"
        self.output = ""
        self.frame = 0
        self.glyph_cell = Gutter()
        self.head_cell = Static(classes="head")
        self.output_cell = Static(classes="output")
        self.output_cell.display = False
        if not glyphs.fancy:
            self.add_class("ascii")

    def compose(self):
        yield self.glyph_cell
        with Vertical():
            yield self.head_cell
            yield self.output_cell

    def on_mount(self):
        self.refresh_view()

    def apply(self, event):
        if event.name:
            self.tool_name = event.name
        if event.summary:
            self.summary = event.summary
        if event.output:
            self.output = event.output
        # A denial is final; a late "error" result for the same call must not undo it.
        if not (self.state == "denied" and event.state != "denied"):
            self.state = event.state
        self.refresh_view()

    def stop(self):
        if self.state == "running":
            self.state = "stopped"
            self.refresh_view()

    def tick(self, frame):
        if self.state == "running" and self.glyphs.spin(frame) != self.glyphs.spin(self.frame):
            self.frame = frame                   # one cell, its size never changes: no layout
            self.glyph_cell.update(Text(self.glyphs.spin(frame), style=ACCENT), layout=False)

    def refresh_view(self):
        g = self.glyphs
        glyph = {"running": Text(g.spin(self.frame), style=ACCENT),
                 "ok": Text(g.ok, style=DIM),           # one level above the grey text, below red
                 "error": Text(g.fail, style=ERROR_BOLD),
                 "denied": Text(g.denied, style=WARN_BOLD),
                 "stopped": Text(g.stop, style=DIMMER)}[self.state]
        # Both cells have a fixed height and width. A status change only repaints
        # them; the optional error output below still participates in layout.
        self.glyph_cell.update(glyph, layout=False)
        head = Text()
        head.append(clean(self.tool_name), style=BOLD if self.state != "ok" else PLAIN)
        if self.summary:
            head.append("  ")
            head.append(clean(self.summary), style=DIM)
        if self.state == "denied":
            head.append("  permission denied", style=WARN)
        elif self.state == "stopped":
            head.append("  stopped", style=DIMMER)
        self.head_cell.update(head, layout=False)
        show = self.state == "error" and self.output.strip()
        if show:
            lines = [line.rstrip() for line in clean(self.output).splitlines() if line.strip()]
            extra = len(lines) - 3
            shown = lines[:3]
            if extra > 0:
                shown.append(f"{g.ellipsis} {extra} more line{'s' if extra > 1 else ''}")
            text = Text()
            # The bar is the cell's left border, so wrapped lines keep it too.
            for index, line in enumerate(shown):
                if index:
                    text.append("\n")
                text.append(cut(line, 400, g.ellipsis), style=DIM)
            self.output_cell.update(text)
        self.output_cell.display = bool(show)


class Line(Item):
    """A note with optional detail lines: errors, warnings, info, turn footers."""
    DEFAULT_CSS = """
    Line > Vertical { width: 1fr; height: auto; }
    Line .main { width: 1fr; height: auto; }
    Line.single .main { height: 1; text-wrap: nowrap; text-overflow: ellipsis; }
    Line.nowrap .main { text-wrap: nowrap; text-overflow: ellipsis; }
    Line .detail { width: 1fr; height: auto; }
    """

    def __init__(self, glyph, text, *, glyph_style=PLAIN, style=PLAIN, detail="", tight=False,
                 single=False, body=None):
        classes = " ".join(c for c in ("tight" if tight else "", "single" if single else "") if c)
        super().__init__(classes=classes)
        self.glyph = Text(glyph, style=glyph_style)
        self.text = text if isinstance(text, Text) else plain(text, style)
        self.body = body          # a laid-out version (columns that wrap in place), if any
        self.detail = detail

    def compose(self):
        yield Gutter(self.glyph)
        with Vertical():
            yield Static(self.body if self.body is not None else self.text, classes="main")
            if self.detail:
                yield Static(plain(self.detail, DIMMER), classes="detail")


def error_line(glyphs, text, detail=""):
    return Line(glyphs.fail, text, glyph_style=ERROR_BOLD, style=ERROR, detail=detail)


REFUSAL = re.compile(r"safeguards flagged.*?can't respond to this message with (.+?)\.(?:\s|$)", re.S)
REQUEST_ID = re.compile(r"Request ID:\s*(\S+)")


def first_sentence(text):
    """Up to the first full stop that ends a sentence (not one inside a version or a URL)."""
    match = re.search(r"[.!?](?=\s+[A-Z(`\[]|\s*$)", text)
    return text[:match.end()].strip() if match else text.strip()


def agent_error(glyphs, text, detail="", agent=None):
    """An error an agent reported, in plain words, never a wall: the first sentence in the error
    colour and at most two quiet lines. A model's safety refusal (Claude: "... safeguards flagged
    this message ... can't respond to this message with Fable 5.2 ...") says what it is and
    what to do. The full text stays in the database (the turn's event log)."""
    whole = " ".join(f"{text} {detail}".split())
    refusal = REFUSAL.search(whole)
    if refusal:
        model = refusal.group(1).strip().split()[0].lower()
        request = REQUEST_ID.search(whole)
        main = Text()                # no base style: each line keeps its own colour
        main.append(f"Claude's {model} model refused this message (its safety filter, not a fault in XFRAME).",
                    style=ERROR)
        down = "↓" if glyphs.fancy else "down"
        main.append(f"\nHold Tab and press {down} to pick another model, then send again.", style=PLAIN)
        if request:
            main.append(f"\nrequest id {request.group(1)}", style=DIMMER)
        return Line(glyphs.fail, main, glyph_style=ERROR_BOLD)
    if len(whole) <= 160:
        return error_line(glyphs, text, detail)
    head = first_sentence(whole)
    if len(head) > 160:
        head = cut(head, 160, glyphs.ellipsis)
    main = Text()
    main.append(head, style=ERROR)
    rest = whole[len(head):].strip() if whole.startswith(head) else ""
    if rest:
        main.append("\n" + cut(rest, 120, glyphs.ellipsis), style=DIMMER)
        main.append("\nthe full text is kept in this chat's history", style=DIMMER)
    return Line(glyphs.fail, main, glyph_style=ERROR_BOLD)


def warn_line(glyphs, text):
    return Line(glyphs.warn, text, glyph_style=WARN_BOLD, style=WARN)


def config_line(glyphs, text):
    """An agent's own configuration warning: one quiet line (it is your own setup, shown once
    per conversation)."""
    return Line(glyphs.warn, text, glyph_style=DIMMER, style=DIMMER, single=True)


def info_line(glyphs, text, tight=False):
    line = Line("", text, style=DIM, tight=tight)
    line.note = True                     # a quiet note: notes in a row are drawn without a gap
    return line


def footer_line(glyphs, parts):
    return Line("", Text(f" {glyphs.dot} ".join(parts), style=DIMMER))


def reply_from_text(text):
    """A finished reply (history replay, benchmark packet)."""
    reply = Reply(streaming=False)
    reply.source = text
    reply.markdown = QuietMarkdown(reply.shown(text), open_links=False, classes="body", parser_factory=parser)
    from ui.theme import unicode_ok
    if not unicode_ok():
        reply.markdown.BULLETS = QuietMarkdown.ASCII_BULLETS
        reply.markdown.add_class("ascii")
    return reply


RAINBOW = ("#ff4d4d", "#ff8c3d", "#ffd23d", "#5fd75f", "#3dd7d7", "#5f8fff", "#b46bff")


def agent_dots(glyphs, took_part):
    """One cell for a list row: a dot in each agent's colour for every agent that took part in
    the conversation, packed to the left (Codex first), padded to one fixed width so the
    titles after it line up. (text, per-character styles)."""
    import agents
    from ui.theme import agent_style
    ids = agents.ids()
    order = sorted(ids, key=lambda key: (agents.get(key).tab_position, ids.index(key)))
    present = [key for key in order if key in took_part]
    text = glyphs.dot_on * len(present) + " " * (len(order) - len(present))
    return text, tuple(agent_style(key) for key in present) + (PLAIN,) * (len(order) - len(present))


def append_cell(out, cell, style):
    """A table cell; style may be one style or one per character (agent_dots)."""
    if isinstance(style, tuple):
        for char, char_style in zip(cell, style + (PLAIN,) * len(cell)):
            out.append(char, style=char_style)
    else:
        out.append(cell, style=style)


def one_line_mark(glyphs):
    """ "[X] FRAME" in bold: red/orange at the X through yellow, green, cyan, blue to violet at
    the E (each colour kept readable on the reported background); plain bold without colour."""
    from ui import theme
    text = "[X] FRAME"
    if "NO_COLOR" in os.environ or not glyphs.fancy:
        return Text(text, style=BOLD)
    out = Text()
    letters = [i for i, ch in enumerate(text) if ch != " "]
    for position, ch in enumerate(text):
        if ch == " ":
            out.append(ch)
            continue
        colour = RAINBOW[round(letters.index(position) * (len(RAINBOW) - 1) / (len(letters) - 1))]
        if theme.KNOWN:
            colour = theme.readable(colour, theme.REPORTED["fg"], theme.REPORTED["bg"])
        out.append(ch, style=Style(color=colour, bold=True))
    return out


LOGO_STOPS = ("#ff8c3d", "#d7e03d", "#5fd75f", "#3dd7c0", "#5f8fff", "#b46bff")   # the logo's rainbow, left to right


def rainbow_subtitle(glyphs):
    """AGENT ORCHESTRATION FRAMEWORK under the big logo in the logo's rainbow, bold, one colour per
    letter (blended between the stops; each kept readable on the reported background). Plain
    without colour, without fancy glyphs, when the big logo is not shown in colour, or when the
    terminal did not report its colours (then no colour can be made sure to be readable)."""
    from ui import opening, theme
    if "NO_COLOR" in os.environ or not glyphs.fancy or opening.mode(glyphs) != "logo" or not theme.KNOWN:
        return Text(SUBTITLE, style=PLAIN)
    out = Text()
    last = max(1, len(SUBTITLE) - 1)
    for index, ch in enumerate(SUBTITLE):
        spot = index / last * (len(LOGO_STOPS) - 1)
        low = min(int(spot), len(LOGO_STOPS) - 2)
        colour = theme.mix(LOGO_STOPS[low], LOGO_STOPS[low + 1], spot - low)
        colour = theme.readable(colour, theme.REPORTED["fg"], theme.REPORTED["bg"])
        out.append(ch, style=Style(color=colour, bold=True))
    return out


class Welcome(Static):
    """The banner (one of ui.banners, picked per launch), the subtitle, a facts block (xframe
    version, agents, here: folder and chats), ONE jobs line, the recent chats list, and one tip.
    Lays itself out for its width.

    facts: {"agents": [Agent] or None while probing, "recent": [session rows], "chats": n,
            "tasks": (open, done, running) old job cards, "jobs": [{state, needs, ...}]}
    Empty sections are left out.
    """
    DEFAULT_CSS = "Welcome { width: 1fr; height: auto; padding: 1 0 0 0; }"

    def __init__(self, glyphs, workspace_path, facts, tip=""):
        super().__init__()
        self.glyphs = glyphs
        self.workspace_path = workspace_path
        self.facts = facts
        self.tip = tip
        self.intro = None                 # ui.intro.Intro while the opening plays
        self._frames = {}                 # logo set width -> ui.opening.Frames

    @property
    def agents(self):
        return self.facts.get("agents")

    def set_facts(self, facts):
        self.facts = facts
        self.refresh(layout=True)

    short = False      # the pixel logo is left out (a card shown under the welcome at start needs the room)

    def layout(self):
        """(logo frames or None, tip shown, recent rows, compact): the largest logo set that fits
        the screen's width and height (5 rows from 20 screen rows, 4 from 14), with the whole welcome fitting
        above the input (the tip goes first, then the recent list gets shorter, before a smaller
        logo; with no set at all the one-line "[X] FRAME")."""
        from ui import opening
        width, height = self.app.size.width, self.app.size.height
        cap = 5 if height >= 20 else 4 if height >= 14 else 0    # logo rows: at most about a quarter of the screen
        room = height - 7                      # the transcript area (input, its two rules, footer, padding)
        sets = [e for e in (opening.sets() if opening.mode(self.glyphs) == "logo" and not self.short else [])
                if e[0] + 4 <= width and e[1] <= cap]
        # (tip, recent rows, compact: no version line, no blank line under the tagline)
        trims = [(True, None, False), (False, None, False), (False, 2, False), (False, 1, False),
                 (False, 0, False), (False, 0, True)]
        lines = {trim: self.body(self.body_width(), *trim).plain.count("\n") + 1 for trim in trims}
        for entry in sorted(sets, key=lambda e: -e[0]):
            for trim in trims:
                if entry[1] + (1 if trim[2] else 2) + lines[trim] <= room:
                    return (self.frames_for(entry), *trim)
        for trim in trims:                     # no logo fits: the one-line mark
            if 2 + lines[trim] <= room:
                return (None, *trim)
        return (None, False, 0, "bare")        # a very small window: the one-line mark only

    def frames_for(self, entry):
        from ui import opening
        if entry[0] not in self._frames:
            self._frames[entry[0]] = opening.Frames(entry)
        return self._frames[entry[0]]

    def logo(self, width=None):
        return self.layout()[0]

    def big(self, width=None):
        return self.logo() is not None

    def render(self):
        text = self.full()
        if self.intro is None:
            return text
        if self.logo() is not self.intro.frames:
            self.intro.finish()               # resized to another set or none: its still, now
            return text
        index = self.intro.frame()
        if index == -1:
            return text
        lines = text.split("\n")
        rows = self.intro.frames.rows
        shown = self.intro.frames.texts[index] if index is not None else [Text("")] * rows
        out = [Text("  ").append_text(line) if index is not None else line for line in shown] + lines[rows:]
        return Text("\n", no_wrap=True, overflow="ellipsis").join(out)

    def body_width(self):
        """The width the facts may use: they never run under the status box at the top right."""
        return max(10, self.size.width or self.app.size.width)

    def full(self):
        width = self.body_width()
        logo, tip, recent_limit, compact = self.layout()
        out = Text(no_wrap=True, overflow="ellipsis")
        gutter = "  "
        if logo is not None:
            for line in logo.still():
                out.append(gutter)
                out.append_text(line)
                out.append("\n")
            out.append(gutter)
            out.append_text(rainbow_subtitle(self.glyphs))      # the logo's rainbow, letter by letter
            out.append("\n")
        else:
            # The one-line mark: the logo's rainbow, bold, or plain bold without colour or fancy glyphs.
            out.append(gutter)
            out.append_text(one_line_mark(self.glyphs))
            out.append("\n")
        if not compact:
            out.append("\n")
        if compact != "bare":
            out.append_text(self.body(width, tip, recent_limit, compact))
        out.rstrip()
        return out

    def body(self, width, tip=True, recent_limit=None, compact=False):
        """Everything under the mark: version, agents, here, jobs (one line), recent, tip."""
        g = self.glyphs
        out = Text(no_wrap=True, overflow="ellipsis")
        gutter = "  "
        label_width = 11 if width >= 40 else 0
        avail = max(4, width - 2 - label_width)

        def label(text):
            out.append(gutter + (text if label_width else "").ljust(label_width), style=DIMMER)

        def table(name, rows):
            """rows: lists of (text, style). Columns line up; the widest gives way, never wraps."""
            if not rows:
                return
            columns = max(len(r) for r in rows)
            widths = [max(cells(r[c][0]) if c < len(r) else 0 for r in rows) for c in range(columns)]
            while sum(widths) + 2 * (columns - 1) > avail and max(widths) > 6:
                widths[widths.index(max(widths))] -= 1
            for index, row in enumerate(rows):
                label(name if index == 0 else "")
                used = 0
                for column, (text, style) in enumerate(row):
                    last = column == len(row) - 1
                    room = min(widths[column], avail - used)
                    if room <= 0:
                        break
                    cell = cut(text, room, g.ellipsis) if last else pad(text, room, g.ellipsis)
                    append_cell(out, cell, style)
                    used += cells(cell)
                    if not last and used + 2 <= avail:
                        out.append("  ")
                        used += 2
                out.append("\n")

        if not compact:
            out.append(gutter + "xframe " + VERSION + "\n", style=DIM)
        agents = self.facts.get("agents")
        label("agents")
        if agents is None:
            out.append("detecting" + g.ellipsis + "\n", style=DIMMER)
        else:
            used = 0
            for agent in agents:        # each a Status (agents/base.py): real state only
                ready = agent.state == "ready"
                quiet = agent.state in ("checking", "not installed")
                piece = Text()
                piece.append(g.dot_on if ready else g.dot_off,
                             style=ACCENT if ready else (DIMMER if quiet else WARN))
                piece.append("  " + agent.name, style=PLAIN if agent.installed else DIMMER)   # wide circles
                if agent.version:
                    piece.append(" " + agent.version, style=DIM)
                if not ready:
                    words = {"checking": "checking" + g.ellipsis}.get(agent.state, agent.state)
                    if agent.state in ("cannot start", "limit reached", "did not answer"):
                        words = agent.reason
                    elif agent.state == "login unknown":
                        words = f"login unknown: {agent.reason}"
                    piece.append(f" {g.dot} ", style=DIMMER)
                    piece.append(words, style=DIMMER if quiet else (ERROR if agent.state == "limit reached"
                                                                    else WARN))
                broken = agent.state in ("cannot start", "did not answer", "not installed")
                # The model the next message uses: the same words as the footer, at once.
                shown = self.app.shown_model(agent.id) if hasattr(self.app, "shown_model") else " · ".join(
                    [*([agent.model] if agent.model else []), *([f"{agent.effort} effort"] if agent.effort else [])])
                if agent.installed and not broken and shown:
                    piece.append(f" {g.dot} ", style=DIMMER)
                    piece.append(shown.replace(" · ", f" {g.dot} "), style=DIM)
                if agent.installed and agent.folder_login:
                    piece.append(f" {g.dot} ", style=DIMMER)
                    piece.append(agent.folder_login, style=WARN)
                if piece.cell_len > avail:
                    # Too long for one line: wrap it under itself, never back to column 0.
                    from rich.console import Console
                    if used:
                        out.append("\n")
                        label("")
                    for index, part in enumerate(piece.wrap(Console(width=avail), avail)):
                        if index:
                            out.append("\n")
                            label("")
                        out.append_text(part)
                    used = avail
                    continue
                if used and used + 3 + piece.cell_len > avail:
                    out.append("\n")
                    label("")
                    used = 0
                elif used:
                    out.append("   ")
                    used += 3
                out.append_text(piece)
                used += piece.cell_len
            out.append("\n")

        cards = self.facts.get("tasks", (0, 0, 0))[0]          # old job cards still open
        jobs = self.facts.get("jobs") or []
        chats = self.facts.get("chats", 0)
        label("here")
        place = middle(tilde(self.workspace_path), max(8, avail - 40), g.ellipsis)
        out.append(place, style=PLAIN)
        out.append(cut(f" {g.dot} {chats} chat{'s' if chats != 1 else ''}", max(0, avail - cells(place)),
                       g.ellipsis) + "\n", style=DIM)
        if jobs or cards:
            label("jobs")
            out.append_text(self.jobs_line(jobs, cards, avail))
            out.append("\n")

        recent = (self.facts.get("recent") or [])[:recent_limit]
        if recent:
            rows = []
            for item in recent:
                row = [agent_dots(g, item["agents"]), (one_line(item["title"], 200), PLAIN)]
                if avail >= 60:
                    row.append((relative_time(item["updated"]), DIMMER))
                rows.append(row)
            table("recent", rows)
        if self.tip and tip:
            label("tip")
            out.append(cut(self.tip, avail, g.ellipsis) + "\n", style=DIM)
        out.rstrip()
        return out

    def jobs_line(self, jobs, cards, avail):
        """Summarize running, waiting, and finished jobs on one line."""
        needs = sum(j["state"] == "active" and bool(j.get("needs")) for j in jobs)
        working = sum(j["state"] == "active" and bool(j.get("running")) for j in jobs)
        waiting = sum(j["state"] == "active" for j in jobs) - working - needs
        done = sum(j["state"] == "done" for j in jobs)
        line = Text(no_wrap=True)
        line.append(f"{working} working", style=ACCENT if working else DIM)
        if waiting:
            line.append(f" {self.glyphs.dot} {waiting} waiting", style=DIM)
        line.append(f" {self.glyphs.dot} ", style=DIM)
        line.append(f"{needs} needs you", style=WARN if needs else DIM)
        line.append(f" {self.glyphs.dot} {done} done {self.glyphs.dot} {cards} old card{'s' if cards != 1 else ''}",
                    style=DIM)
        shortcut = "   alt+t: all jobs"
        if waiting and line.cell_len + len(shortcut) > avail:
            shortcut = " alt+t"
        line.append(shortcut, style=DIMMER)
        if line.cell_len > avail:
            ellipsis = self.glyphs.ellipsis
            line.truncate(max(0, avail - cells(ellipsis)))
            line.append(ellipsis, style=DIMMER)
        return line


class QuietScrollBar(ScrollBarRender):
    """One column: a thin dim line for the thumb, no track."""
    GLYPH = "│"

    @classmethod
    def render_bar(cls, size=25, virtual_size=50, window_size=20, position=0, thickness=1,
                   vertical=True, back_color=None, bar_color=None):
        if not vertical:
            return super().render_bar(size, virtual_size, window_size, position, thickness,
                                      vertical, back_color, bar_color)
        blank = " " * thickness
        if window_size and size and virtual_size and size != virtual_size and virtual_size > window_size:
            thumb = max(1, round(window_size * size / virtual_size))
            start = round((size - thumb) * position / (virtual_size - window_size))
            start = max(0, min(size - thumb, start))
            up = Segment(blank, Style(meta={"@mouse.down": "scroll_up"}))
            down = Segment(blank, Style(meta={"@mouse.down": "scroll_down"}))
            bar = Segment(cls.GLYPH * thickness, LINE + Style(meta={"@mouse.down": "grab"}))
            segments = [up] * start + [bar] * thumb + [down] * (size - start - thumb)
        else:
            segments = [Segment(blank)] * int(size)
        return Segments(segments, new_lines=True)


class AsciiScrollBar(QuietScrollBar):
    GLYPH = "|"


class Transcript(VerticalScroll):
    """Scrolls; stays pinned to the bottom while output arrives unless the user scrolled up.

    Textual's anchor pins short content to the bottom edge, so the pin is only
    set once the content is taller than the view.
    """

    def arrange(self, size, optimal=False):
        full = super().arrange(size, optimal)
        if optimal or not self.is_anchored or self._anchor_released or not size.height:
            return full
        # A tool row arriving at the bottom triggers a full screen layout. Textual
        # would visit every descendant of every old reply, including its Markdown.
        # Keep the complete spatial map for scroll geometry and scroll queries, but
        # lay out only the bottom two screens while following the latest output.
        bottom = full.total_region.bottom
        if bottom <= 2 * size.height:
            return full
        window = Region(0, bottom - 2 * size.height, size.width, 2 * size.height)
        return DockArrangeResult(full.get_visible_placements(window), full.widgets,
                                 full.scroll_spacing, full.spatial_map)

    def follow(self, force=False):
        welcome_only = getattr(self.app, "welcome_only", None)
        if welcome_only is not None and welcome_only():
            # Only the welcome: it never moves and never scrolls. It stays at the top; an open
            # list may cover its lower lines, and when the list closes all is where it was.
            if self.is_anchored:
                self.anchor(False)
            self.styles.overflow_y = "hidden"
            self.scroll_to(y=0, animate=False, immediate=True)
            return
        if self.styles.overflow_y == "hidden":
            self.styles.overflow_y = "auto"
        tall = self.virtual_size.height > self.scrollable_content_region.height
        if not tall:
            if self.is_anchored:
                self.anchor(False)
            if self.scroll_y < 0:
                # Left below 0 by a pin from when it was taller (the welcome then took its short
                # form), with the target already 0: it hides the last line. Short content starts
                # at the top (set directly: scroll_to(0) does nothing when its target is 0).
                self.scroll_y = 0
            return
        if force or not self.is_anchored:
            self.anchor()

    def on_resize(self):
        self.call_after_refresh(self.follow)

    def watch_scroll_y(self, old_value, new_value):
        super().watch_scroll_y(old_value, new_value)
        if getattr(self.app, "unseen_reply", None):
            self.app.refresh_status()             # "↓ Codex replied" goes once the bottom is reached

    def _on_mouse_scroll_up(self, event):
        if getattr(self.app, "switch_mode", False):      # Tab held: the wheel steps the model
            event.stop()
            event.prevent_default()
            self.app.switch_step_model(-1)

    def _on_mouse_scroll_down(self, event):
        if getattr(self.app, "switch_mode", False):
            event.stop()
            event.prevent_default()
            self.app.switch_step_model(1)


class Rule(OutsideSelection, Widget):
    """A full-width hairline."""
    DEFAULT_CSS = "Rule { height: 1; width: 1fr; }"

    def __init__(self, glyph, **kwargs):
        super().__init__(**kwargs)
        self.glyph = glyph

    def render(self):
        return Text(self.glyph * self.size.width, style=DIMMER)


def columns(sections, label_width=12):
    """Headed blocks of label/value rows where a long value wraps under itself, never back
    to column 0. sections: [(heading Text or None, [(label, value Text)])]."""
    from rich.console import Group
    from rich.table import Table
    parts = []
    widest = max([Text(label).cell_len if isinstance(label, str) else label.cell_len
                  for _, rows in sections for label, _ in rows] + [1])
    width = max(label_width, min(widest, 24))
    for heading, rows in sections:
        if heading is not None:
            parts.append(heading)
        table = Table.grid(padding=(0, 1))
        table.add_column(width=1, no_wrap=True)
        table.add_column(width=width, no_wrap=True)          # one column for every section
        table.add_column(ratio=1, overflow="fold")
        for label, value in rows:
            table.add_row("", label if isinstance(label, Text) else Text(label), value)
        parts.append(table)
    return Group(*parts)
