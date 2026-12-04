"""Keep a measured place for each transcript row and mount only nearby rows."""

from bisect import bisect_right
from collections.abc import Callable
from dataclasses import dataclass
from fractions import Fraction

from textual.geometry import NULL_OFFSET, NULL_SPACING, Region, Size, Spacing
from textual.layout import DockArrangeResult, WidgetPlacement
from textual.widget import Widget


@dataclass(eq=False, slots=True)
class Row:
    """A row's identity and height survive the widget that draws it."""

    make: Callable[[], Widget] | None = None
    estimate: Callable[[int], int] | None = None
    top: int = 1
    widget: Widget | None = None
    width: int = -1
    height: int = 0
    invalid: bool = False
    nested: "Rows | None" = None
    data: object = None
    tight_first: bool = False
    hidden: bool = False
    join_previous: str = ""
    busy: bool = False
    resident: bool = False

    def size_at(self, width):
        if self.width == width and not self.invalid:
            return self.height
        self.height = self.estimate(width) if self.estimate else self.height or 1
        self.width, self.invalid = width, False
        return self.height


class Rows:
    def __init__(self, *, first_tight=False):
        self.entries = []
        self.mounted = {}
        self.positions = {}
        self.visible = []
        self.ends = []
        self.height = 0
        self.first_tight = first_tight

    def register(self, rows, before=None, after=None):
        at = len(self.entries)
        if before is not None:
            at = self.entries.index(before)
        elif after is not None:
            at = self.entries.index(after) + 1
        self.entries[at:at] = rows
        for row in rows:
            if row.widget is not None:
                self.mounted[row.widget] = row

    def forget(self, widget):
        row = self.mounted.pop(widget, None)
        if row is not None:
            self.entries.remove(row)
            row.widget = None

    def measure(self, column, size):
        return self._layout(size, column)

    def estimate(self, width):
        self._layout(Size(width, 0), None)
        return self.height

    def _layout(self, size, column):
        for widget in list(self.mounted):
            if column is not None and (widget._pruning or widget.parent is not column):
                self.forget(widget)
        placements = []
        positions = {}
        visible = []
        ends = []
        y, bottom_margin = 0, 0
        previous_kind = ""
        viewport = column.app.size if column is not None else size
        # Transcript rows have intrinsic or fixed heights. Use the same containing
        # height when measuring a reply and when arranging its children.
        container = Size(size.width, viewport.height)
        resolved_width, resolved_height = Fraction(size.width), Fraction(viewport.height)
        for row in self.entries:
            widget = row.widget
            if row.hidden or (widget is not None and not widget.display):
                continue
            if widget is not None and widget._is_mounted and column is not None:
                width, height, margin = widget._get_box_model(
                    container, viewport, resolved_width, resolved_height
                )
                width, height = int(width), int(height)
                top = margin.top
                row.width, row.height, row.invalid = size.width, height, False
            else:
                width, height, top = size.width, row.size_at(size.width), row.top
                margin = NULL_SPACING
            if (not visible and self.first_tight and row.tight_first) or (
                    row.join_previous and row.join_previous == previous_kind):
                top = 0
            previous_kind = row.join_previous
            y += max(top, bottom_margin)
            positions[row] = y
            if widget is not None:
                region = Region(margin.left, y, width, height)
                placements.append(WidgetPlacement(region, NULL_OFFSET, NULL_SPACING, widget, 0, False, False))
            y += height
            bottom_margin = margin.bottom
            visible.append(row)
            ends.append(y)
        self.positions, self.visible, self.ends = positions, visible, ends
        self.height = y + bottom_margin
        return placements

    def at(self, y):
        i = bisect_right(self.ends, y)
        return self.visible[i] if i < len(self.visible) else None

    def near(self, start, end):
        for index in range(bisect_right(self.ends, start), len(self.visible)):
            row = self.visible[index]
            if self.positions[row] >= end:
                break
            yield row

    def ready(self, start, end):
        for row in self.near(start, end):
            widget = row.widget
            if widget is None or not widget._is_mounted or not getattr(widget, "ready_to_draw", True):
                return False
            nested = getattr(widget, "rows", row.nested)
            top = self.positions[row]
            if nested is not None:
                if not nested.ready(start - top, end - top):
                    return False
            elif (ready_in := getattr(widget, "ready_in", None)) is not None:
                if not ready_in(start - top, end - top):
                    return False
        return True

    def reset_mounts(self):
        """A reply block is leaving the DOM. Its children will leave with it."""
        for row in self.mounted.values():
            row.widget = None
        self.mounted.clear()


class WindowColumn:
    """Shared layout for the scroll view and for the rows within a reply block."""

    def __init__(self, *args, rows=None, **kwargs):
        self.rows = rows if rows is not None else Rows()
        super().__init__(*args, **kwargs)

    def mount(self, *widgets, before=None, after=None):
        """Register ordinary widgets that other UI code can still update in place."""
        before_row = self.rows.mounted.get(before)
        after_row = self.rows.mounted.get(after)
        result = super().mount(*widgets, before=before, after=after)
        registered = [Row(widget=w, tight_first=getattr(w, "tight_first", False),
                          join_previous=getattr(w, "join_previous", ""))
                      for w in widgets if w.parent is self]
        self.rows.register(registered, before=before_row, after=after_row)
        return result

    def move_child(self, child, *, before=None, after=None):
        result = super().move_child(child, before=before, after=after)
        row = self.rows.mounted[child]
        target = self.rows.mounted[before or after]
        if row is not target:
            self.rows.entries.remove(row)
            self.rows.register([row], before=target if before is not None else None,
                               after=target if after is not None else None)
        return result

    def archive(self, widget, record):
        row = self.rows.mounted.get(widget)
        if row is None or record.make is None:
            return
        row.make = record.make
        row.estimate = record.estimate
        row.top = record.top
        row.nested = record.nested
        row.data = record.data
        row.tight_first = record.tight_first
        row.resident = record.resident
        self.refresh(layout=True)
        return row

    def move_to_end(self, row):
        if row.widget is not None and self.children and self.children[-1] is not row.widget:
            super().move_child(row.widget, after=self.children[-1])
        self.rows.entries.remove(row)
        self.rows.entries.append(row)
        self.refresh(layout=True)

    def remove_row(self, row):
        if row.widget is not None:
            self.discard(row.widget)
        else:
            self.rows.entries.remove(row)
            self.refresh(layout=True)

    def discard(self, widget):
        self.rows.forget(widget)
        return widget.remove()

    def append_rows(self, rows):
        self.rows.register(rows)
        self.refresh(layout=True)

    def insert_row(self, row, before=None, *, draw=False):
        self.rows.register([row], before=self.rows.mounted.get(before))
        mounted = None
        if draw:
            row.widget = row.make()
            self.rows.mounted[row.widget] = row
            mounted = super().mount(row.widget, before=before)
        self.refresh(layout=True)
        return mounted

    def arrange(self, size, optimal=False):
        placements = self.rows.measure(self, size)
        result = DockArrangeResult(placements, set(self.rows.mounted), NULL_SPACING)
        # A gap contributes to the scrollbar even when no widget is there.
        result.spatial_map.total_region = Region(0, 0, size.width, self.rows.height)
        return result

    def show_rows(self, want, protected):
        """Update the widget window in document order."""
        removed = False
        mounted = []
        for widget, row in list(self.rows.mounted.items()):
            if (row.make is not None and row not in want and widget not in protected
                    and not row.busy and not row.resident):
                self.rows.mounted.pop(widget)
                row.widget = None
                widget.remove()
                removed = True
                if row.nested is not None:
                    row.nested.reset_mounts()
        new = want.difference(self.rows.mounted.values())
        if new:
            before = None
            batch = []
            for row in reversed(self.rows.entries):
                if row in new:
                    widget = row.make()
                    row.widget = widget
                    self.rows.mounted[widget] = row
                    batch.append(widget)
                elif row.widget is not None:
                    if batch:
                        mounted.append(super().mount(*reversed(batch), before=before))
                        batch.clear()
                    before = row.widget
            if batch:
                mounted.append(super().mount(*reversed(batch), before=before))
        if new or removed:
            self.refresh(layout=True)
        return mounted
