"""Keep transcript selection in document order, independent of painted rows."""

from textual import errors, events
from textual.geometry import Offset
from textual.screen import Screen
from textual.selection import SELECT_ALL, SelectEnd, Selection

from ui.items import ReplyBlock, Transcript, TranscriptScrollBar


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
        self.edge_drag = None
        self.selection_repaints = set()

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
        self.edge_drag = None
        self.finish_selection_copy()

    def _screen_resized(self, size):
        # The terminal can retain cells that moved during the resize. Paint the
        # entire new screen, including blank rows and the space beyond old edges.
        if self.stack_updates and self.is_attached:
            self._compositor._dirty_regions.add(size.region)
            anchor = self.reading_place() if size.width != self._compositor.size.width else None
        else:
            anchor = None
        if anchor is None:
            super()._screen_resized(size)
            return
        transcript, widget, offset, screen_row = anchor
        with self.app.batch_update():
            # Keep the old text widget in the layout while it is rewrapped,
            # even if the old row number now points outside that widget.
            transcript.reflowing_anchor = True
            try:
                super()._screen_resized(size)
            finally:
                transcript.reflowing_anchor = False
            try:
                self.find_widget(widget)
            except errors.NoWidget:
                return
            line = self.line_at_offset(widget, offset)
            area = transcript.scrollable_content_region
            delta = widget.content_region.y + line - area.y - screen_row
            target = max(0, min(transcript.max_scroll_y, transcript.scroll_offset.y + delta))
            if target != round(transcript.scroll_y):
                transcript.rebase_scroll(target - round(transcript.scroll_y))
                # The coordinates now refer to the new wrap. Skip anchoring
                # to the previous layout again on this pass.
                transcript.paint_y = target
            super()._screen_resized(size)

    @staticmethod
    def line_offset(widget, line, *, from_end=False):
        strip = widget.render_line(line)
        for segment in reversed(list(strip)) if from_end else strip:
            if segment.style is not None and (offset := segment.style.meta.get("offset")) is not None:
                x, y = offset
                if y is not None:
                    return Offset(x + len(segment.text) if from_end else x, y)
        return None

    @classmethod
    def line_at_offset(cls, widget, target):
        found = 0
        for line in range(widget.content_size.height):
            offset = cls.line_offset(widget, line)
            if offset is not None:
                if offset.transpose > target.transpose:
                    break
                found = line
        return found

    def reading_place(self):
        for transcript in self.query(Transcript):
            if transcript.pinned or transcript.paint_y is None:
                continue
            area = transcript.scrollable_content_region
            candidates = []
            for widget, (_, clip) in self._compositor.visible_widgets.items():
                if not widget.allow_select or widget.is_container or owning_transcript(widget) is not transcript:
                    continue
                region = widget.content_region
                visible = region.intersection(clip).intersection(area)
                if visible:
                    candidates.append((visible.y, visible.x, region.y, widget))
            for y, x, top, widget in sorted(candidates, key=lambda item: item[:2]):
                offset = self.line_offset(widget, y - top)
                if offset is not None:
                    return transcript, widget, offset, y - area.y
        return None

    def _forward_event(self, event):
        state = self._select_state
        transcript = owning_transcript(state.start.container) if state and self._selecting else None
        if (transcript is not None and not event.is_forwarded
                and isinstance(event, (events.MouseMove, events.MouseUp))
                and event.offset not in self.region and self.region):
            # Hit testing needs a cell on the screen. Keep the original screen
            # coordinates so selection still knows which edge was crossed.
            x = min(max(event.x, self.region.x), self.region.right - 1)
            y = min(max(event.y, self.region.y), self.region.bottom - 1)
            event = event._apply_offset(x - event.x, y - event.y)
        edge_drag = transcript is not None and transcript is self.edge_drag and state.end is not None
        release_edge = edge_drag and isinstance(event, events.MouseUp)
        moving_off_edge = (edge_drag and isinstance(event, events.MouseMove)
                           and self._auto_select_scroll_timer is not None)
        if release_edge:
            if self._auto_select_scroll_timer is not None:
                transcript.stop_edge_scroll()
            self._stop_auto_scroll()
            self.refresh_drag_end(transcript, event.screen_offset)
        press = (isinstance(event, events.MouseDown) and event.button == 1
                 and not event.is_forwarded and self.app.mouse_captured is None)
        if press:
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
        if release_edge:
            # TextSelected is queued by Textual. Paint these same offsets
            # before the app can copy them.
            self.edge_drag = None
            self._compositor_refresh()
        elif moving_off_edge and self._auto_select_scroll_timer is None and self._selecting:
            transcript.stop_edge_scroll()
            self._compositor_refresh()
        if press and self.app.mouse_captured is None:
            self.edge_drag = None
            self.resolve_padding_start()

    def resolve_padding_start(self):
        state = self._select_state
        if state is None or state.end is not None:
            return
        start = state.start
        widget = start.content_widget or start.container
        if start.content_offset is not None and widget.allow_select and not widget.is_container:
            return
        block = next((node for node in widget.ancestors_with_self if isinstance(node, ReplyBlock)), None)
        if block is None:
            return
        x, y = state.screen_offset
        candidates = []
        for leaf, (_, clip) in self._compositor.visible_widgets.items():
            if leaf.is_container or not leaf.allow_select or block not in leaf.ancestors:
                continue
            region = leaf.content_region.intersection(clip)
            if region and region.y <= y < region.bottom and not region.x <= x < region.right:
                distance = max(region.x - x, x - region.right + 1)
                candidates.append((distance, x >= region.right, leaf))
        for _, from_end, leaf in sorted(candidates, key=lambda candidate: candidate[0]):
            offset = self.line_offset(leaf, y - leaf.content_region.y, from_end=from_end)
            if offset is not None:
                container = leaf.parent
                start = start._replace(
                    container=container, content_widget=leaf, content_offset=offset,
                    container_pointer_delta=state.screen_offset - container.region.offset,
                    container_initial_offset=container.region.offset,
                    container_initial_scroll_offset=container.scroll_offset,
                )
                self.set_reactive(Screen._select_state, state._replace(start=start))
                return

    def _start_auto_scroll(self, widget, direction, speed):
        if isinstance(widget, Transcript):
            self.edge_drag = widget
            if direction < 0 and widget.pinned:
                widget.initial_end = False
                widget.release_anchor()
        super()._start_auto_scroll(widget, direction, speed)

    def _check_auto_scroll(self, select_widget, mouse_coordinate, delta_y):
        state = self._select_state
        transcript = owning_transcript(state.start.container) if state else None
        if transcript is not None:
            area = transcript.scrollable_content_region
            x, y = mouse_coordinate
            if area and not area.y <= y < area.bottom:
                if transcript.region.y <= y < transcript.region.bottom:
                    # The blank bottom padding is still part of the chat.
                    self._stop_auto_scroll()
                    return
                select_widget = transcript
                mouse_coordinate = (min(max(x, area.x), area.right - 1),
                                    min(max(y, area.y), area.bottom - 1))
        super()._check_auto_scroll(select_widget, mouse_coordinate, delta_y)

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
            if self.edge_drag is not None and self._selecting and not self.app._exit:
                state = self._select_state
                if state is not None and state.end is not None:
                    self.refresh_drag_end(self.edge_drag, state.screen_offset)
            if self.selection_repaints:
                self._compositor.update_widgets(self.selection_repaints)
                self.selection_repaints.clear()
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

    def _watch_selections(self, old, current):
        try:
            # Invalidate the changed strips in this frame. Textual's default
            # asynchronous watcher can leave them painted with old offsets.
            for widget in old.keys() | current.keys():
                if old.get(widget) != current.get(widget):
                    widget.selection_updated(current.get(widget))
                    self.selection_repaints.add(widget)
        except Exception as error:
            if not self.recover_transcript_selection(error, old):
                raise

    def refresh_drag_end(self, transcript, pointer):
        # The edge timer moves the text under a stationary pointer. Resolve
        # its offset in the new geometry before that frame is painted.
        state = self._select_state
        if pointer in transcript.scrollable_content_region:
            widget, offset = self.get_widget_and_offset_at(*pointer)
            if widget is None:
                return
            end = (SelectEnd(widget.parent, widget, offset) if offset is not None
                   else SelectEnd(widget, None, None))
        else:
            end = SelectEnd(transcript, None, None)
        self._select_state = state.update_end(pointer, end)

    def update_transcript_selection(self, state):
        if state is not None and state.end is not None and state.is_attached_to_dom():
            start = state.start.content_widget
            end = state.end.content_widget
            transcript = owning_transcript(state.start.container)
            if transcript is not None and start is not None and start.allow_select:
                area = transcript.scrollable_content_region
                if (end is None or not end.allow_select or owning_transcript(end) is not transcript
                        or not area.y <= state.screen_offset.y < area.bottom):
                    state = self.resolve_gap(transcript, state)
                    if state is None:
                        return
                    end = state.end.content_widget
                    if end is start:
                        first, last = state.start.content_offset, state.end.content_offset
                        if last.transpose < first.transpose:
                            first, last = last, first + (1, 0)
                        self.selections = {start: Selection(first, last)}
                        return
                if start is not end or state.end.content_offset is None:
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
        # A gap ends at a painted row. A widget can extend much further
        # than the part of it that the viewport shows.
        pointer = state.screen_offset
        area = transcript.scrollable_content_region
        backwards = (pointer.y < area.y or
                     (pointer.y < area.bottom and pointer.transpose
                      < state.start.pointer_start_offset.transpose))
        candidates = []
        for widget in self.selectable_rows(transcript):
            if (geometry := self._compositor.visible_widgets.get(widget)) is None:
                continue
            _, clip = geometry
            region = widget.content_region.intersection(clip).intersection(area)
            if not region:
                continue
            if backwards:
                y = max(region.y, pointer.y)
                if y < region.bottom:
                    candidates.append((Offset(region.x, y), widget))
            else:
                y = min(region.bottom - 1, pointer.y)
                if y >= region.y:
                    candidates.append((Offset(region.right - 1, y), widget))
        candidates.sort(key=lambda item: item[0].transpose, reverse=not backwards)
        for cell, end in candidates:
            offset = self.line_offset(end, cell.y - end.content_region.y, from_end=not backwards)
            if offset is not None:
                state = state.update_end(pointer, SelectEnd(end.parent, end, offset))
                self.set_reactive(Screen._select_state, state)
                return state
        return None

    def select_rows(self, transcript, state, start, end):
        # The window mounts its children in transcript order. Offscreen rows
        # may have no coordinates even though their content can be copied.
        widgets = list(self.selectable_rows(transcript))
        positions = {widget: i for i, widget in enumerate(widgets)}
        if start not in positions or end not in positions:
            super()._watch__select_state(state)
            return
        first = positions[start]
        last = positions[end]
        lo, hi = sorted((first, last))
        chosen = dict.fromkeys(widgets[lo:hi + 1], SELECT_ALL)
        start_offset, end_offset = state.start.content_offset, state.end.content_offset
        backwards = first > last
        chosen[start] = Selection(None, start_offset) if backwards else Selection(start_offset, None)
        if end is not start:
            chosen[end] = Selection(end_offset, None) if backwards else Selection(None, end_offset)
        self.selections = chosen

    async def complete_selection(self):
        """Fill gaps between the endpoints before copying a transcript drag."""
        state = self._select_state
        if state is None or state.end is None or state.is_single_content_widget:
            return True
        start, end = state.start.content_widget, state.end.content_widget
        transcript = owning_transcript(start) if start is not None else None
        if transcript is None or end is None or owning_transcript(end) is not transcript:
            return True
        span = transcript.selection_span(start, end)
        if span is None:
            return False
        if not transcript.rows.ready(*span):
            await transcript.fill_selection(start, end, span, {*self.selections, start, end})
            if self._select_state is not state:
                return False
            self.select_rows(transcript, state, start, end)
            span = transcript.selection_span(start, end)
        return span is not None and transcript.rows.ready(*span)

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
