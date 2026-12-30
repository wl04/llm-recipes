"""Keyed inventory with a non-actionable cursor position after selection loss."""

import re
from dataclasses import dataclass

from rich.text import Text
from textual.message import Message
from textual.strip import Strip
from textual.widgets import DataTable

from llm_recipes.application.contracts import Row, Snapshot, Workspace

_CONTROLS = re.compile(r"\x1b\[[0-?]*[ -/]*[@-~]|[\x00-\x1f\x7f-\x9f\u202a-\u202e\u2066-\u2069]")
_RUNTIME_FAMILY_LABELS = {"radiance": "Radiance", "strata": "Strata", "tabbyapi": "TabbyAPI"}


def plain(value: object) -> str:
    return _CONTROLS.sub(" ", str(value))


def runtime_family_label(value: str) -> str:
    return plain(_RUNTIME_FAMILY_LABELS.get(value, value))


def details(row: Row) -> str:
    return "\n".join(
        (
            plain(row.label),
            plain(row.state),
            plain(row.summary),
            *(f"{plain(key)}: {plain(value)}" for key, value in row.details),
            f"Key: {plain(row.key)}",
            f"Revision: {plain(row.revision)}",
        )
    )


@dataclass(frozen=True, slots=True)
class Target:
    store: str
    key: str
    revision: str


class InventoryTable(DataTable[Text]):
    class Reflowed(Message):
        """The profile decision and row state need the new pane geometry."""

    class Activated(Message):
        def __init__(self, table: InventoryTable, target: Target | None) -> None:
            super().__init__()
            self.table = table
            self.target = target

    def __init__(self, scope: Workspace, *, subject: str = "") -> None:
        super().__init__(id=f"{subject or scope}-table", cursor_type="row")
        self.scope = scope
        self.subject = subject or scope.value
        self.snapshot: Snapshot | None = None
        self.filter_text = ""
        self.loading = True
        self.missing: Target | None = None
        self.visible_rows: tuple[Row | None, ...] = ()
        self.column_sizes: tuple[int, ...] = ()
        self._roomy = False
        self._row_height = 1

    @property
    def selected(self) -> Row | None:
        if self.snapshot and (self.snapshot.problem or not self.snapshot.fresh):
            return None
        return (
            self.visible_rows[self.cursor_row] if self.cursor_row < len(self.visible_rows) else None
        )

    @property
    def target(self) -> Target | None:
        row = self.selected
        if row and self.snapshot:
            return Target(self.snapshot.store, row.key, row.revision)
        return self.missing

    @property
    def reason(self) -> str:
        snapshot = self.snapshot
        if self.loading or not snapshot:
            return "Refreshing inventory"
        if snapshot.problem:
            reason = f"Inspection unavailable: {snapshot.problem}"
            return f"Unverified. {reason}" if self.visible_rows else reason
        if not snapshot.fresh:
            return "Stale inspection. Refresh to check availability."
        if self.selected:
            return ""
        if self.filter_text and not any(self.visible_rows):
            return "No matches. Clear the filter to see all rows."
        if self.missing and snapshot.rows:
            return "Selection unavailable. Select a row."
        if self.scope == Workspace.JOBS:
            return "No jobs. Active and recent jobs appear here."
        return f"No {self.subject}"

    def observe(self, snapshot: Snapshot) -> None:
        previous = self.target
        self.snapshot = snapshot
        self.loading = False
        self.show_cursor = not snapshot.problem and snapshot.fresh
        if not self.show_cursor:
            # Keep only last-known identities. Never bind them to the failed read's store.
            self.missing = previous
            unverified = tuple(
                Row(row.key, row.revision, row.label, "Not verified") if row else None
                for row in self.visible_rows
            )
            self.populate(unverified, self.cursor_row)
            return
        needle = self.filter_text.casefold()
        rows = tuple(
            row
            for row in snapshot.rows
            if needle in plain(f"{row.label} {row.state} {row.summary}").casefold()
        )
        index = 0
        self.missing = None
        if previous:
            match = next(
                (
                    i
                    for i, row in enumerate(rows)
                    if previous.store == snapshot.store and previous.key == row.key
                ),
                None,
            )
            if match is None:
                self.missing = previous
            else:
                index = match
        visible = (None, *rows) if self.missing and rows else rows
        self.populate(visible, index)

    @property
    def empty_models(self) -> bool:
        snapshot = self.snapshot
        return bool(
            self.scope == Workspace.MODELS
            and not self.loading
            and not self.filter_text
            and self.missing is None
            and snapshot
            and snapshot.scope == self.scope
            and snapshot.store
            and snapshot.fresh
            and not snapshot.problem
            and not snapshot.blockers
            and not snapshot.rows
        )

    def action_select_cursor(self) -> None:
        if self.show_cursor and self.selected and (target := self.target):
            self.post_message(self.Activated(self, target))
        elif self.empty_models:
            self.post_message(self.Activated(self, None))

    def render_line(self, y: int) -> Strip:
        if self._row_height == 2 and y % 2:
            return Strip.blank(self.size.width, self.rich_style)
        return super().render_line(y)

    def set_roomy(self, roomy: bool) -> None:
        if self._roomy != roomy:
            self._roomy = roomy
            self.reflow_rows()

    def on_resize(self) -> None:
        if self.size.width:
            self.reflow_rows()

    def reflow_rows(self) -> None:
        with self.prevent(DataTable.RowHighlighted):
            self.populate(self.visible_rows, self.cursor_row)
        if self.scope == Workspace.PROFILES:
            self.post_message(self.Reflowed())

    def populate(self, rows: tuple[Row | None, ...], index: int) -> None:
        # A stable gutter prevents a growing inventory from hiding the final column.
        width = self.scrollable_content_region.width
        sizes: tuple[int, ...]
        if self.subject == self.scope:
            available = max(2, width - 4)
            state = min(32, available // 2)
            sizes = (available - state, state)
        else:
            extra = 16 if width >= 116 else 0
            available = max(3, width - 6 - extra)
            name, state = available // 3, available // 4
            sizes = (name, state, available - name - state) + ((extra - 2,) if extra else ())
        labels = (self.subject.title(), "State", "Summary", "Revision")[: len(sizes)]
        columns_changed = sizes != self.column_sizes
        keys_changed = tuple(row and row.key for row in rows) != tuple(
            row and row.key for row in self.visible_rows
        )
        # Keep one keyboard target per item and never scroll to make room for gaps.
        fits = 2 * len(rows) - 1 <= self.scrollable_content_region.height
        height = 2 if self._roomy and fits else 1
        height_changed = height != self._row_height
        self._row_height = height
        rebuild = columns_changed or keys_changed or height_changed
        scroll = self.scroll_y
        if rebuild:
            self.clear(columns=columns_changed)
        if columns_changed:
            self.column_sizes = sizes
            for label, size in zip(labels, sizes, strict=True):
                self.add_column(label, key=label, width=size)
        framed = self.id in {"profiles-table", "runtimes-table"}
        for position, row in enumerate(rows):
            values = (
                (row.label, row.state, row.summary, row.revision)
                if row
                else ("Select a row", "Unavailable", "Previous selection unavailable", "")
            )
            if framed:
                row_label = values[0]
                if self.scope == Workspace.RUNTIMES and row:
                    row_label = runtime_family_label(row_label)
                values = (f" {row_label}", *values[1:])
            cells = tuple(
                Text(
                    plain(value),
                    no_wrap=True,
                    overflow="ellipsis",
                    justify="right" if framed and label == "State" else "left",
                )
                for label, value in zip(labels, values[: len(labels)], strict=True)
            )
            if rebuild:
                row_height = height if position + 1 < len(rows) else 1
                self.add_row(*cells, key=row.key if row else None, height=row_height)
            elif row and row != self.visible_rows[position]:
                for label, cell in zip(labels, cells, strict=True):
                    self.update_cell(row.key, label, cell)
        self.visible_rows = rows
        if rows and rebuild:
            self.move_cursor(
                row=index, scroll=height_changed or (index != self.cursor_row and keys_changed)
            )
            if not keys_changed and not height_changed:
                self.scroll_to(y=scroll, animate=False)
