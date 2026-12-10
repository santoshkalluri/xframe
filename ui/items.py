"""Transcript items. Every item has the same 2-column gutter for its glyph.

All agent and user text arrives here already cleaned (textsafe.clean) and is
always wrapped in rich Text objects, so markup in it is never interpreted.
Each item can describe itself as a history record and be rebuilt from one.
"""

import asyncio
import io
from functools import partial
from pathlib import Path
import os
import re
import time

from agents.discovery import short_path
from pygments.token import Token
from rich.segment import Segment, Segments
from rich.style import Style
from rich.text import Text
from textual._animator import SimpleAnimation
from textual.await_complete import AwaitComplete
from textual.canvas import Canvas, Rectangle
from textual.containers import Horizontal, Vertical, VerticalScroll
from textual.content import Content
from textual.geometry import Offset, Region, Size, Spacing
from textual.highlight import HighlightTheme
from textual.layout import Layout, WidgetPlacement
from textual.scrollbar import ScrollBar, ScrollBarRender
from textual.selection import Selection
from textual.strip import Strip
from textual.style import Style as VisualStyle
from textual.visual import RenderOptions
from textual.widget import Widget
from textual.widgets import Label, Markdown, Static
from textual.widgets._markdown import (MarkdownFence, MarkdownParagraph, MarkdownTable,
                                       MarkdownTableContent, MarkdownTableCellContents)

import redact
from textsafe import clean, one_line
from terminal_ui import SUBTITLE
from ui.transcript_window import Row, Rows, WindowColumn
from ui.theme import (ACCENT, ACCENT_BOLD, BOLD, DIM, DIMMER, ERROR, ERROR_BOLD, LINE, PLAIN, QUIET_STRING, WARN,
                      WARN_BOLD, WARN_DIM, fill_style, meta_style)
import usage as _usage
from version import VERSION
from workspace import relative_time, tilde


STOPPING = "stopping…"


# How a stored task state looks: (label, style). Unknown states show as stored, dim.
TASK_LOOK = {"open": ("open", ACCENT), "closed": ("done", DIMMER)}


def footer_rows(rows):
    """The windows the footer shows: the week and 5 hours, plus any other window that is at
    its limit or nearly (95% or more, or reached): a limit is never left out."""
    return [r for r in rows if r["window"] in _usage.WINDOW_WORDS or (not r.get("reset") and (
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


def usage_tone(percent, level, left):
    if left:
        return meta_style({"ok": "green", "warn": "yellow", "limit": "red"}[level])
    return fill_style(percent, 100)


def usage_bar(g, percent, level, cells, small=False, tone=None, *, left=False):
    """A bar as Text: filled cells in the level's colour (normal, amber, red), the rest in the
    quiet colour (`tone` sets the filled colour instead). Without fancy glyphs: "[####------]"."""
    plain = not g.fancy or "NO_COLOR" in os.environ     # no colour: the shape alone must say it
    full, empty = (("#", "-") if plain else (g.meter_full, g.meter_empty) if small else (g.bar_full, g.bar_empty))
    if percent is None:
        filled = 0
    elif left:
        filled = int(_usage.percent_left(percent) / 100 * cells + 0.5)
    else:
        filled = bar_cells(percent, cells)
    if tone is None:
        tone = usage_tone(percent, level, left) if percent is not None else PLAIN
    out = Text()
    if plain:
        out.append("[", style=DIMMER)
    out.append(full * filled, style=tone)
    out.append(empty * (cells - filled), style=tone if left and percent is not None and not filled else DIMMER)
    if plain:
        out.append("]", style=DIMMER)
    return out


def usage_reading(words, percent, level="ok", *, left=False):
    """Give the number (or reached limit) the same colour on every usage screen."""
    if percent is None:
        return Text(words, style=DIMMER)
    if words.startswith("limit reached"):
        return Text(words, style=fill_style(100, 100))
    number, _, rest = words.partition(" ")
    out = Text(number, style=usage_tone(percent, level, left))
    if rest:
        out.append(" " + rest, style=DIM)
    return out


def usage_entries(status, g, now=None):
    """What the usage block says for one agent: [(window word, percent or None, level, words)].
    Never a made-up number: no reading gives no percent and the plain reason."""
    now = now or time.time()
    rows = list(status.usage or [])
    if not rows:
        return [("", None, "none", status.usage_note or "not known yet")]
    out = []
    left = _usage.shows_left(status.id)
    for row in _usage.report_rows(rows):
        word = _usage.window_word(row["window"])
        resets = row["resets_at"] and row["resets_at"] > now
        when = f" {g.dot} resets {_usage.when_text(row['resets_at'])}" if resets else ""
        if row.get("reset"):
            out.append((word, None, "none", "reset, no reading since"))
        elif _usage.reached(row):
            out.append((word, 100.0, "limit", "limit reached" + when))
        else:
            seen = ""
            if now - row["observed"] > 3600:
                seen = f" {g.dot} seen {relative_time(row['observed'])}"
            words = _usage.percent_text(row["percent"], left)
            out.append((word, row["percent"], _usage.level(row), f"{words}{when}{seen}"))
    return out


def footer_pieces(status, g, level, compact=False, clock=True):
    """One agent's part of the usage line at a level of detail: 0 with bars and reset times,
    1 without reset times, 2 without bars, 3 short ("week 34%" or "week 39% left"). Compact
    (when the disk item shares the line): one space after the name, no "used", and the reset
    day without its clock time unless `clock`."""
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
    left = _usage.shows_left(status.id)
    for number, row in enumerate(rows):
        word = _usage.window_word(row["window"])
        out.append(f"{' ' if compact and not number else '  '}{word} ", style=DIM)
        if row.get("reset"):
            percent, words = None, ("reset, no reading since" if level <= 2 else "reset")
        elif _usage.reached(row):
            percent, words = 100.0, "limit reached"
        else:
            percent = row["percent"]
            words = _usage.percent_text(percent, left, compact=level == 3 or compact)
        severity = _usage.level(row)
        if level <= 1:
            out.append_text(usage_bar(g, percent, severity, 10, small=True, left=left))
            out.append(" ")
        out.append_text(usage_reading(words, percent, severity, left=left))
        if level == 0 and not row.get("reset") and row["resets_at"] and row["resets_at"] > time.time():
            when = _usage.when_text(row["resets_at"]) if clock else _usage.when_day(row["resets_at"])
            out.append(f" {g.dot} resets {when}", style=DIMMER)
    return out


class CompactionFooter:
    """Keep the observed point together with the used count on narrow reply footers."""

    def __init__(self, head, glyphs, used, point):
        from usage import tokens_short
        used, point = tokens_short(used), tokens_short(point)
        self.full = head.copy()
        self.full.append(f"  {used} {glyphs.dot} compacts near {point}", style=DIM)
        self.short = head.copy()
        self.short.append(f"  {used} {glyphs.dot} compacts ~{point}", style=DIM)

    def __rich_console__(self, console, options):
        yield self.full if self.full.cell_len <= options.max_width else self.short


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
    """The second footer line: installed agents' usage, each with its name, and
    the disk to the right of them when its reading is known; with `simple` (True/False) "simple
    on" (green) or "simple off" (dim) at the right end. Narrow: with the disk, first the reset
    clock times go, then the disk's change, then its bar, then "simple", then the disk item;
    then (as without the disk) reset times, bars; "Claude Code week 34% · Codex week 81% left" stays.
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
            if step == len(ladder) - 1 and line.cell_len + (len(gap) if index else 0) + part.cell_len > width:
                break                 # the compact line is still full: leave out the remaining items
            if index:
                line.append(gap, style=DIMMER)
            line.append_text(part)
        if with_simple:
            if line.cell_len + 3 + tail.cell_len > width:
                continue
            line.append(" " * (width - line.cell_len - tail.cell_len - 1))
            line.append_text(tail)
        if line.cell_len <= width:
            return line
    return Text()


def usage_text(rows, g, ages=True, limit=2):
    """'7d 18%' per reported window (shortest first), coloured by level; age when old. Empty if unknown."""
    import time as _time
    out = Text()
    for row in list(rows)[:limit]:
        if out:
            out.append("  ")
        out.append(f"{row['window']}\u00a0", style=DIMMER)     # "7d" and "1%" never split by a wrap
        if row.get("reset"):
            out.append("reset, no reading since", style=DIMMER)  # the old percent says nothing now
            continue
        left = _usage.shows_left(row.get("agent"))
        words = ("limit reached" if left and _usage.reached(row)
                 else _usage.percent_text(row["percent"], left, compact=True))
        percent = 100 if row["status"] in _usage.LIMITED else row["percent"]
        out.append_text(usage_reading(words, percent, _usage.level(row), left=left))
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
    tight_first = True
    DEFAULT_CSS = """
    Item { height: auto; margin-top: 1; }
    Item.tight { margin-top: 0; }
    Item > .body { width: 1fr; height: auto; }
    Item > .raw > Static { width: 1fr; height: auto; }
    """


class ReplyBlock(WindowColumn, Vertical):
    """Everything one agent turn shows (replies, tools, notes, its footer), with a thin bar in
    the agent's own colour down its left edge."""
    DEFAULT_CSS = """
    ReplyBlock { height: auto; width: 1fr; margin-top: 1; }
    """

    def __init__(self, agent, glyphs, *, rows=None):
        super().__init__(rows=rows if rows is not None else Rows(first_tight=True))
        from ui.theme import agent_css
        self.agent = agent
        self.glyphs = glyphs
        self.styles.border_left = ("wide" if glyphs.fancy else "ascii", agent_css(agent))

    def get_content_height(self, container, viewport, width):
        self.rows.measure(self, Size(width, container.height))
        return self.rows.height

    def arrange(self, size, optimal=False):
        result = super().arrange(size, optimal)
        transcript = self.parent
        if not isinstance(transcript, Transcript) or optimal or transcript.paint_range is None:
            return result
        row = transcript.rows.mounted.get(self)
        if row in transcript.rows.positions:
            start, end = transcript.paint_range
            top = transcript.rows.positions[row]
            return transcript.limit_placements(result, Region(0, start - top, size.width, end - start))
        return result

    def archive_row(self):
        # A mid-run send may still be waiting for a read receipt at turn end.
        # Save its displayed text before the containing block can leave the window.
        for widget, row in self.rows.mounted.items():
            if row.make is None and type(widget) is Line:
                self.archive(widget, item_row(widget))
        return block_row(self.agent, self.glyphs, self.rows)

    def insert_row(self, row, before=None):
        transcript = self.parent
        draw = False
        if (isinstance(transcript, Transcript) and self.display
                and (transcript.pinned or transcript.max_scroll_y == 0)):
            # A running reply can end just above another assistant's fold.
            # Mount new steps there with the same paint as the moving fold.
            block = transcript.rows.mounted.get(self)
            top = transcript.rows.positions.get(block)
            following = self.rows.positions.get(self.rows.mounted.get(before), self.rows.height)
            draw = (transcript.last_visible_widget() is self
                    or top is not None and top + following >= transcript.scroll_offset.y)
        return super().insert_row(row, before, draw=draw)

    async def prepare_reply(self, row):
        if self.display and self.is_attached and row in self.rows.entries:
            # A long live reply can finish while the reader is on an older
            # turn. Prepare its Markdown during completion, as when it is visible.
            want = set(self.rows.mounted.values())
            want.add(row)
            mounted = self.show_rows(want, set())
            reply = row.widget
            await asyncio.gather(*mounted)
            await reply.markdown._mounted_event.wait()

    async def add_item(self, widget, before=None, *, mutable=False):
        record = item_row(widget) if not mutable else None
        if record is None or record.make is None:
            await self.mount(widget, before=before)
        else:
            mounted = self.insert_row(record, before)
            if mounted is not None:
                await mounted

    def reply_text(self):
        said = [row.data.source for row in self.rows.entries
                if isinstance(row.data, ReplyText) and row.data.source.strip()]
        if said:
            return "\n\n".join(said)
        return "\n".join(row.data.plain for row in self.rows.entries if isinstance(row.data, Text))


class UserMessage(Widget):
    """What you sent, as a full-width band: "❯ " in mid grey, the text in the normal text colour,
    and on the band's first line, at its right end, "→ Codex" (the arrow grey, the name in the
    agent's colour). A long or multi-line message wraps inside the band, continuation lines
    under the text; the text never runs under the tag. Without colour: today's plain line. A
    very long message (a large paste) is shown as its start and its size: it was sent in full.
    Selecting it gives the plain message."""
    DEFAULT_CSS = "UserMessage { height: auto; width: 1fr; margin-top: 1; }"
    SHOWN_LINES = 6

    def __init__(self, text, glyphs, agent=None, terminal=False, relay=None, label=None, *,
                 single=False, divider="", earlier_turn="", awareness="", skill_hint="", quiet=False):
        super().__init__()
        masked = (redact.command if terminal else redact.terminal)(text)
        self.text = text if masked == text else masked  # keep a saved hand-over's width-aware label
        self.label = label              # the entry's name when it is not just the agent's ("Codex gpt-6.2-sol")
        self.relay = relay              # "Codex": "↪ with Codex's reply" after the text, in yellow
        self.earlier_turn = earlier_turn
        self.awareness = awareness
        self.skill_hint = skill_hint
        self.glyphs = glyphs
        self.single = single
        self.quiet = quiet
        self.divider = divider
        self.agent = agent              # who it went to: "→ Codex" at the right of the first line
        self.terminal = terminal        # a terminal-mode command: "$ " and "terminal", in green

    def shown_text(self):
        """The message as drawn (cleaned: nothing in it reaches the terminal as a control)."""
        from ui.composer import is_large, size_words
        if not self.single and is_large(self.text):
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
        if self.quiet:
            return [Text(cut("  " + clean(self.text), width, g.ellipsis), style=DIM)]
        text, extra = self.shown_text()
        looks = self.styles_of_band()
        arrow = "→" if g.fancy else "->"
        tag = Text()
        prompt, prompt_look = g.prompt, None
        if self.terminal:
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
            self.shown_label = label
            tag.append(label or agents.name(self.agent), style=name_style)
            tag.append(" ", style=looks[0] if looks else PLAIN)
        console = Console(width=width, file=io.StringIO(), legacy_windows=False)
        mark = Text()
        if self.relay:
            mark.append("   ")
            mark.append(f"{'↪' if g.fancy else '->'} with {self.relay}'s reply",
                        style=meta_style("yellow") + (looks[0] if looks else PLAIN))
        first_room = max(4, width - 2 - tag.cell_len - 2 - mark.cell_len)
        rest_room = max(4, width - 2)
        if self.single:
            if hasattr(self.text, "fit"):
                text = self.text.fit(first_room)
            text = cut(text, first_room, g.ellipsis)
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
        out = [Text(cut(clean(self.divider), width, g.ellipsis), style=DIM)] if self.divider else []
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
        if self.earlier_turn:
            out.append(Text("  " + cut(self.earlier_turn, width - 2, g.ellipsis),
                            style=meta_style("yellow"), no_wrap=True))
        if self.awareness:
            out.append(Text("  " + cut(self.awareness, width - 2, g.ellipsis), style=DIM, no_wrap=True))
        if self.skill_hint:
            out.append(Text("  " + cut(self.skill_hint, width - 2, g.ellipsis), style=DIM, no_wrap=True))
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


class UnwrappedLines:
    """Format just the requested row when each source line fits on one row."""

    line_source = None
    source_lines = ()

    def render_line(self, y):
        content = self._render()
        width = self.size.width
        if (not width or not isinstance(content, Content)
                or self.styles.content_align != ("left", "top")
                or width < content.get_optimal_width(self.styles, width)):
            return super().render_line(y)
        if content is not self.line_source:
            self.line_source = content
            self.source_lines = (
                content.split(allow_blank=True) if "\t" not in content.plain else ()
            )
        if not self.source_lines:
            return super().render_line(y)
        if y >= len(self.source_lines):
            return Strip.blank(width, self.visual_style.rich_style)
        line = self.source_lines[y]
        selection = self.text_selection
        if selection is not None and (span := selection.get_span(y)) is not None:
            start, end = span
            style = VisualStyle.from_styles(self.screen.get_component_styles("screen--selection"))
            line = line.stylize(style, start, len(line) if end == -1 else end)
        options = RenderOptions(self._get_style, self.styles, None, None)
        strip = line.render_strips(width, 1, self.visual_style, options)[0].apply_offsets(0, y)
        if line.spans and self.auto_links and not self.screen._selecting:
            strip = strip._apply_link_style(self.link_style)
        return strip


class CodeLabel(UnwrappedLines, Label):
    def __init__(self, content, highlight=None):
        super().__init__(content, id="code-content", expand=True)
        self.highlight = highlight

    def get_content_height(self, container, viewport, width):
        content = self._render()
        if (width and isinstance(content, Content) and "\t" not in content.plain
                and content.get_optimal_width(self.styles, width) <= width):
            return content.plain.count("\n") + 1
        return super().get_content_height(container, viewport, width)

    def render_line(self, y):
        if self.highlight is not None:
            highlight, self.highlight = self.highlight, None
            self.update(highlight(), layout=False)
        return super().render_line(y)


class LongParagraph(UnwrappedLines, MarkdownParagraph):
    pass


class MonoFence(MarkdownFence):
    @classmethod
    def highlight(cls, code, language, ansi=False, dark=False):
        from textual.highlight import highlight
        return highlight(code, language=language or None, theme=MonoCode)

    def notify_style_update(self):
        # MonoCode does not depend on the terminal theme.
        Widget.notify_style_update(self)

    def compose(self):
        if self.code.count("\n") >= 256:
            yield CodeLabel(self._highlighted_code)
        else:
            yield from super().compose()


class DeferredFence(MonoFence):
    @classmethod
    def highlight(cls, code, language, ansi=False, dark=False):
        return Content("\n".join(code.splitlines()))

    def compose(self):
        yield CodeLabel(self._highlighted_code, partial(MonoFence.highlight, self.code, self.lexer))


def large_reply(source):
    return len(source) >= 32_768 or source.count("\n") >= 768


# The header is included in the width, but only the data identify a numeric column.
TABLE_NUMBER = re.compile(r"[+−-]?[$€£¥]?(?:(?:\d{1,3}(?:,\d{3})+|\d+)(?:\.\d+)?|\.\d+)(?:[eE][+−-]?\d+)?%?")
TABLE_TEXT_MINIMUM = 8


def numeric_column(column):
    values = [cell.plain.strip() for cell in column[1:] if cell.plain.strip()]
    return bool(values) and all(TABLE_NUMBER.fullmatch(value) for value in values)


class TableGrid(Layout):
    """Use the same column widths for the mounted grid and the offscreen measurement."""
    name = "grid"

    def arrange(self, parent, children, size, greedy=True):
        table = parent.table
        widths = table.widths_at(size.width)
        if widths is None:
            height = table.flat_rows().get_height({}, size.width)
            return [WidgetPlacement(Region(0, 0, size.width, height), Offset(), Spacing(), children[-1])]
        margin = Spacing.all(table.edge)
        return [WidgetPlacement(region, Offset(), margin, child)
                for region, child in zip(table.cell_regions(widths), children)]

    def render_keyline(self, container):
        # Use table-local coordinates. The compositor may have dropped the
        # regions of cells outside the scrolled viewport.
        width, height = container.size
        table = container.table
        line, colour = container.styles.keyline
        colour = container.background_colors[0] + colour if colour else colour
        borders = [Rectangle(region.offset - (1, 1), region.width + 2, region.height + 2, colour, line)
                   for region in table.cell_regions(table.widths_at(width))]
        return Canvas(width, height).render(borders, container.rich_style)


class TableCell(MarkdownTableCellContents):
    @property
    def allow_select(self):
        return self.parent.table.widths_at(self.parent.size.width) is not None


class FlatTableRows(MarkdownTableCellContents):
    @property
    def allow_select(self):
        return self.parent.table.widths_at(self.parent.size.width) is None


class QuietTableContent(MarkdownTableContent):
    DEFAULT_CSS = """
    QuietTableContent > TableCell { text-wrap: nowrap; }
    QuietTableContent > TableCell.numeric { text-align: right; }
    """

    def __init__(self, table):
        super().__init__(table._headers, table._rows)
        self.table = table
        self.styles.set_rule("layout", TableGrid())

    def compose(self):
        for index, row in enumerate((self.headers, *self.rows)):
            kind = "header" if index == 0 else f"row{index} cell"
            for numeric, cell in zip(self.table.numeric, row):
                classes = kind + (" numeric" if numeric else "")
                yield TableCell(cell, classes=classes).with_tooltip(cell)
        yield FlatTableRows(self.table.flat_rows())

    def render(self):
        if self.table.widths_at(self.size.width) is None:
            return Content.empty()
        return super().render()


class QuietTable(MarkdownTable):
    """Keep a wide table's numbers whole, including in deferred Markdown."""
    deferred = False

    @classmethod
    def from_tokens(cls, markdown, opening, tokens):
        table = cls(markdown, opening)
        table.deferred = True
        rows = []
        for token in tokens:
            if token.type == "table_close":
                break
            if token.type == "tr_open":
                rows.append([])
            elif token.type == "inline":
                rows[-1].append(table._token_to_content(token))
        table._headers, *table._rows = rows
        return table

    def compose(self):
        self.body = None
        self.pending = False
        self.measured = None
        self._flat_rows = None
        if not self.deferred:
            self._headers, self._rows = self._get_headers_and_rows()
        rows = (self._headers, *self._rows)
        columns = list(zip(*rows))
        self.natural = tuple(max(1, *(cell.get_optimal_width({}, 0) for cell in column))
                             for column in columns)
        self.numeric = tuple(numeric_column(column) for column in columns)
        self.minimums = tuple(width if numeric else min(width, TABLE_TEXT_MINIMUM)
                              for width, numeric in zip(self.natural, self.numeric))
        self.row_heights = [max(1, *(cell.plain.count("\n") + 1 for cell in row)) for row in rows]
        if not self.deferred:
            self.body = QuietTableContent(self)
            yield self.body

    @property
    def edge(self):
        return int(not self._markdown.has_class("ascii"))

    def flat_rows(self):
        if self._flat_rows is None:
            separator = Content(" | ")
            self._flat_rows = Content("\n").join(separator.join(row) for row in (self._headers, *self._rows))
        return self._flat_rows

    def widths_at(self, width):
        key = (width, self.edge)
        if self.measured is None or key != self.measured[0]:
            # Each column has two cells of padding and one gutter between it and
            # its neighbour. The existing keyline takes one cell on each edge.
            room = width - (3 * len(self.natural) - 1) - 2 * self.edge
            widths = self.fit_columns(room)
            self.measured = key, widths
        return self.measured[1]

    def cell_regions(self, widths):
        y = self.edge
        for height in self.row_heights:
            x = self.edge
            for width in widths:
                region = Region(x, y, width + 2, height)
                yield region
                x = region.right + 1
            y += height + 1

    def fit_columns(self, room):
        if not self.natural or sum(self.minimums) > room:
            return None
        widths = list(self.natural)
        excess = sum(widths) - room
        if excess <= 0:
            # Keep the grid filling the reply width when the original cells fit.
            extra, remainder = divmod(-excess, len(widths))
            return [width + extra + (index < remainder) for index, width in enumerate(widths)]
        # Lower the widest text columns together until the grid fits. Numeric
        # and short columns keep their original widths throughout.
        low, high = 0, max(widths)
        while high - low > 1:
            cap = (low + high) // 2
            if sum(max(m, min(w, cap)) for w, m in zip(widths, self.minimums)) <= room:
                low = cap
            else:
                high = cap
        fitted = [max(m, min(w, low)) for w, m in zip(widths, self.minimums)]
        remainder = room - sum(fitted)
        for index, width in enumerate(widths):
            if not remainder:
                break
            if fitted[index] == low < width:
                fitted[index] += 1
                remainder -= 1
        return fitted

    def get_content_height(self, container, viewport, width):
        if not getattr(self, "natural", None) or not width:
            return super().get_content_height(container, viewport, width)
        if self.widths_at(width) is None:
            return self.flat_rows().get_height({}, width)
        return sum(self.row_heights) + len(self.row_heights) - 1 + 2 * self.edge

    def ensure_grid(self):
        if self.body is not None and self.body._is_mounted:
            return True
        if not self.pending:
            self.pending = True
            self.call_after_refresh(self.mount_grid)
        return False

    async def mount_grid(self):
        try:
            if self.is_attached and not self._pruning and self.body is None:
                self.body = QuietTableContent(self)
                await self.mount(self.body)
                self.refresh(layout=True)
        finally:
            self.pending = False

    def drop_grid(self, protected):
        if (len(self._rows) < 128 and self.body is not None
                and not self.pending and self.body not in protected):
            self.body.remove()
            self.body = None


class QuietMarkdown(Markdown):
    """Agent replies: headings and emphasis by weight only, quiet code blocks."""
    BLOCKS = {**Markdown.BLOCKS, "fence": MonoFence, "code_block": MonoFence, "table_open": QuietTable}
    long_document = False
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

    def get_block_class(self, block_name):
        if self.long_document:
            if block_name in ("fence", "code_block"):
                return DeferredFence
            if block_name == "paragraph_open":
                return LongParagraph
        return super().get_block_class(block_name)

    def update(self, markdown):
        if not large_reply(markdown) or self.children or self._parser_factory is None:
            return super().update(markdown)

        async def mount_document():
            # A saved reply uses the native Markdown blocks. Register the
            # whole document once so each group of paragraphs doesn't trigger
            # another layout of every block already registered.
            async with self.lock:
                self._theme = self.app.theme
                self._table_of_contents = None
                self._markdown = markdown
                tokens = await asyncio.to_thread(self._parser_factory().parse, markdown)
                blocks = list(self._parse_markdown(tokens))
                if self.children:
                    with self.app.batch_update():
                        await self.remove_children()
                        await self.mount_all(blocks)
                else:
                    await self.mount_all(blocks)
                lines = markdown.splitlines()
                self._last_parsed_line = len(lines) - (1 if lines and lines[-1] else 0)
            self.post_message(
                Markdown.TableOfContentsUpdated(self, self.table_of_contents).set_sender(self)
            )

        return AwaitComplete(mount_document())

    def _parse_markdown(self, tokens):
        self.long_document = large_reply(self.source)
        if self.long_document:
            tokens = self.defer_tables(tokens)
        yield from super()._parse_markdown(tokens)

    def defer_tables(self, tokens):
        from markdown_it.token import Token

        tokens = iter(tokens)
        for token in tokens:
            if token.type == "table_open" and token.level == 0 and token.map:
                table = QuietTable.from_tokens(self, token, tokens)
                yield Token("xframe_table", "", 0, meta={"table": table})
            else:
                yield token

    def unhandled_token(self, token):
        if token.type == "xframe_table":
            return token.meta["table"]
        return super().unhandled_token(token)

    def grids_ready(self, start, end):
        ready = True
        for table in self.grids_in(start, end):
            ready = table.ensure_grid() and ready
        return ready

    def grids_in(self, start, end):
        return (placement.widget for placement in getattr(self, "table_placements", ())
                if placement.region.y < end and start < placement.region.bottom)

    def preload_grids(self, start, end):
        for placement in getattr(self, "table_placements", ()):
            table = placement.widget
            if len(table._rows) >= 128 or placement.region.y < end and start < placement.region.bottom:
                table.ensure_grid()

    def trim_grids(self, start, end, protected):
        for placement in getattr(self, "table_placements", ()):
            if placement.region.y >= end or placement.region.bottom <= start:
                placement.widget.drop_grid(protected)

    def arrange(self, size, optimal=False):
        full = super().arrange(size, optimal)
        if self.long_document and not optimal and getattr(self, "table_layout", None) is not full:
            self.table_layout = full
            self.table_placements = [p for p in full.placements if isinstance(p.widget, QuietTable)]
        if optimal or (len(self.children) < 200 and not getattr(self, "table_placements", ())):
            return full
        reply = self.parent
        column = reply.parent if reply is not None else None
        transcript = column.parent if isinstance(column, ReplyBlock) else column
        if not isinstance(transcript, Transcript) or transcript.paint_range is None:
            return full
        row = column.rows.mounted.get(reply)
        top = column.rows.positions.get(row)
        if top is None:
            return full
        if column is not transcript:
            block = transcript.rows.mounted.get(column)
            top += transcript.rows.positions.get(block, 0)
        start, end = transcript.paint_range
        # Keep the real Markdown DOM and its measured geometry. Only visit
        # visible blocks when the compositor asks for placements.
        return transcript.limit_placements(full, Region(0, start - top, size.width, end - start))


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


class RawReplyText(Static):
    def get_selection(self, selection):
        # Selection.extract drops a final empty line. Here that line can
        # be between two chunks of one reply, so keep it in the clipboard.
        return selection.extract(str(self.visual) + "\n"), "\n"


class Reply(Item):
    """One segment of agent text, streamed as Markdown.

    The view keeps at most LIMIT characters of one segment so a runaway agent cannot
    freeze the screen; the full text still goes to the history log (up to its own cap).
    """
    LIMIT = 200_000

    RAW_EVERY = 0.1                # while it streams, the plain text is redrawn at most this often (s)
    RAW_PIECE = 1200               # finished lines are kept in pieces of about this many characters

    def __init__(self, streaming):
        super().__init__()
        self.streaming = streaming     # opened by deltas, waiting for its final text
        self.source = ""
        self.markdown = QuietMarkdown(open_links=False, classes="body", parser_factory=parser)
        # While the text arrives it is shown plain (Markdown re-parsed on every delta is what
        # made typing lag); when the segment is finished it becomes Markdown (finish).
        # Finished lines go into pieces that are never redrawn; only the growing tail is.
        self.raw = Vertical(RawReplyText(""), classes="body raw") if streaming else None
        self.raw_done = 0              # characters of source already in the fixed pieces
        self.raw_at = 0.0
        self.raw_timer = None

    def on_mount(self):
        if self.source and self.streaming:
            self.call_after_refresh(self.show_raw)
        if not self.app.glyphs.fancy:
            self.markdown.BULLETS = QuietMarkdown.ASCII_BULLETS
            self.markdown.add_class("ascii")

    def compose(self):
        yield Gutter("")
        yield self.raw if self.raw is not None else self.markdown

    @property
    def ready_to_draw(self):
        return self.streaming or self.markdown._is_mounted

    def ready_in(self, start, end):
        return self.streaming or self.markdown.grids_ready(start, end)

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
        cut = text.rfind("\n", self.raw_done)
        split = cut - self.raw_done >= self.RAW_PIECE
        if split:
            # Selection offsets belong to this widget. Seal its prefix in
            # place and give subsequent characters a new widget.
            tail.update(Content(text[self.raw_done:cut]))
            self.raw_done = cut + 1
            raw.mount(RawReplyText(Content(text[self.raw_done:])))
        else:
            # Use the same intrinsic height for painting and for the scrollbar.
            shown = Content(text[self.raw_done:])
            width = tail.content_size.width
            layout = not width or shown.get_height(tail.styles, width) != tail.visual.get_height(tail.styles, width)
            tail.update(shown, layout=layout)
            if not layout:
                return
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
            self.markdown.display = False
            await self.mount(self.markdown, after=raw)
            await self.markdown.update(self.shown(text if text is not None else self.source))
            if text is not None:
                self.source = text
            keep = getattr(self.screen, "keep_selected_raw", None)
            if keep is None or not keep(raw, self.markdown):
                self.markdown.display = True
                await raw.remove()
            self.streaming = False
            return
        if text is not None and text != self.source:
            self.source = text
            await self.markdown.update(self.shown(text))
        elif self.source and self.markdown.source != self.shown(self.source):
            await self.markdown.update(self.shown(self.source))
        self.streaming = False


TOOL_OUTPUT_CONTROLS = re.compile(r"[\x00-\x09\x0b-\x1f\x7f-\x9f\u202a-\u202e\u2066-\u2069\ud800-\udfff]")


class ToolState:
    """The part of a tool event the transcript can display, even while its row is away."""

    def __init__(self, event, glyphs):
        self.glyphs = glyphs
        self.tool_id = event.id
        self.hook_blocked = False
        self.tool_name = event.name or "tool"
        self.summary = event.summary
        self.state = "running"
        self.output = ""
        self.frame = 0
        self.row = Row(make=self.make_widget, estimate=self.height_at, tight_first=True, data=self)

    def make_widget(self):
        return ToolRow(None, self.glyphs, model=self)

    def seal(self):
        self.stop()
        if self.state != "error":
            self.output = ""

    def apply(self, event):
        self.tool_name = event.name or self.tool_name
        self.summary = event.summary or self.summary
        if event.output:
            self.output = self.preview(event.output)
        # A denial is final; a late error result cannot undo it.
        self.hook_blocked |= event.hook_blocked
        if self.state != "denied" or event.state == "denied":
            self.state = event.state
        self.changed()

    def preview(self, output):
        shown, count = [], 0
        text = clean(output) if TOOL_OUTPUT_CONTROLS.search(output) else output
        for line in text.splitlines():
            if not line.strip():
                continue
            count += 1
            if count <= 3:
                # Combining marks can add characters without taking terminal cells.
                shown.append(cut(line.rstrip()[:4096], 400, self.glyphs.ellipsis))
        if count > 3:
            extra = count - 3
            shown.append(f"{self.glyphs.ellipsis} {extra} more line{'s' if extra > 1 else ''}")
        return "\n".join(shown)

    def height_at(self, width):
        if self.state != "error" or not self.output:
            return 1
        from rich.console import Console
        # Reply gutter, error border and its padding.
        room = max(1, width - 4)
        return 1 + len(Text(self.output).wrap(Console(width=room), room))

    def changed(self):
        self.row.invalid = True
        if self.row.widget is not None:
            self.row.widget.refresh_view()

    def stop(self):
        if self.state == "running":
            self.state = "stopped"
            self.changed()

    def tick(self, frame):
        if self.row.widget is not None and self.state == "running":
            self.row.widget.tick(frame)
        else:
            self.frame = frame


class ToolRow(Item):
    """name  summary   with a live state glyph; failed calls show their first output lines."""
    DEFAULT_CSS = """
    ToolRow > Vertical { width: 1fr; height: auto; }
    ToolRow .head { width: 1fr; height: 1; text-wrap: nowrap; text-overflow: ellipsis; }
    ToolRow .output { width: 1fr; height: auto; border-left: solid $xf-muted; padding: 0 0 0 1; }
    ToolRow.ascii .output { border-left: ascii $xf-muted; }
    """

    def __init__(self, event, glyphs, *, model=None):
        self.model = model if model is not None else ToolState(event, glyphs)
        self.compact = model is not None and self.state != "error"
        self.composed = False
        super().__init__()
        if self.model.row.top == 0:
            self.add_class("tight")
        self.output_cell = None
        if self.compact:
            self.styles.height = 1
            self.styles.text_wrap = "nowrap"
            self.styles.text_overflow = "ellipsis"
        else:
            self.make_cells()
        if not glyphs.fancy:
            self.add_class("ascii")

    def make_cells(self):
        self.glyph_cell = Gutter()
        self.head_cell = Static(classes="head")
        self.output_cell = Static(classes="output")
        self.output_cell.display = False

    @property
    def is_container(self):
        return not self.compact and super().is_container

    @property
    def is_scrollable(self):
        return not self.compact and super().is_scrollable

    def render(self):
        if not self.compact:
            return super().render()
        glyph, head = self.caption()
        caption = Text()
        caption.append_text(glyph)
        caption.append(" ")
        caption.append_text(head)
        return caption

    @property
    def text_selection(self):
        selection = super().text_selection
        if self.compact and selection is not None:
            return self.without_gutter(selection)
        return selection

    def get_selection(self, selection):
        if self.compact:
            return self.without_gutter(selection).extract(self.render().plain), "\n"
        return super().get_selection(selection)

    @staticmethod
    def without_gutter(selection):
        start = selection.start or Offset(0, 0)
        return Selection(Offset(max(2, start.x), start.y), selection.end)

    @property
    def glyphs(self):
        return self.model.glyphs

    @property
    def tool_id(self):
        return self.model.tool_id

    @property
    def tool_name(self):
        return self.model.tool_name

    @property
    def summary(self):
        return self.model.summary

    @property
    def state(self):
        return self.model.state

    @property
    def output(self):
        return self.model.output

    def compose(self):
        self.composed = True
        if not self.compact:
            yield self.glyph_cell
            with Vertical():
                yield self.head_cell
                yield self.output_cell

    def on_mount(self):
        if not self.compact:
            self.refresh_view()

    def apply(self, event):
        self.model.apply(event)
        if self.model.row.widget is not self:
            self.refresh_view()

    def stop(self):
        self.model.stop()
        if self.model.row.widget is not self:
            self.refresh_view()

    def tick(self, frame):
        g = self.glyphs
        if self.state == "running" and g.spin(frame) != g.spin(self.model.frame):
            self.model.frame = frame
            if self.compact:
                self.refresh()
            else:
                self.glyph_cell.update(Text(g.spin(frame), style=ACCENT), layout=False)

    def caption(self):
        g = self.glyphs
        status = "blocked" if self.model.hook_blocked else self.state
        glyph = {"running": Text(g.spin(self.model.frame), style=ACCENT),
                 "ok": Text(g.ok, style=DIM),
                 "error": Text(g.fail, style=ERROR_BOLD),
                 "unknown": Text("?", style=DIM),
                 "blocked": Text(g.denied, style=WARN_BOLD),
                 "denied": Text(g.denied, style=WARN_BOLD),
                 "stopped": Text(g.stop, style=DIMMER)}[status]
        head = Text()
        head.append(clean(self.tool_name), style=BOLD if self.state != "ok" else PLAIN)
        if self.summary:
            head.append("  ")
            head.append(clean(self.summary), style=DIM)
        if status == "blocked":
            head.append("  blocked by your hook", style=WARN)
        elif self.state == "denied":
            head.append("  permission denied", style=WARN)
        elif self.state == "stopped":
            head.append("  stopped", style=DIMMER)
        return glyph, head

    def refresh_view(self):
        show = self.state == "error" and bool(self.output)
        if self.compact:
            if not show:
                self.refresh()
                return
            # Grow the same row if a result needs an error body.
            self.compact = False
            self.styles.height = "auto"
            self.make_cells()
            if self.composed:
                self.mount(self.glyph_cell, Vertical(self.head_cell, self.output_cell))
        glyph, head = self.caption()
        self.glyph_cell.update(glyph, layout=False)
        self.head_cell.update(head, layout=False)
        if show:
            self.output_cell.update(Text(self.output, style=DIM))
        self.output_cell.display = show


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
                 single=False, body=None, meta=False, note=False, extra_classes=()):
        classes = " ".join(c for c in ("tight" if tight else "", "single" if single else "") if c)
        super().__init__(classes=" ".join((classes, *extra_classes)).strip())
        self.glyph = glyph if isinstance(glyph, Text) else Text(glyph, style=glyph_style)
        self.meta = meta
        self.note = note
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


def machine_line(glyphs, text, critical=False):
    """The machine watch speaking (machine_watch.py): yellow, red when it cannot wait."""
    if critical:
        return Line(glyphs.warn, text, glyph_style=ERROR_BOLD, style=ERROR)
    return warn_line(glyphs, text)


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
                if agent.outside_path:
                    piece.append(f" {g.dot} found in {short_path(Path(agent.path).parent)}", style=DIM)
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


class TranscriptScrollBar(ScrollBar):
    async def _on_mouse_move(self, event):
        if self.grabbed is not None and self.window_size:
            event.prevent_default()
            size = self.window_size
            total = self.window_virtual_size
            maximum = max(0, total - size)
            thumb = max(1, round(size * size / total)) if total else size
            travel = size - thumb
            if travel > 0 and maximum:
                start = round(travel * self.grabbed_position / maximum)
                top = start + event.screen_y - self.grabbed.y
                if top <= 0:
                    y = 0
                elif top >= travel:
                    y = maximum
                else:
                    y = self.grabbed_position + (event.screen_y - self.grabbed.y) * total / size
                if isinstance(self.parent, Transcript):
                    self.parent.drag_thumb(y, maximum)
        event.stop()


class Transcript(WindowColumn, VerticalScroll):
    """Scroll the complete transcript while mounting a small window around the view."""

    FOCUS_ON_CLICK = False  # Keep the composer handling keys while the mouse reads the chat.

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.window_pending = False
        self.initial_end = False
        self.initial_row = None
        self.paint_range = None
        self.paint_y = None
        self.thumb_fraction = None
        self.keyboard_paging = False
        self.reflowing_anchor = False
        self.loading_selection = False

    def on_mount(self):
        self.watch(self.screen, "selections", self.selection_changed, init=False)

    def selection_changed(self, old, current):
        if old and not current:
            self.request_window()

    @property
    def vertical_scrollbar(self):
        if self._vertical_scrollbar is None:
            bar = TranscriptScrollBar(name="vertical", thickness=self.scrollbar_size_vertical)
            self._vertical_scrollbar = bar
            bar.display = False
            self.app._start_widget(self, bar)
        return self._vertical_scrollbar

    @property
    def scroll_offset(self):
        return Offset(round(self.scroll_x), self.paint_y if self.paint_y is not None else round(self.scroll_y))

    def row_anchor(self, y):
        row = self.rows.at(y)
        if row is None:
            return None
        nested = getattr(row.widget, "rows", row.nested)
        offset = y - self.rows.positions[row]
        item = nested.at(offset) if nested is not None and offset >= 0 else None
        return row, item, offset - (nested.positions[item] if item is not None else 0)

    def anchor_position(self, anchor, fallback):
        if anchor is None:
            return fallback
        row, item, offset = anchor
        if row not in self.rows.positions:
            return fallback
        nested = getattr(row.widget, "rows", row.nested)
        return self.rows.positions[row] + offset + (
            nested.positions.get(item, 0) if nested is not None else 0
        )

    def selection_span(self, start, end):
        def bounds(widget):
            leaf = None
            while widget is not self:
                parent = widget.parent
                if isinstance(parent, ReplyBlock):
                    row = parent.rows.mounted.get(widget)
                    if row in parent.rows.positions:
                        leaf = parent.rows.positions[row], row.height
                elif parent is self:
                    row = self.rows.mounted.get(widget)
                    if row in self.rows.positions:
                        offset, height = leaf if leaf is not None else (0, row.height)
                        top = self.rows.positions[row] + offset
                        return top, top + height
                    break
                if parent is None:
                    break
                widget = parent
            return None

        first, last = bounds(start), bounds(end)
        if first is not None and last is not None:
            return min(first[0], last[0]), max(first[1], last[1])
        return None

    def rebase_scroll(self, delta):
        self.set_reactive(Widget.scroll_y, self.scroll_y + delta)
        self.set_reactive(Widget.scroll_target_y, self.scroll_target_y + delta)
        # PageUp and PageDown can still be animating when an earlier row gets
        # its exact height. Move the animation's coordinates with the viewport.
        animation = self.app.animator._animations.get((id(self), "scroll_y"))
        if isinstance(animation, SimpleAnimation):
            animation.start_value += delta
            animation.end_value += delta
            animation.final_value += delta

    def arrange(self, size, optimal=False):
        old_y = self.paint_y
        requested = round(self.scroll_y)
        anchor = self.row_anchor(old_y) if old_y is not None else None
        # A page or wheel step is a distance from the last displayed row.
        # A thumb jump across the chat is a destination in the estimated geometry.
        distant = old_y is None or abs(requested - old_y) > size.height * 2
        destination = self.row_anchor(requested) if distant and not self.pinned else None
        full = super().arrange(size, optimal)
        if optimal:
            return full
        height = size.height
        maximum = max(0, self.rows.height - height)
        if old_y is None:
            previous = 0
        else:
            previous = max(0, min(maximum, self.anchor_position(anchor, old_y)))
        if self.pinned:
            y = maximum
        elif self.initial_row in self.rows.positions:
            y = self.rows.positions[self.initial_row]
        elif self.thumb_fraction is not None:
            y = round(self.thumb_fraction * maximum)
        elif distant:
            y = self.anchor_position(destination, requested)
        else:
            y = previous + requested - old_y
        y = max(0, min(maximum, y))
        if not self.pinned and requested != y:
            self.rebase_scroll(y - requested)

        if self.rows.ready(y, y + height):
            self.paint_y = y
            self.thumb_fraction = None
            self.initial_row = None
        else:
            self.paint_y = previous
            if self.thumb_fraction is not None and destination is not None and destination[0].resident:
                # While a cold Markdown reply is being mounted, start the
                # drag through rows we can already draw. Keep the thumb's
                # destination so this frame cannot consume the gesture.
                near = max(0, min(maximum, previous + (2 if y > previous else -2)))
                if self.rows.ready(near, near + height):
                    self.paint_y = near
        self.vertical_scrollbar.position = self.paint_y
        self.request_window()
        if self.screen._selecting or self.reflowing_anchor or self.loading_selection:
            self.paint_range = None
            return full
        start, end = max(0, self.paint_y - 3), self.paint_y + height + 3
        self.paint_range = (start, end)
        return self.limit_placements(full, Region(0, start, size.width, end - start))

    def stop_edge_scroll(self):
        # The timer can request another row before it is on screen. End the
        # drag in the viewport that the pointer was actually over.
        if self.paint_y is not None:
            self.set_reactive(Widget.scroll_y, self.paint_y)
            self.set_reactive(Widget.scroll_target_y, self.paint_y)

    @staticmethod
    def limit_placements(full, region):
        # Keep virtual geometry for scrolling. The compositor only needs to walk
        # descendants that can paint into the viewport.
        return type(full)(full.get_visible_placements(region), full.widgets,
                          full.scroll_spacing, full.spatial_map)

    @property
    def pinned(self):
        return self.initial_end or (self.is_anchored and not self._anchor_released)

    @property
    def can_update_window(self):
        return self.is_attached and not (self._pruning or self._closing or self.app._exit)

    def request_window(self):
        if not self.window_pending and self.can_update_window:
            self.window_pending = self.call_after_refresh(self.update_window)

    async def update_window(self):
        try:
            await self._update_window()
        finally:
            self.window_pending = False

    async def _update_window(self):
        # An after-refresh callback can run while Textual prunes the screen.
        if not self.can_update_window or self.loading_selection:
            return
        rows = self.rows
        area = self.scrollable_content_region
        height = area.height
        if height < 1:
            return
        if self.initial_end and rows.visible and self.paint_y == max(0, rows.height - height):
            self.initial_end = False
            self.to_end()
        y = max(0, self.rows.height - height) if self.pinned else round(self.scroll_y)
        if not self.initial_end and y == self.paint_y and not self.screen._selecting:
            # A settled move through retained Markdown needs no changes to
            # its surrounding widgets. Those would trigger a full layout.
            for row in rows.near(y, y + height):
                top = rows.positions[row]
                nested = getattr(row.widget, "rows", row.nested)
                retained = row.resident if nested is None else any(
                    child.resident for child in nested.near(y - top, y + height - top)
                )
                if retained and rows.ready(y, y + height):
                    start, end = y - height, y + height * 2
                    if nested is None and isinstance(row.widget, Reply):
                        row.widget.markdown.preload_grids(start - top, end - top)
                    elif nested is not None:
                        for child in nested.near(start - top, end - top):
                            if isinstance(child.widget, Reply) and not child.widget.streaming:
                                origin = top + nested.positions[child]
                                child.widget.markdown.preload_grids(start - origin, end - origin)
                    return
        extra = height
        # Keep one page on either side so ordinary wheel and page movement has content ready.
        start, end = y - extra - max(2, height // 4), y + height + extra
        if self.paint_y is not None and abs(y - self.paint_y) > height * 2:
            # Compose the destination page first on a thumb jump. Overscan
            # can fill in after the destination has been shown.
            spare = max(4, height // 4)
            start, end = y - spare, y + height + spare
        ranges = [(start, end)]
        if self.paint_y is not None and self.paint_y != y:
            ranges.append((self.paint_y, self.paint_y + height))
        viewport = [(y, y + height)]
        if self.paint_y is not None and self.paint_y != y:
            viewport.append((self.paint_y, self.paint_y + height))
        selected = set(self.screen.selections)
        # Textual selection is keyed by widget. Keep the endpoints and selected rows
        # until the gesture has been copied.
        selection = self.screen._select_state
        drag = selection is not None and self.screen._selecting
        if drag:
            start_widget = selection.start.content_widget or selection.start.container
            if self in start_widget.ancestors:
                selected.add(start_widget)
        protected = set(selected)
        for widget in selected:
            protected.update(widget.ancestors)
        mounted, preparing_large_reply = self.mount_ranges(ranges, viewport, protected, drag)
        if mounted:
            async def refresh_after_mount():
                await asyncio.gather(*mounted)
                if self.can_update_window and self.rows is rows:
                    self.refresh(layout=True)

            if preparing_large_reply:
                self.run_worker(refresh_after_mount(), group="transcript-mount")
            else:
                await refresh_after_mount()

    def mount_ranges(self, ranges, viewport, protected, drag):
        rows = self.rows
        want = {row for start, end in ranges for row in rows.near(start, end)}
        preparing_large_reply = False
        with self.app.batch_update():
            mounted = self.show_rows(want, protected)
            for widget, row in list(self.rows.mounted.items()):
                if isinstance(widget, ReplyBlock):
                    offset = self.rows.positions.get(row)
                    near = set()
                    if offset is not None:
                        near = {child for start, end in ranges
                                for child in widget.rows.near(start - offset, end - offset)}
                        cold_replies = {child for child in near if child.resident and child.widget is None}
                        if cold_replies and not drag:
                            # A large reply just outside the viewport can take
                            # longer to compose than the entire visible page.
                            visible = {child for start, end in viewport
                                       for child in widget.rows.near(start - offset, end - offset)}
                            near.difference_update(cold_replies - visible)
                        preparing_large_reply |= not cold_replies.isdisjoint(near)
                    mounted.extend(widget.show_rows(near, protected))
                    if offset is not None:
                        for item, child in widget.rows.mounted.items():
                            if isinstance(item, Reply) and child in widget.rows.positions:
                                self.prepare_grids(item, offset + widget.rows.positions[child],
                                                   ranges, protected, drag)
                elif isinstance(widget, Reply) and row in rows.positions:
                    self.prepare_grids(widget, rows.positions[row], ranges, protected, drag)
        return mounted, preparing_large_reply

    async def fill_selection(self, start, end, span, protected):
        # A wheel jump can leave a gap anywhere between the two endpoints.
        # Load those rows from the transcript before extracting their text.
        keep = set(protected)
        for widget in protected:
            keep.update(widget.ancestors)
        # Keep the current window in place while loading the missing rows.
        top = self.scroll_offset.y
        height = self.scrollable_content_region.height
        viewport = [(top, top + height)]
        self.loading_selection = True
        try:
            mounted, _ = self.mount_ranges([span, *viewport], viewport, keep, drag=True)
            await asyncio.gather(*mounted)
            for reply, _ in self.replies_in(span):
                if not reply.streaming:
                    await reply.markdown._mounted_event.wait()
            with self.app.batch_update():
                # Use the real widget widths for copied bands and to locate
                # deferred Markdown tables, even outside the viewport.
                self.screen._refresh_layout()
            span = self.selection_span(start, end)
            if span is None:
                return
            grids = [table for reply, top in self.replies_in(span) if not reply.streaming
                     for table in reply.markdown.grids_in(span[0] - top, span[1] - top)]
            await asyncio.gather(*(table.mount_grid() for table in grids if table.body is None))
        finally:
            self.loading_selection = False
            self.refresh(layout=True)

    def replies_in(self, span):
        start, end = span
        for row in self.rows.near(start, end):
            top = self.rows.positions[row]
            if isinstance(row.widget, Reply):
                yield row.widget, top
            elif row.nested is not None:
                for child in row.nested.near(start - top, end - top):
                    if isinstance(child.widget, Reply):
                        yield child.widget, top + row.nested.positions[child]

    def prepare_grids(self, reply, top, ranges, protected, drag):
        if reply.streaming:
            return
        start, end = ranges[0]
        if drag:
            reply.markdown.grids_ready(start - top, end - top)
        elif self.paint_y == round(self.scroll_y):
            reply.markdown.preload_grids(start - top, end - top)
        reply.markdown.trim_grids(min(start for start, _ in ranges) - top,
                                  max(end for _, end in ranges) - top, protected)

    def to_end(self):
        self.scroll_end(animate=False, immediate=True)
        self.follow(True)

    def reveal_on_layout(self, row):
        self.initial_end = False
        self.initial_row = row
        # Keep follow enabled, as after PageUp, with its anchor released.
        # Disabling the anchor would make the next resize pin us to the end.
        self._anchored = True
        self.release_anchor()

    def _scroll_to(self, x=None, y=None, **kwargs):
        self.thumb_fraction = None
        self.keyboard_paging = False
        self.initial_row = None
        if self.initial_end and y is not None and y < self.max_scroll_y:
            # Reopening requests the end once. Input can arrive while the
            # first nearby widgets are still mounting.
            self.initial_end = False
            self._anchored = True
        if self.app.animation_level == "none":
            kwargs["animate"] = False
        changed = super()._scroll_to(x, y, **kwargs)
        # A clamped PageDown can leave scroll_y unchanged. In that case Textual
        # has released the anchor but has no scroll change on which to restore it.
        if y is not None and y >= self.max_scroll_y and self.scroll_y >= self.max_scroll_y:
            self._check_anchor()
        return changed

    def drag_thumb(self, y, maximum):
        self.scroll_to(y=y, animate=False, immediate=True)
        self.thumb_fraction = max(0, min(1, y / maximum))

    def keyboard_page(self, step):
        # A second key advances from the first key's destination even if
        # the compositor is still painting intermediate frames.
        start = self.scroll_target_y if self.keyboard_paging else self.scroll_y
        height = self.scrollable_content_region.height
        target = start + step * height
        # Large Markdown can take longer to paint each frame. Send its page
        # directly to the destination so a delayed paint cannot hide a page.
        large = any(row.resident for row in self.rows.near(min(start, target), max(start, target) + height))
        self.scroll_to(y=target, animate=not large, immediate=True)
        self.keyboard_paging = True

    def _size_updated(self, size, virtual_size, container_size, layout=True):
        changed = super()._size_updated(size, virtual_size, container_size, layout)
        if self.pinned:
            self.set_reactive(Widget.scroll_y, self.max_scroll_y)
            self.set_reactive(Widget.scroll_target_y, self.max_scroll_y)
            if self.paint_y is not None:
                self.vertical_scrollbar.position = self.paint_y
        return changed

    def last_visible_widget(self):
        return next((row.widget for row in reversed(self.rows.entries)
                     if not row.hidden and (row.widget is None or row.widget.display)), None)

    def refresh_band_labels(self):
        for widget in self.rows.mounted:
            if isinstance(widget, UserMessage) and callable(widget.label):
                if widget.label() != getattr(widget, "shown_label", None):
                    widget.refresh(layout=True)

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
        if self.initial_row is not None:
            return
        tall = self.virtual_size.height > self.scrollable_content_region.height
        if not tall:
            if self.is_anchored and self._anchor_released:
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
        self.request_window()
        if getattr(self.app, "unseen_reply", None):
            self.app.refresh_status()             # "↓ Codex replied" goes once the bottom is reached

    def _on_mouse_scroll_up(self, event):
        if self.app.switch_active_at(event.time):        # Tab held: the wheel steps the model
            event.stop()
            event.prevent_default()
            self.app.switch_step_model(-1, event.time)

    def _on_mouse_scroll_down(self, event):
        if self.app.switch_active_at(event.time):
            event.stop()
            event.prevent_default()
            self.app.switch_step_model(1, event.time)


class Rule(OutsideSelection, Widget):
    """A full-width hairline."""
    DEFAULT_CSS = "Rule { height: 1; width: 1fr; }"

    def __init__(self, glyph, **kwargs):
        super().__init__(**kwargs)
        self.glyph = glyph

    def render(self):
        return Text(self.glyph * self.size.width, style=DIMMER)


def block_row(agent, glyphs, rows):
    def estimate(width):
        return rows.estimate(max(1, width - 1))

    return Row(make=partial(ReplyBlock, agent, glyphs, rows=rows), estimate=estimate, nested=rows,
               resident=any(row.resident or row.make is None for row in rows.entries))


class ReplyText:
    """The source of a reply segment, independent of its Markdown widget."""

    def __init__(self, streaming=False, source=""):
        self.streaming = streaming
        self.source = source
        self.row = Row(make=self.make_widget, estimate=self.height_at, tight_first=True, data=self)
        if not streaming:
            self.keep_large_reply()

    def keep_large_reply(self):
        # Use Textual's original Markdown subtree for documents that are too
        # expensive to discard and reconstruct when the scrollbar moves.
        self.row.resident = large_reply(self.source)

    def height_at(self, width):
        lines = self.source[:Reply.LIMIT].splitlines()
        return max(1, sum(max(1, (len(line) + width - 3) // max(1, width - 2)) for line in lines))

    def make_widget(self):
        if not self.streaming:
            return reply_from_text(self.source)
        widget = Reply(streaming=True)
        widget.source = self.source
        return widget

    async def write(self, delta):
        self.source += delta
        widget = self.row.widget
        if widget is not None:
            await widget.write(delta)
        else:
            self.row.invalid = True

    async def finish(self, text=None, *, block=None):
        if text is not None:
            self.source = text
        self.streaming = False
        self.keep_large_reply()
        self.row.invalid = True
        widget = self.row.widget
        if widget is not None:
            self.row.busy = True
            try:
                await widget.finish(self.source)
            finally:
                self.row.busy = False
        elif self.row.resident and block is not None:
            await block.prepare_reply(self.row)


def item_row(widget):
    """Keep the immutable inputs needed to redraw a transcript item."""
    top = 0 if widget.has_class("tight") else 1
    if isinstance(widget, ToolRow):
        row = widget.model.row
        row.top = top
        return row
    if isinstance(widget, Reply):
        row = ReplyText(widget.streaming, widget.source).row
        row.top = top
        return row
    if isinstance(widget, UserMessage):
        make = partial(UserMessage, widget.text, widget.glyphs, widget.agent, widget.terminal,
                       widget.relay, widget.label, single=widget.single, divider=widget.divider,
                       earlier_turn=widget.earlier_turn, awareness=widget.awareness, skill_hint=widget.skill_hint,
                       quiet=widget.quiet)
        return Row(make=make, top=top)
    from ui.terminal import CommandOutput
    if isinstance(widget, CommandOutput) and widget.stored_end is not None:
        return Row(make=partial(CommandOutput, widget.glyphs, widget.output_text(),
                                end=widget.stored_end, cut=widget.cut), top=top)
    if type(widget) is Line:
        make = partial(Line, glyph=widget.glyph, text=widget.text, detail=widget.detail,
                       extra_classes=tuple(widget.classes), body=widget.body, meta=widget.meta,
                       note=widget.note)
        return Row(make=make, top=top, tight_first=True, data=None if widget.meta else widget.text)
    return Row(widget=widget)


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
