"""Transcript items. Every item has the same 2-column gutter for its glyph.

All agent and user text arrives here already cleaned (textsafe.clean) and is
always wrapped in rich Text objects, so markup in it is never interpreted.
"""

from rich.text import Text
from textual.containers import Horizontal, Vertical, VerticalScroll
from textual.widget import Widget
from textual.widgets import Markdown, Static

from textsafe import clean, one_line
from ui.chooser import cell_pad
from ui.theme import (ACCENT, ACCENT_BOLD, BOLD, DIM, DIMMER, ERROR, ERROR_BOLD, PLAIN, WARN,
                      WARN_BOLD)
from version import VERSION
from terminal_ui import SUBTITLE, WORDMARK
from workspace import relative_time, tilde

WORDMARK_WIDTH = max(len(line) for line in WORDMARK)


def plain(text, style=PLAIN):
    """Agent or user text as a Text object: never parsed as markup."""
    return Text(clean(text), style=style)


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
    def __init__(self, text, glyphs):
        super().__init__()
        self.text = text
        self.glyphs = glyphs

    def compose(self):
        yield Gutter(Text(self.glyphs.prompt, style=ACCENT_BOLD))
        yield Static(plain(self.text), classes="body")


class QuietMarkdown(Markdown):
    """Agent replies: headings and emphasis by weight only, quiet code blocks."""
    DEFAULT_CSS = """
    QuietMarkdown { padding: 0; margin: 0; }
    QuietMarkdown MarkdownHeader { margin: 1 0 0 0; }
    QuietMarkdown MarkdownH1 { content-align: left top; text-style: bold underline; }
    QuietMarkdown > MarkdownBlock:first-child { margin-top: 0; }
    QuietMarkdown > MarkdownBlock:last-child { margin-bottom: 0; }
    QuietMarkdown MarkdownFence { margin: 0 0 1 0; padding: 0 0 0 2; }
    QuietMarkdown MarkdownFence > Label,
    QuietMarkdown MarkdownFence:ansi > Label { padding: 0; }
    QuietMarkdown MarkdownFence:ansi { margin: 0 0 1 0; }
    QuietMarkdown MarkdownBlockQuote { border-left: outer ansi_bright_black !important; padding: 0 0 0 1;
                                       margin: 0 0 1 0; background: ansi_default; }
    QuietMarkdown MarkdownBullet { color: ansi_bright_black !important; }
    QuietMarkdown MarkdownHorizontalRule { border-bottom: solid ansi_bright_black; }
    QuietMarkdown MarkdownBlock:dark > .code_inline,
    QuietMarkdown MarkdownBlock:light > .code_inline,
    QuietMarkdown MarkdownBlock > .code_inline { text-style: bold; color: ansi_default; background: ansi_default; }
    QuietMarkdown MarkdownTableContent > .header { color: ansi_default; }
    """


class Reply(Item):
    """One segment of agent text, streamed as Markdown."""

    def __init__(self, streaming):
        super().__init__()
        self.streaming = streaming     # opened by deltas, waiting for its final text
        self.source = ""
        self.markdown = QuietMarkdown(open_links=False, classes="body")
        self.stream = None

    def compose(self):
        yield Gutter("")
        yield self.markdown

    async def write(self, delta):
        if self.stream is None:
            self.stream = Markdown.get_stream(self.markdown)
        self.source += delta
        await self.stream.write(delta)

    async def finish(self, text=None):
        """Flush the stream; the final text, when given, is authoritative."""
        if self.stream is not None:
            await self.stream.stop()
            self.stream = None
        if text is not None and text != self.source:
            self.source = text
            await self.markdown.update(text)
        elif self.source and self.markdown.source != self.source:
            await self.markdown.update(self.source)
        self.streaming = False


class ToolRow(Item):
    """name  summary   with a live state glyph; failed calls show their first output lines."""
    DEFAULT_CSS = """
    ToolRow > Vertical { width: 1fr; height: auto; }
    ToolRow .head { width: 1fr; height: 1; text-wrap: nowrap; text-overflow: ellipsis; }
    ToolRow .output { width: 1fr; height: auto; }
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
            self.glyph_cell.update(Text(self.glyphs.spinner[frame % len(self.glyphs.spinner)], style=ACCENT))

    def refresh_view(self):
        g = self.glyphs
        glyph = {"running": Text(g.spinner[self.frame % len(g.spinner)], style=ACCENT),
                 "ok": Text(g.ok, style=DIMMER),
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
            text = Text("\n".join(lines[:3]), style=DIMMER)
            if extra > 0:
                text.append(f"\n{g.ellipsis} {extra} more line{'s' if extra > 1 else ''}", style=DIMMER)
            self.output_cell.update(text)
        self.output_cell.display = bool(show)


class Line(Item):
    """A one-line note with optional detail lines: errors, warnings, info, turn footers."""
    DEFAULT_CSS = """
    Line > Vertical { width: 1fr; height: auto; }
    Line .main { width: 1fr; height: auto; }
    Line .detail { width: 1fr; height: auto; }
    """

    def __init__(self, glyph, text, *, glyph_style=PLAIN, style=PLAIN, detail="", tight=False):
        super().__init__(classes="tight" if tight else "")
        self.glyph = Text(glyph, style=glyph_style)
        self.text = text if isinstance(text, Text) else plain(text, style)
        self.detail = detail

    def compose(self):
        yield Gutter(self.glyph)
        with Vertical():
            yield Static(self.text, classes="main")
            if self.detail:
                yield Static(plain(self.detail, DIMMER), classes="detail")


def error_line(glyphs, text, detail=""):
    return Line(glyphs.fail, text, glyph_style=ERROR_BOLD, style=ERROR, detail=detail)


def warn_line(glyphs, text):
    return Line(glyphs.warn, text, glyph_style=WARN_BOLD, style=WARN)


def info_line(glyphs, text, tight=False):
    return Line("", text, style=DIM, tight=tight)


def footer_text(glyphs, parts):
    return Text(f" {glyphs.dot} ".join(parts), style=DIMMER)


class Welcome(Static):
    """Wordmark plus real facts. Lays itself out for the width it has."""
    DEFAULT_CSS = "Welcome { width: 1fr; height: auto; padding: 1 0 0 0; }"

    def __init__(self, glyphs, workspace_path, agents=None, recent=()):
        super().__init__()
        self.glyphs = glyphs
        self.workspace_path = workspace_path
        self.agents = agents      # None while the probe runs
        self.recent = list(recent)

    def set_facts(self, agents, recent):
        self.agents = agents
        self.recent = list(recent)
        self.refresh(layout=True)

    def big(self, width):
        return (self.glyphs.fancy and width >= WORDMARK_WIDTH + 2
                and self.app.size.height >= 22)

    def render(self):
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
            rest = width - 2 - 6
            subtitle = "  " + SUBTITLE.lower()
            version = "  v" + VERSION
            if rest >= len(subtitle) + len(version):
                out.append(subtitle, style=ACCENT)
            out.append(version + "\n", style=DIMMER)
        out.append("\n")

        label_width = 11
        avail = width - 2 - label_width

        def rows(label, table):
            """table: list of rows of (text, style). Columns line up; the widest gives way."""
            if not table:
                return
            columns = max(len(r) for r in table)
            widths = [max(Text(str(r[c][0])).cell_len if c < len(r) else 0 for r in table)
                      for c in range(columns)]
            while sum(widths) + 2 * (columns - 1) > avail and max(widths) > 6:
                widths[widths.index(max(widths))] -= 1
            for index, cells in enumerate(table):
                out.append(gutter + (label if index == 0 else "").ljust(label_width), style=DIMMER)
                for column, (text, style) in enumerate(cells):
                    last = column == len(cells) - 1
                    cell = cell_pad(text, widths[column], g.ellipsis)
                    out.append(cell.rstrip() if last else cell + "  ", style=style)
                out.append("\n")

        rows("workspace", [[(tilde(self.workspace_path), PLAIN)]])
        if self.agents is None:
            rows("agents", [[("detecting" + g.ellipsis, DIMMER)]])
        else:
            table = []
            for agent in self.agents:
                if agent.installed and agent.version:
                    detail = (agent.version, DIM)
                elif agent.installed:
                    detail = (agent.error or "version unknown", WARN)
                else:
                    detail = ("not installed", DIMMER)
                table.append([(agent.name, PLAIN if agent.installed else DIMMER), detail])
            rows("agents", table)
        if self.recent:
            names = {"claude": "Claude Code", "codex": "Codex"}
            table = []
            for item in self.recent:
                cells = [(names.get(item["agent"], item["agent"]), DIM), (one_line(item["title"], 200), PLAIN)]
                if avail >= 60:
                    cells += [(item["native_id"][:8], DIMMER), (relative_time(item["updated"]), DIMMER)]
                table.append(cells)
            rows("recent", table)
        out.rstrip()
        return out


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
    DEFAULT_CSS = "Rule { height: 1; width: 1fr; color: ansi_bright_black; }"

    def __init__(self, glyph, **kwargs):
        super().__init__(**kwargs)
        self.glyph = glyph

    def render(self):
        return Text(self.glyph * self.size.width, style=DIMMER)
