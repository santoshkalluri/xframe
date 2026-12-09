"""The one list overlay used for the slash palette and every picker.

It sits directly above the input. The input line is its filter: typing filters,
arrows move, Enter picks, Tab completes (palette), Esc closes.
"""

from dataclasses import dataclass, field

from rich.text import Text
from textual.message import Message
from textual.widget import Widget

from ui.theme import ACCENT_BOLD, DIM, DIMMER


@dataclass
class Choice:
    value: object
    cells: list                      # [(text, style)], one per column
    search: str = ""                 # extra words to match
    enabled: bool = True
    name_column: int = 0             # column that gets prefix priority
    keep_name_style: bool = False
    detail: str = ""                 # a second line for saved-turn excerpts


@dataclass
class Picker:
    kind: str                        # palette, agents, sessions
    title: str
    choices: list = field(default_factory=list)
    empty: str = "nothing here yet"
    keeps_input: bool = False        # a question asked about the draft: it never filters by,
                                     # or clears, what is typed in the input
    keys: dict = field(default_factory=dict)   # one-letter shortcuts {key: value} (an empty input only)
    on_escape: object = None         # Esc picks this value (a card's "leave it" or "drop")
    separate_filter: bool = False    # hold the chat draft while this list uses the composer
    initial: int = 0                 # selected row when the unfiltered list opens


def score(query, choice, *, match_dashes=False):
    """Higher is better; None means no match.

    Name: prefix, then substring, then letters in order (fuzzy). Other columns and
    the extra search words: word prefix only, so short queries stay precise.
    """
    query = query.lower().lstrip("/")
    if not query:
        return 0
    name = str(choice.cells[choice.name_column][0]).lower().lstrip("/")
    if name.startswith(query):
        return 500 - len(name)
    if query in name:
        return 400 - name.index(query)
    words = " ".join([str(text) for text, _ in choice.cells] + [choice.search]).lower()
    words = words.replace("/", " ").replace("-", " ").replace("_", " ").split()
    if any(word.startswith(query) for word in words):
        return 300
    phrase = query.replace("-", " ").strip() if match_dashes else query
    if " " in phrase and phrase in " ".join(words):
        return 250
    position = 0
    for char in query:
        position = name.find(char, position)
        if position < 0:
            return None
        position += 1
    return 100 - position


def cell_pad(text, width, ellipsis):
    value = Text(str(text))
    if value.cell_len > width:
        value.truncate(max(0, width - len(ellipsis)))
        value.append(ellipsis)
    return value.plain + " " * max(0, width - value.cell_len)


class Chooser(Widget):
    """Line 0: a full-width hairline. Line 1: title. Then the rows."""
    DEFAULT_CSS = "Chooser { height: auto; width: 1fr; }"
    MAX_ROWS = 12
    HEAD = 2

    class Picked(Message):
        def __init__(self, picker, choice):
            super().__init__()
            self.picker = picker
            self.choice = choice

    def __init__(self, glyphs, **kwargs):
        super().__init__(**kwargs)
        self.glyphs = glyphs
        self.picker = None
        self.query = ""
        self.matches = []
        self.index = 0
        self.top = 0

    @property
    def is_open(self):
        return self.picker is not None

    def open(self, picker, query=""):
        self.picker = picker
        self.index = 0
        self.top = 0
        self.filter(query)
        if not query.strip() and self.matches:
            self.index = min(picker.initial, len(self.matches) - 1)
            self._skip_disabled(1)
            self.show_selection()
        self.display = True

    def close(self):
        self.picker = None
        self.matches = []
        self.display = False

    def filter(self, query):
        self.query = query
        if self.picker is None:
            return
        literal = query.strip().casefold()
        ranked = []
        for order, choice in enumerate(self.picker.choices):
            if self.picker.kind == "find":
                text = " ".join([str(value) for value, _ in choice.cells] + [choice.detail]).casefold()
                value = 0 if literal in text else None
            else:
                value = score(query.strip(), choice, match_dashes=self.picker.kind == "sessions")
                if self.picker.kind == "model" and literal:
                    search = str(choice.search).casefold()
                    if literal == search:
                        value = 600
                    elif search.startswith(literal):
                        value = 500
                if self.picker.kind == "palette" and literal == "se" and choice.value == "/sessions":
                    value = 500  # keep /se + Enter opening saved chats now that /setup also matches
                if self.picker.kind == "model" and value is not None and 400 < value < 600:
                    # Every name that begins with the typed words ranks alike, so the list's own order
                    # decides: "sonnet" + Enter picks the newest sonnet, not the one with the shortest name.
                    value = 500
            if value is not None:
                ranked.append((-value if query.strip() else 0, order, choice))
        ranked.sort(key=lambda item: (item[0], item[1]))
        self.matches = [choice for _, _, choice in ranked]
        self.index = 0
        self.top = 0
        self._skip_disabled(1)
        self.refresh(layout=True)

    def _skip_disabled(self, step):
        for _ in range(len(self.matches)):
            if self.matches and not self.matches[self.index].enabled:
                self.index = (self.index + step) % len(self.matches)

    def move(self, step):
        if not self.matches:
            return
        self.index = (self.index + step) % len(self.matches)
        self._skip_disabled(step)
        self.show_selection()

    def page(self, step):
        if not self.matches:
            return
        index = max(0, min(len(self.matches) - 1, self.index + step * self.visible_rows()))
        while index != self.index and not self.matches[index].enabled:
            index -= step
        self.index = index
        self.show_selection()

    def show_selection(self):
        rows = self.visible_rows()
        if self.index < self.top:
            self.top = self.index
        elif self.index >= self.top + rows:
            self.top = self.index - rows + 1
        self.refresh()

    def current(self):
        if self.matches and self.matches[self.index].enabled:
            return self.matches[self.index]
        return None

    def visible_rows(self):
        # Leave the transcript at least a few rows; the overlay never takes over a small screen.
        space = max(1, (self.app.size.height - 6) // 2)
        return max(1, min(self.MAX_ROWS, space // self.row_height, len(self.matches) or 1))

    @property
    def row_height(self):
        return 2 if self.picker is not None and self.picker.kind == "find" and self.matches else 1

    def get_content_height(self, container, viewport, width):
        if self.picker is None:
            return 0
        return self.HEAD + self.visible_rows() * self.row_height

    def on_click(self, event):
        row = event.y - self.HEAD
        if self.picker is None or row < 0 or not self.matches:
            return
        index = self.top + row // self.row_height
        if index < len(self.matches) and self.matches[index].enabled:
            self.index = index
            self.refresh()
            self.post_message(self.Picked(self.picker, self.matches[index]))

    def on_mouse_scroll_down(self, event):
        event.stop()
        self.move(1)

    def on_mouse_scroll_up(self, event):
        event.stop()
        self.move(-1)

    def render(self):
        g = self.glyphs
        width = self.size.width
        out = Text(no_wrap=True, overflow="crop")
        if self.picker is None:
            return out
        out.append(g.rule * width + "\n", style=DIMMER)
        title = Text("  " + self.picker.title, style=DIM)
        if len(self.matches) > self.visible_rows():
            count = f"{self.index + 1}/{len(self.matches)}"
            title.append(" " * max(1, width - title.cell_len - len(count) - 2))
            title.append(count, style=DIMMER)
        out.append_text(title)
        if not self.matches:
            out.append("\n  ")
            out.append("no match for " + repr(self.query.strip()) if self.query.strip()
                       else self.picker.empty, style=DIMMER)
            return out
        rows = self.matches[self.top:self.top + self.visible_rows()]
        columns = max(len(choice.cells) for choice in self.matches)
        widths = [0] * columns
        for choice in self.matches:
            for column, (text, _) in enumerate(choice.cells):
                widths[column] = max(widths[column], Text(str(text)).cell_len)
        # Cap columns so the row fits; the widest column gives way first.
        avail = width - 2 - 2 * (columns - 1)
        while sum(widths) > avail and max(widths) > 4:
            widest = widths.index(max(widths))
            widths[widest] -= 1
        for offset, choice in enumerate(rows, self.top):
            selected = offset == self.index
            out.append("\n")
            out.append(g.select + " " if selected else "  ", style=ACCENT_BOLD)
            for column, (text, style) in enumerate(choice.cells):
                last = column == len(choice.cells) - 1
                cell = cell_pad(text, widths[column], g.ellipsis)
                if last:
                    cell = cell.rstrip()
                if not choice.enabled:
                    style = DIMMER
                elif isinstance(style, tuple):
                    from ui.items import append_cell
                    append_cell(out, cell, style)            # one style per character (agent dots)
                    if not last:
                        out.append("  ")
                    continue
                elif selected and column == choice.name_column and not choice.keep_name_style:
                    style = ACCENT_BOLD
                elif selected:
                    style = DIM if style == DIMMER else style
                out.append(cell, style=style)
                if not last:
                    out.append("  ")
            if self.row_height == 2:
                out.append("\n  ")
                out.append(cell_pad(choice.detail, max(0, width - 2), g.ellipsis), style=DIM)
        return out
