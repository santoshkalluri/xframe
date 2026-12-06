"""Keep transcript selection in document order, independent of painted rows."""

from textual import errors, events
from textual.screen import Screen
from textual.selection import SELECT_ALL, SelectEnd, Selection

from ui.items import Transcript, TranscriptScrollBar


def owning_transcript(widget):
    return next((parent for parent in widget.ancestors_with_self
                 if isinstance(parent, Transcript)), None)


def document_positions(widgets):
    """Order by child position, even when a widget has no compositor region."""
    siblings = {}
    positions = {}
    for widget in widgets:
        path = []
        child = widget
        while (parent := child.parent) is not None:
            if parent not in siblings:
                siblings[parent] = {w: i for i, w in enumerate(parent.children)}
            path.append(siblings[parent].get(child, 0))
            child = parent
        positions[widget] = tuple(reversed(path))
    return positions


class TranscriptScreen(Screen):
    def __init__(self, **kwargs):
        super().__init__(**kwargs)
        self.selected_raw = {}

    def keep_selected_raw(self, raw, markdown):
        state = self._select_state
        if self._selecting and state is not None and (
                raw in (state.start.content_widget or state.start.container).ancestors_with_self
                or any(raw in widget.ancestors for widget in self.selections)):
            # The final Markdown can prepare while the user still owns offsets
            # in the plain-text widgets.
            markdown.display = False
            self.selected_raw[raw] = markdown
            return True
        return False

    def finish_selection_copy(self):
        for raw, markdown in self.selected_raw.items():
            if markdown.is_attached:
                markdown.display = True
            if raw.is_attached:
                raw.display = False
                raw.remove()
        self.selected_raw.clear()

    def clear_selection(self):
        super().clear_selection()
        self.finish_selection_copy()

    def _screen_resized(self, size):
        # The terminal can retain cells that moved during the resize. Paint the
        # entire new screen, including blank rows and the space beyond old edges.
        if self.stack_updates and self.is_attached:
            self._compositor._dirty_regions.add(size.region)
        super()._screen_resized(size)

    def _forward_event(self, event):
        if (isinstance(event, events.MouseDown) and event.button == 1
                and not event.is_forwarded and self.app.mouse_captured is None):
            try:
                widget, _ = self.get_widget_at(event.x, event.y)
            except errors.NoWidget:
                pass
            else:
                if isinstance(widget, TranscriptScrollBar):
                    style = self.get_style_at(event.screen_x, event.screen_y)
                    if style.meta.get("@mouse.down") == "grab":
                        # MouseDown on the scrollbar is normally queued to
                        # the widget. Capture now so the next move, even one
                        # already queued at the app, still reaches the thumb.
                        self.app.capture_mouse(widget)
        super()._forward_event(event)

    def recover_transcript_selection(self, error, previous=()):
        if not any(owning_transcript(widget) for widget in (*self.selections, *previous)):
            state = self._select_state
            if state is None or owning_transcript(state.start.container) is None:
                return False
        self.log.warning(f"Reset transcript selection after {error!r}")
        self.clear_selection()
        self.refresh()
        return True

    def _compositor_refresh(self):
        try:
            super()._compositor_refresh()
        except Exception as error:
            if not self.recover_transcript_selection(error):
                raise

    def get_widget_and_offset_at(self, x, y):
        try:
            return super().get_widget_and_offset_at(x, y)
        except Exception as error:
            if not self.recover_transcript_selection(error):
                raise
            return None, None

    def get_style_at(self, x, y):
        try:
            return super().get_style_at(x, y)
        except Exception as error:
            if not self.recover_transcript_selection(error):
                raise
            return super().get_style_at(x, y)

    def _watch__select_state(self, state):
        try:
            self.update_transcript_selection(state)
        except Exception as error:
            if not self.recover_transcript_selection(error):
                raise

    async def _watch_selections(self, old, current):
        try:
            await super()._watch_selections(old, current)
        except Exception as error:
            if not self.recover_transcript_selection(error, old):
                raise

    def update_transcript_selection(self, state):
        if state is not None and state.end is not None and state.is_attached_to_dom():
            start = state.start.content_widget
            end = state.end.content_widget
            transcript = owning_transcript(state.start.container)
            if transcript is not None and start is not None and start.allow_select:
                area = transcript.scrollable_content_region
                past_end = state.screen_offset.y >= area.bottom
                past_start = state.screen_offset.y < area.y
                if past_start or past_end:
                    self._selecting = True
                    self.select_rows(transcript, state, start, None, past_start)
                    transcript.request_window()
                    return
                if end is None or not end.allow_select:
                    state = self.resolve_gap(transcript, state)
                    end = state.end.content_widget
                if end is not None and owning_transcript(end) is transcript and (
                        start is not end or state.end.content_offset is None):
                    self._selecting = True
                    self.select_rows(transcript, state, start, end)
                    return
        super()._watch__select_state(state)

    @staticmethod
    def selectable_rows(transcript):
        return (widget for widget in transcript.walk_children()
                if widget.allow_select and not widget.is_container
                and not widget._pruning and widget.visible
                and all(parent.display for parent in widget.ancestors_with_self))

    def resolve_gap(self, transcript, state):
        # A blank cell still ends the drag at a particular row. Resolve it
        # against the current paint once, so a wheel move can't turn the same
        # gap into a different endpoint.
        pointer = state.screen_offset
        backwards = pointer.transpose < state.start.pointer_start_offset.transpose
        end = state.end.container
        if end.is_container or not end.allow_select:
            candidates = ((widget, region) for widget in self.selectable_rows(transcript)
                          if (region := widget.content_region))
            if backwards:
                end, _ = min(((widget, region) for widget, region in candidates
                              if region.bottom > pointer.y),
                             key=lambda item: (item[1].y, item[1].x), default=(None, None))
            else:
                end, _ = max(((widget, region) for widget, region in candidates
                              if region.y <= pointer.y),
                             key=lambda item: (item[1].y, item[1].x), default=(None, None))
        if end is not None and owning_transcript(end) is transcript:
            state = state.update_end(pointer, SelectEnd(end.parent, end, None))
            self.set_reactive(Screen._select_state, state)
        return state

    def select_rows(self, transcript, state, start, end, past_start=False):
        # The window mounts its children in transcript order. Offscreen rows
        # may have no coordinates even though their content can be copied.
        widgets = list(self.selectable_rows(transcript))
        positions = {widget: i for i, widget in enumerate(widgets)}
        if start not in positions or (end is not None and end not in positions):
            super()._watch__select_state(state)
            return
        first = positions[start]
        last = positions[end] if end is not None else (0 if past_start else len(widgets) - 1)
        lo, hi = sorted((first, last))
        chosen = dict.fromkeys(widgets[lo:hi + 1], SELECT_ALL)
        start_offset, end_offset = state.start.content_offset, state.end.content_offset
        backwards = (past_start or first > last or
                     (first == last and state.screen_offset.transpose
                      < state.start.pointer_start_offset.transpose))
        chosen[start] = Selection(None, start_offset) if backwards else Selection(start_offset, None)
        if end is not None and end is not start:
            chosen[end] = Selection(end_offset, None) if backwards else Selection(None, end_offset)
        self.selections = chosen

    def get_selected_text(self):
        if not self.selections:
            return None
        try:
            entries = [(widget, selection) for widget, selection in self.selections.items()
                       if widget.is_attached]
            transcript_entries = [entry for entry in entries if owning_transcript(entry[0]) is not None]
            if len(transcript_entries) > 1:
                positions = document_positions(widget for widget, _ in transcript_entries)
                ordered = iter(sorted(transcript_entries, key=lambda entry: positions[entry[0]]))
                entries = [next(ordered) if widget in positions else (widget, selection)
                           for widget, selection in entries]
            result = []
            for widget, selection in entries:
                if selected := widget.get_selection(selection):
                    result.extend(selected)
            return "".join(result).rstrip("\n")
        except Exception as error:
            if not self.recover_transcript_selection(error):
                raise
            return None
