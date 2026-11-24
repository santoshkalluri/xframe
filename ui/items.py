"""Transcript items. Every item has the same 2-column gutter for its glyph.

All agent and user text arrives here already cleaned (textsafe.clean) and is
always wrapped in rich Text objects, so markup in it is never interpreted.
Each item can describe itself as a history record and be rebuilt from one.
"""

from pygments.token import Token
from rich.segment import Segment, Segments
from rich.style import Style
from rich.text import Text
from textual.containers import Horizontal, Vertical, VerticalScroll
from textual.highlight import HighlightTheme
from textual.scrollbar import ScrollBarRender
from textual.widget import Widget
from textual.widgets import Markdown, Static
from textual.widgets._markdown import MarkdownFence

from agents import name as agent_name
from textsafe import clean, one_line
from terminal_ui import SUBTITLE, WORDMARK
from ui.theme import (ACCENT, ACCENT_BOLD, BOLD, DIM, DIMMER, ERROR, ERROR_BOLD, LINE, PLAIN, QUIET_STRING, WARN,
                      WARN_BOLD, WARN_DIM)
from ui.intro import EDGE
from version import VERSION
from workspace import relative_time, tilde

WORDMARK_WIDTH = max(len(line) for line in WORDMARK)

# How a stored task state looks: (label, style). Unknown states show as stored, dim.
TASK_LOOK = {"open": ("open", ACCENT), "closed": ("done", DIMMER)}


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


class Gutter(Static):
    DEFAULT_CSS = "Gutter { width: 2; height: 1; }"


class Item(Horizontal):
    """Base: gutter glyph + body."""
    DEFAULT_CSS = """
    Item { height: auto; margin-top: 1; }
    Item.tight { margin-top: 0; }
    Item > .body { width: 1fr; height: auto; }
    """


class UserMessage(Item):
    """What you sent. A very long message (a large paste) is shown as its start and its
    size: it was sent in full, the screen only keeps it short."""
    SHOWN_LINES = 6

    def __init__(self, text, glyphs):
        super().__init__()
        self.text = text
        self.glyphs = glyphs

    def compose(self):
        from ui.composer import is_large, size_words
        yield Gutter(Text(self.glyphs.prompt, style=ACCENT_BOLD))
        if is_large(self.text):
            head = "\n".join(self.text[:4000].splitlines()[:self.SHOWN_LINES])
            body = plain(head)
            body.append(f"\n{self.glyphs.ellipsis} {size_words(self.text)} in all, sent in full", style=DIMMER)
            yield Static(body, classes="body")
        else:
            yield Static(plain(self.text), classes="body")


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

    def __init__(self, streaming):
        super().__init__()
        self.streaming = streaming     # opened by deltas, waiting for its final text
        self.source = ""
        self.markdown = QuietMarkdown(open_links=False, classes="body", parser_factory=parser)
        self.stream = None

    def on_mount(self):
        if not self.app.glyphs.fancy:
            self.markdown.BULLETS = QuietMarkdown.ASCII_BULLETS
            self.markdown.add_class("ascii")

    def compose(self):
        yield Gutter("")
        yield self.markdown

    async def write(self, delta):
        before = len(self.source)
        self.source += delta
        if before >= self.LIMIT:
            return
        if self.stream is None:
            self.stream = Markdown.get_stream(self.markdown)
        await self.stream.write(delta[: self.LIMIT - before])

    def shown(self, text):
        if len(text) <= self.LIMIT:
            return text
        hidden = len(text) - self.LIMIT
        return text[: self.LIMIT] + f"\n\n*… {hidden:,} more characters not shown here*\n"

    async def finish(self, text=None):
        """Flush the stream; the final text, when given, is authoritative."""
        if self.stream is not None:
            await self.stream.stop()
            self.stream = None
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
        if self.state == "running":
            self.frame = frame
            self.glyph_cell.update(Text(self.glyphs.spin(frame), style=ACCENT))

    def refresh_view(self):
        g = self.glyphs
        glyph = {"running": Text(g.spin(self.frame), style=ACCENT),
                 "ok": Text(g.ok, style=DIM),           # one level above the grey text, below red
                 "error": Text(g.fail, style=ERROR_BOLD),
                 "denied": Text(g.denied, style=WARN_BOLD),
                 "stopped": Text(g.stop, style=DIMMER)}[self.state]
        self.glyph_cell.update(glyph)
        head = Text()
        head.append(clean(self.tool_name), style=BOLD if self.state != "ok" else PLAIN)
        if self.summary:
            head.append("  ")
            head.append(clean(self.summary), style=DIM)
        if self.state == "denied":
            head.append("  permission denied", style=WARN)
        elif self.state == "stopped":
            head.append("  stopped", style=DIMMER)
        self.head_cell.update(head)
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


def warn_line(glyphs, text):
    return Line(glyphs.warn, text, glyph_style=WARN_BOLD, style=WARN)


def config_line(glyphs, text):
    """An agent's own configuration warning: one dim amber line."""
    return Line(glyphs.warn, text, glyph_style=WARN_DIM, style=WARN_DIM, single=True)


def info_line(glyphs, text, tight=False):
    return Line("", text, style=DIM, tight=tight)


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


class Welcome(Static):
    """Wordmark plus a real overview of the workspace. Lays itself out for its width.

    facts: {"agents": [Agent] or None while probing, "recent": [session rows],
            "tasks": (open, done, running), "recent_tasks": [task rows]}
    Empty sections are left out.
    """
    DEFAULT_CSS = "Welcome { width: 1fr; height: auto; padding: 1 0 0 0; }"

    HEADER = len(WORDMARK) + 2        # wordmark, subtitle line, blank line

    def __init__(self, glyphs, workspace_path, facts):
        super().__init__()
        self.glyphs = glyphs
        self.workspace_path = workspace_path
        self.facts = facts
        self.intro = None                 # ui.intro.Intro while the opening animation plays

    @property
    def agents(self):
        return self.facts.get("agents")

    def set_facts(self, facts):
        self.facts = facts
        self.refresh(layout=True)

    def big(self, width):
        return (self.glyphs.fancy and width >= WORDMARK_WIDTH + 2
                and self.app.size.height >= 22)

    def render(self):
        text = self.full()
        if self.intro is None:
            return text
        width = max(10, self.size.width or self.app.size.width)
        if not self.big(width):
            self.intro.finish()
            return text
        return self.animated(text)

    def animated(self, text):
        """The same lines (same height, nothing below moves), partly revealed."""
        lines = text.split("\n")
        self.intro.rows = max(0, len(lines) - self.HEADER)
        columns, subtitle, shown, fresh = self.intro.frame()
        out = []
        for index, line in enumerate(lines):
            if index < len(WORDMARK):
                visible = line[: 2 + columns]
                if columns < self.intro.width:
                    edge = max(2, 2 + columns - EDGE)
                    visible.stylize(DIM, edge, 2 + columns)
                out.append(visible)
            elif index == len(WORDMARK):
                if subtitle == "hidden":
                    out.append(Text(""))
                else:
                    if subtitle == "dim":
                        line.stylize(DIM)
                    out.append(line)
            elif index < self.HEADER:
                out.append(line)
            else:
                row = index - self.HEADER
                if row >= shown:
                    out.append(Text(""))
                else:
                    if fresh and row == shown - 1:
                        line.stylize(DIM)
                    out.append(line)
        return Text("\n", no_wrap=True, overflow="ellipsis").join(out)

    def full(self):
        width = max(10, self.size.width or self.app.size.width)
        g = self.glyphs
        out = Text(no_wrap=True, overflow="ellipsis")
        gutter = "  "
        if self.big(width):
            for line in WORDMARK:
                out.append(gutter + line + "\n", style=ACCENT_BOLD)
            out.append(gutter + SUBTITLE, style=ACCENT)
            out.append("   v" + VERSION + "\n", style=DIMMER)
        else:
            out.append(gutter + "XFRAME", style=ACCENT_BOLD)
            subtitle = "  " + SUBTITLE.lower()
            version = "  v" + VERSION
            if width - 8 >= len(subtitle) + len(version):
                out.append(subtitle, style=ACCENT)
            if width - 8 >= len(version):
                out.append(version, style=DIMMER)
            out.append("\n")
        out.append("\n")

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
                    out.append(cell, style=style)
                    used += cells(cell)
                    if not last and used + 2 <= avail:
                        out.append("  ")
                        used += 2
                out.append("\n")

        label("workspace")
        out.append(middle(tilde(self.workspace_path), avail, g.ellipsis) + "\n")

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
                piece.append(" " + agent.name, style=PLAIN if agent.installed else DIMMER)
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
                if agent.installed and agent.model:
                    piece.append(f" {g.dot} ", style=DIMMER)
                    piece.append(agent.model + (f" {agent.effort}" if agent.effort else ""), style=DIM)
                    if agent.model_source not in ("", "your choice"):
                        piece.append(f" ({agent.model_source})", style=DIMMER)
                elif agent.installed and not broken and agent.state != "checking" and agent.unknown_model:
                    piece.append(f" {g.dot} ", style=DIMMER)
                    piece.append(agent.unknown_model, style=DIMMER)
                if agent.installed and agent.folder_login:
                    piece.append(f" {g.dot} ", style=DIMMER)
                    piece.append(agent.folder_login, style=WARN)
                shown = usage_text(agent.usage, g)       # empty when broken or paying per token
                if agent.installed and shown and agent.state != "limit reached":
                    piece.append(f" {g.dot} ", style=DIMMER)
                    piece.append_text(shown)
                elif agent.installed and not shown and not broken and agent.state != "checking" and \
                        agent.usage_note:
                    piece.append(f" {g.dot} ", style=DIMMER)
                    piece.append(agent.usage_note, style=DIMMER)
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

        open_count, done_count, running = self.facts.get("tasks", (0, 0, 0))
        recent_tasks = self.facts.get("recent_tasks") or []
        if open_count or done_count:
            label("tasks")
            parts = [f"{open_count} open", f"{done_count} completed"]
            if running:
                parts.append(f"{running} running")
            out.append(f" {g.dot} ".join(parts) + "\n", style=DIM)
            rows = []
            for task in recent_tasks:
                state_label, state_style = task_look(task["state"])
                row = [(state_label, state_style), (one_line(task["objective"], 200), PLAIN)]
                if avail >= 60:
                    row.append((agent_name(task["agent"]), DIMMER))
                rows.append(row)
            table("", rows)

        recent = self.facts.get("recent") or []
        if recent:
            rows = []
            for item in recent:
                row = [(agent_name(item["agent"]), DIM), (one_line(item["title"], 200), PLAIN)]
                if avail >= 60:
                    row += [(item["native_id"][:8], DIMMER), (relative_time(item["updated"]), DIMMER)]
                rows.append(row)
            table("recent", rows)
        out.rstrip()
        return out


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

    def follow(self, force=False):
        tall = self.virtual_size.height > self.scrollable_content_region.height
        if not tall:
            if self.is_anchored:
                self.anchor(False)
            return
        if force or not self.is_anchored:
            self.anchor()

    def on_resize(self):
        self.call_after_refresh(self.follow)


class Rule(Widget):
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
