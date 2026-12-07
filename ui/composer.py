"""The input at the bottom: multi-line, with history.

Enter sends. Ctrl+J or Alt+Enter inserts a newline (so does a trailing
backslash before Enter). Up on the first line and Down on the last line walk
the input history. Keys the app needs first (palette and picker navigation)
are offered to the app before the text area sees them.

A large paste (more than LARGE_CHARS characters or LARGE_LINES lines) is held as one
piece: the input shows "[pasted text #1: 30,000 lines, 1.5 MB]", `text` gives the whole
of it (what is sent), and Backspace or Delete next to the piece removes all of it.
"""

import time

from textual import events
from textual.document._document import Selection
from textual.document._edit import Edit
from textual.document._wrapped_document import WrappedDocument
from textual.widgets import TextArea

LARGE_CHARS = 2000
LARGE_LINES = 30


def size_words(text):
    # As a person counts: a newline at the very end does not start another line.
    lines = text.count("\n") + (0 if text.endswith("\n") else 1) if text else 0
    size = len(text.encode("utf-8", "surrogateescape"))
    amount = (f"{size / (1 << 20):.1f} MB" if size >= 1 << 20 else f"{size / 1024:.0f} KB" if size >= 1024
              else f"{size} bytes")
    return f"{lines:,} line{'s' if lines != 1 else ''}, {amount}"


def is_large(text):
    return len(text) > LARGE_CHARS or text.count("\n") >= LARGE_LINES

NEWLINE_KEYS = ("ctrl+j", "newline", "alt+enter", "shift+enter", "ctrl+enter")


class PasteEdit(Edit):
    """Move the stored paste spans with the text, including on undo and redo."""

    def __init__(self, text, start, end, maintain_selection_offset, paste=None):
        super().__init__(text, start, end, maintain_selection_offset)
        self.paste = paste

    def do(self, text_area, record_selection=True):
        index = text_area.document.get_index_from_location
        start, old_end = index(self.top), index(self.bottom)
        self.previous_pastes = text_area.pastes
        result = super().do(text_area, record_selection)
        new_end = index(result.end_location)
        delta = new_end - old_end
        text_area.pastes = {
            (left, right) if right <= start else (left + delta, right + delta): content
            for (left, right), content in self.previous_pastes.items() if right <= start or left >= old_end
        }
        if self.paste is not None:
            text_area.pastes[start, new_end] = self.paste
        return result

    def undo(self, text_area):
        text_area.pastes = self.previous_pastes
        return super().undo(text_area)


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
    Composer .text-area--placeholder { color: $xf-quiet-color; text-style: $xf-quiet-style; }
    Composer .text-area--selection { text-style: reverse; background: ansi_default; }
    """

    def __init__(self, **kwargs):
        self.revision = 0
        self.pastes = {}          # document spans of the labels -> their original text
        self.paste_number = 0
        super().__init__(compact=True, highlight_cursor_line=False, soft_wrap=True,
                         show_line_numbers=False, tab_behavior="focus", **kwargs)
        self.entries = []
        self.position = None      # index into entries while browsing history
        self.draft = ""

    def post_message(self, message):
        # Record edits before the queued Changed event can arrive after a Tab key.
        if isinstance(message, self.Changed):
            self.revision += 1
        return super().post_message(message)

    def get_content_height(self, container, viewport, width):
        if self.soft_wrap and width != self.content_size.width:
            # Layout asks for the height at the proposed width, before the
            # editor has been resized and its scrollable document rewrapped.
            wrap_width = max(0, width - self.gutter_width - 1)
            return WrappedDocument(self.document, wrap_width, self.indent_width).height
        return super().get_content_height(container, viewport, width)

    def _size_updated(self, size, virtual_size, container_size, layout=True):
        changed = size != self._size
        resized = super()._size_updated(size, virtual_size, container_size, layout)
        if changed:
            # The compositor paints the new layout before it dispatches Resize
            # to the widgets. Rewrap and restore the scroll position here.
            self._rewrap_and_refresh_virtual_size()
            self.scroll_cursor_visible()
        if self.has_focus:
            self.app.cursor_position = self.cursor_screen_offset
        return resized

    def edit(self, edit):
        if self.pastes and not isinstance(edit, PasteEdit):
            start = self.paste_boundary(edit.top, left=edit.top != edit.bottom)
            end = self.paste_boundary(edit.bottom, left=False)
            edit = PasteEdit(edit.text, start, end, edit.maintain_selection_offset)
        old_height = self.virtual_size.height
        result = super().edit(edit)
        if self.has_focus and self.virtual_size.height != old_height:
            # TextArea first moves the cursor and then updates the scroll
            # limits. A burst of typing can move across several rows at once.
            self.scroll_cursor_visible()
            self.app.cursor_position = self.cursor_screen_offset
        return result

    def paste_boundary(self, location, *, left):
        if self.pastes:
            index = self.document.get_index_from_location(location)
            for start, end in self.pastes:
                if start < index < end:
                    return self.document.get_location_from_index(start if left else end)
        return location

    def _validate_selection(self, selection):
        start, end = super()._validate_selection(selection)
        if not self.pastes:
            return Selection(start, end)
        if start == end:
            position = self.paste_boundary(end, left=end < self.selection.end)
            return Selection.cursor(position)
        return Selection(self.paste_boundary(start, left=start < end),
                         self.paste_boundary(end, left=end < start))

    # -- a recognised slash command shows in its own colour while typed ------------------------
    def _set_theme(self, theme):
        super()._set_theme(theme)
        from ui.theme import ACCENT_BOLD
        # Our own copy of the styles (the built-in theme's dict is shared): one more, for the command.
        self._theme.syntax_styles = {**self._theme.syntax_styles, "xf-command": ACCENT_BOLD}

    def command_word(self):
        """The first word when it is one of xframe's own commands (/tasks, /model, /claude…):
        an unknown /word, //text and an answer to a question stay plain."""
        line = self.document.get_line(0) if self.document.line_count else ""
        if not line.startswith("/") or line.startswith("//"):
            return ""
        word = line.split(None, 1)[0] if line.strip() else ""
        check = getattr(self.app, "is_own_command", None)
        return word if check is not None and check(word) else ""

    def _build_highlight_map(self):
        super()._build_highlight_map()
        word = self.command_word()
        if word:
            self._highlights[0].append((0, len(word.encode()), "xf-command"))

    def get_selection(self, selection):
        """A mouse selection over the chat that runs into the input does not copy the input."""
        return None

    @property
    def text(self):
        """The whole message: every held paste in full."""
        return self.snapshot_text((self.document.text, self.pastes, self.paste_number))

    @staticmethod
    def snapshot_text(draft):
        shown, pastes, _ = draft
        if not pastes:
            return shown
        pieces = []
        previous = 0
        for start, end in sorted(pastes):
            pieces.extend((shown[previous:start], pastes[start, end]))
            previous = end
        pieces.append(shown[previous:])
        return "".join(pieces)

    @text.setter
    def text(self, value):
        self.set_value(value)

    def paste_label(self, text):
        self.paste_number += 1
        return f"[pasted text #{self.paste_number}: {size_words(text)}]"

    def set_history(self, entries):
        self.entries = list(entries)
        self.position = None

    def remember(self, text):
        if text and (not self.entries or self.entries[-1] != text):
            self.entries.append(text)
        self.position = None

    def snapshot(self):
        """Keep the visible draft and its held pastes while a form uses the input."""
        return self.document.text, dict(self.pastes), self.paste_number

    def restore(self, draft):
        shown, pastes, self.paste_number = draft
        self.pastes = {}
        self.load_text(shown)
        self.pastes = dict(pastes)
        last = self.document.line_count - 1
        self.move_cursor((last, len(self.document.get_line(last))))

    def set_value(self, text):
        """Replace the input. A large text (a message given back, one from history) is held
        as one piece again rather than filling the screen."""
        self.pastes = {}
        self.paste_number = 0
        if is_large(text):
            shown = self.paste_label(text)
            self.load_text(shown)
            self.pastes[0, len(shown)] = text
        else:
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
        await self.app.wait_input_action(typing=True)
        self.app.disarm_exit()
        self.app.finish_intro()
        self.app.end_switch_mode()
        event.prevent_default()
        event.stop()
        if self.read_only:
            return
        text = clean(event.text.replace(PLACEHOLDER, "\x1b"), tab=None)
        if is_large(text):
            result = self.edit(PasteEdit(self.paste_label(text), *self.selection, False, text))
        else:
            result = self._replace_via_keyboard(text, *self.selection)
        if result is not None:
            self.move_cursor(result.end_location)
        self.app.refresh_status()                # the key hints follow the new input now
        self.app.update_placeholder()

    async def _on_key(self, event):
        key = event.key
        await self.app.wait_input_action(typing=event.is_printable)
        if key not in ("ctrl+c", "ctrl+d"):
            self.app.disarm_exit()
        # A key can arrive before the app sees the editor's Changed event.
        if not event.is_printable:
            self.app.follow_input()
        if await self.app._check_bindings(key, priority=True) or self.app.composer_key(event):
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
            self.app.submit_composer()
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
        # Textual inserts printable keys here but dispatches bindings after they bubble
        # to the app. Run editing bindings here too, before the next key can insert text.
        if not event.is_printable and await self.app._check_bindings(key):
            event.stop()
            event.prevent_default()
        elif event.is_printable:
            self.collect_typing(event)
        # Printable keys are handled next by TextArea._on_key.

    def collect_typing(self, event):
        """Give TextArea one edit for already queued plain text in a draft."""
        app = self.app
        if (app.chooser.is_open or app.ask or app.dictation is not None
                or time.monotonic() - getattr(app, "swallow_spaces_at", -1e9) < .3
                or self.document.get_line(0).startswith("/") or event.character == "/"):
            return
        text = [event.character]
        while ((key := self._peek_message()) is not None and isinstance(key, events.Key)
               and key.is_printable and key.character != "/" and key.is_forwarded):
            # _peek_message moved this key from the queue to the pending slot.
            self._pending_message = None
            text.append(key.character)
        if len(text) > 1:
            event.character = "".join(text)

    def recall_history_position(self, text):
        """Continue browsing from the draft that was just recalled with Up."""
        for position in range(len(self.entries) - 1, -1, -1):
            if self.entries[position] == text:
                self.position = position
                self.draft = ""
                return True
        return False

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
