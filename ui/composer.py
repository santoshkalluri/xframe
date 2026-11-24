"""The input at the bottom: multi-line, with history.

Enter sends. Ctrl+J or Alt+Enter inserts a newline (so does a trailing
backslash before Enter). Up on the first line and Down on the last line walk
the input history. Keys the app needs first (palette and picker navigation)
are offered to the app before the text area sees them.
"""

from textual.message import Message
from textual.widgets import TextArea

NEWLINE_KEYS = ("ctrl+j", "newline", "alt+enter", "shift+enter", "ctrl+enter")


class Composer(TextArea):
    DEFAULT_CSS = """
    Composer {
        height: auto; max-height: 6; min-height: 1; width: 1fr;
        border: none; padding: 0; margin: 0;
        background: ansi_default; color: ansi_default;
        scrollbar-size: 0 0;
    }
    Composer:focus { border: none; }
    Composer .text-area--cursor-line { background: ansi_default; }
    Composer .text-area--placeholder { color: ansi_default; text-style: dim; }
    Composer .text-area--selection { text-style: reverse; background: ansi_default; }
    """

    class Submitted(Message):
        def __init__(self, text):
            super().__init__()
            self.text = text

    def __init__(self, **kwargs):
        super().__init__(compact=True, highlight_cursor_line=False, soft_wrap=True,
                         show_line_numbers=False, tab_behavior="focus", **kwargs)
        self.entries = []
        self.position = None      # index into entries while browsing history
        self.draft = ""

    def set_history(self, entries):
        self.entries = list(entries)
        self.position = None

    def remember(self, text):
        if text and (not self.entries or self.entries[-1] != text):
            self.entries.append(text)
        self.position = None

    def set_value(self, text):
        self.load_text(text)
        last = self.document.line_count - 1
        self.move_cursor((last, len(self.document.get_line(last))))

    async def _on_paste(self, event):
        """Pasted text may carry escape sequences or control characters: keep only text.

        Textual also calls TextArea._on_paste (it walks the class tree) unless the
        default is prevented, so this handler inserts and stops it.
        """
        from textsafe import clean
        from ui.paste import PLACEHOLDER
        self.app.finish_intro()
        event.prevent_default()
        event.stop()
        text = clean(event.text.replace(PLACEHOLDER, "\x1b"), tab=4)
        if result := self._replace_via_keyboard(text, *self.selection):
            self.move_cursor(result.end_location)

    async def _on_key(self, event):
        key = event.key
        if self.app.composer_key(key):
            event.stop()
            event.prevent_default()
            return
        if key == "enter":
            event.stop()
            event.prevent_default()
            row, column = self.cursor_location
            line = self.document.get_line(row)
            if column > 0 and line[:column].endswith("\\"):
                self.replace("\n", (row, column - 1), (row, column))
                return
            self.post_message(self.Submitted(self.text))
            return
        if key in NEWLINE_KEYS:
            event.stop()
            event.prevent_default()
            self.insert("\n")
            return
        if key == "up" and self.cursor_location[0] == 0 and self.entries:
            event.stop()
            event.prevent_default()
            self.history_step(-1)
            return
        if key == "down" and self.position is not None \
                and self.cursor_location[0] == self.document.line_count - 1:
            event.stop()
            event.prevent_default()
            self.history_step(1)
            return
        # Everything else: Textual calls TextArea._on_key next (it walks the class tree).

    def history_step(self, step):
        if self.position is None:
            if step > 0:
                return
            self.draft = self.text
            self.position = len(self.entries)
        self.position += step
        if self.position < 0:
            self.position = 0
            return
        if self.position >= len(self.entries):
            self.position = None
            self.set_value(self.draft)
            return
        self.set_value(self.entries[self.position])
