"""Choose one cleanup category and hand the exact selection to an explicit review."""

from functools import partial

from rich.text import Text
from textual.app import ComposeResult
from textual.containers import Vertical, VerticalScroll
from textual.widgets import OptionList, Select, SelectionList, Static
from textual.widgets.selection_list import Selection

from llm_recipes.application.contracts import Row, Snapshot
from llm_recipes.application.removal import (
    FORGET,
    HISTORY,
    INSTALLATION,
    MAX_ITEMS,
    STORAGE,
    Inventory,
    request,
)
from llm_recipes.tui.components.inventory import Target, plain
from llm_recipes.tui.navigation.registry import Action
from llm_recipes.tui.observations.inspection import Inspection, bindings
from llm_recipes.tui.observations.reads import Reads
from llm_recipes.tui.reviews.view import ReviewScreen
from llm_recipes.tui.workspaces.instances.review import open_review
from llm_recipes.tui.workspaces.jobs.commands import JobCommands

from .selection import candidates, guard

LABELS = {
    HISTORY: "Clear completed job records / keep resources and receipts",
    FORGET: "Forget resource metadata / keep external files",
    STORAGE: "Remove managed storage",
    INSTALLATION: "Remove runtime installation",
}


class Manage(Inspection[tuple[Row, ...]]):
    BINDINGS = bindings("manage")
    AUTO_FOCUS = "#manage-mode"
    DEFAULT_CSS = """
    Manage SelectionList { background: $surface; }
    Manage SelectionList:focus > .option-list--option-highlighted { text-style: bold reverse; }
    """

    def __init__(
        self, reads: Reads, commands: JobCommands, inventory: Inventory, snapshot: Snapshot
    ) -> None:
        super().__init__(
            "manage",
            reads,
            snapshot.offline,
            partial(candidates, inventory, snapshot, HISTORY),
            self.show_candidates,
        )
        self.commands = commands
        self.inventory = inventory
        self.snapshot = snapshot
        self.mode = Select[str](
            [(label, key) for key, label in LABELS.items()],
            value=HISTORY,
            allow_blank=False,
            compact=True,
            id="manage-mode",
        )
        self.items = SelectionList[str](compact=True, id="manage-items")
        self.detail = VerticalScroll(self.body, id="manage-detail")
        self.category = HISTORY
        self.rows: tuple[Row, ...] | None = None
        self.overflowed = False

    def compose(self) -> ComposeResult:
        with Vertical(classes="dialog"):
            yield Static("Manage resources / Space: toggle selection", classes="title")
            yield self.mode
            yield self.items
            yield self.detail
            yield self.bar

    def on_mount(self) -> None:
        self.mode.query_one(OptionList).styles.height = "auto"

    def on_select_changed(self) -> None:
        if self.mode.value != self.category:
            self.reload()

    def reload(self, *, manual: bool = False) -> None:
        if not self.active:
            return
        self.rows = None
        self.overflowed = False
        self.items.deselect_all()
        self.items.clear_options()
        self.detail.scroll_home(animate=False)
        mode = self.mode.value
        if not isinstance(mode, str) or mode not in LABELS:
            self.reads.stop()
            self.present("Choose a cleanup category.", "0 selected")
            return
        self.category = mode
        self.query_result = partial(candidates, self.inventory, self.snapshot, mode)
        self.present("Checking cleanup inventory…", "0 selected")
        super().reload(manual=manual)

    def show_candidates(self, rows: tuple[Row, ...]) -> None:
        self.rows = rows
        self.items.add_options(
            Selection(
                Text(plain(f"{row.state} / {row.label} / {row.key}")),
                row.key,
                disabled="select" not in row.actions,
            )
            for row in rows
        )
        self.items.highlighted = next(
            (index for index, row in enumerate(rows) if "select" in row.actions), None
        )
        self.show_selection()

    def on_selection_list_selected_changed(self) -> None:
        if self.active and self.rows is not None:
            if len(self.items.selected) > MAX_ITEMS:
                self.overflowed = True
                self.items.deselect_all()
            elif self.items.selected:
                self.overflowed = False
            self.show_selection()

    def on_selection_list_selection_highlighted(self) -> None:
        if self.active and self.rows is not None:
            self.show_selection()

    def selected_rows(self) -> tuple[Row, ...]:
        keys = set(self.items.selected)
        if not self.rows or not 1 <= len(keys) <= MAX_ITEMS or self.mode.value != self.category:
            return ()
        rows = tuple(row for row in self.rows if row.key in keys and "select" in row.actions)
        return rows if len(rows) == len(keys) else ()

    def show_selection(self) -> None:
        rows = self.rows or ()
        selected = self.selected_rows()
        protected = [row for row in rows if "select" not in row.actions]
        lines = [f"{len(rows)} items / {len(protected)} protected" if rows else "No items here."]
        index = self.items.highlighted
        if index is not None and index < len(rows):
            row = rows[index]
            state = "Selected" if row in selected else "Not selected"
            lines.append(plain(f"{state}: {row.label} / {row.summary}"))
            lines.append(plain(f"Key: {row.key}"))
        lines.extend(plain(f"Protected: {r.label} ({r.key}) / {r.summary}") for r in protected)
        lines.extend(plain(f"Selected: {r.label} ({r.key})") for r in selected)
        self.detail.scroll_home(animate=False)
        self.present(
            "\n".join(lines),
            f"Limit: {MAX_ITEMS} items / selection cleared"
            if self.overflowed
            else f"{len(selected)} selected / limit {MAX_ITEMS}",
            "warning" if self.overflowed else "normal",
            actions=("review",) if selected else (),
        )

    def dispatch(self, item: Action) -> None:
        if item.id != "manage.review":
            super().dispatch(item)
            return
        if not self.active or not item.availability(self.context) or self.mode.expanded:
            return
        rows = self.selected_rows()
        if not rows:
            return
        value = request(self.category, tuple(row.key for row in rows))
        store = self.snapshot.store
        open_review(
            self,
            ReviewScreen(
                self.reads,
                self.commands,
                Target(store, self.category, self.snapshot.revision),
                self.offline,
                partial(self.commands.operations.preview, value, self.snapshot),
                operation=value.operation,
                subject=LABELS[self.category],
                guard=partial(guard, store, value, rows),
            ),
        )
