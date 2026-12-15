"""Textual launcher shell for immutable workspace observations."""

import asyncio
from dataclasses import dataclass
from importlib.resources import files
from typing import ClassVar

from rich.text import Text
from textual.app import App, ComposeResult
from textual.binding import Binding, BindingType
from textual.containers import VerticalScroll
from textual.widget import Widget
from textual.widgets import Button, DataTable, Input, Static, TabbedContent, TabPane

from llm_recipes.application.contracts import Observations, Snapshot, Workspace
from llm_recipes.domain.contracts import Problem, Reason
from llm_recipes.tui.components.bar import ActionBar, ActionButton
from llm_recipes.tui.components.inventory import InventoryTable, Target, details
from llm_recipes.tui.components.summary import summary
from llm_recipes.tui.navigation.dialogs import Dialog, ResizeGuard, Result, option, undersized
from llm_recipes.tui.navigation.registry import Action, Context, Placement, lookup, owned, validate

WIDTHS = [(0, "-compact"), (120, "-wide")]
HEIGHTS = [(0, "-short"), (26, "-tall")]


@dataclass(frozen=True, slots=True)
class Origin:
    source: Workspace
    target: Target | None
    filter_text: str
    scroll: float
    focus: Widget | None
    destination: str


class LauncherApp(App[None], inherit_bindings=False):
    """Browse the five inventories without acquiring resources or submitting work."""

    ENABLE_COMMAND_PALETTE = False
    CSS = files("llm_recipes").joinpath("tui/styles/shell.tcss").read_text(encoding="utf-8")
    HORIZONTAL_BREAKPOINTS: list[tuple[int, str]] | None = WIDTHS
    VERTICAL_BREAKPOINTS: list[tuple[int, str]] | None = HEIGHTS
    BINDINGS: ClassVar[list[BindingType]] = [
        Binding(item.binding, f"invoke('{item.id}')", item.label, show=False)
        for item in owned("shell")
        if item.binding and item.binding != "enter"
    ]

    def __init__(self, observations: Observations) -> None:
        validate()
        super().__init__()
        self.observations = observations
        self.tabs = TabbedContent(initial="profiles")
        self.tables = {scope: InventoryTable(scope) for scope in Workspace}
        self.summaries = {scope: Static() for scope in Workspace}
        self.bar = ActionBar("shell")
        self.generation = 0

    def compose(self) -> ComposeResult:
        with self.tabs:
            for scope in Workspace:
                with TabPane(lookup(f"shell.{scope}").label, id=scope):
                    yield self.tables[scope]
                    with VerticalScroll(classes="summary"):
                        yield self.summaries[scope]
        yield self.bar

    @property
    def table(self) -> InventoryTable:
        return self.tables[Workspace(self.tabs.active or "profiles")]

    @property
    def context(self) -> Context:
        if len(self.screen_stack) != 1 or undersized(self.size):
            return Context("covered")
        return Context("shell", self.table.reason)

    def check_action(self, action: str, parameters: tuple[object, ...]) -> bool | None:
        if action == "invoke":
            if isinstance(self.focused, Input):
                return False
            return lookup(str(parameters[0])).availability(self.context)
        return super().check_action(action, parameters)

    def on_resize(self) -> None:
        self.call_later(self.check_size)

    def check_size(self) -> None:
        if undersized(self.size):
            if not any(isinstance(screen, ResizeGuard) for screen in self.screen_stack):
                self.push_screen(ResizeGuard())
            return
        if isinstance(self.screen, Dialog) and self.screen.compact_quit:
            self.screen.dismiss()
        if isinstance(self.screen, ResizeGuard):
            self.screen.dismiss()
            self.refresh_inventory()

    def on_tabbed_content_tab_activated(self, event: TabbedContent.TabActivated) -> None:
        if event.pane.id == self.tabs.active and self.context.owner == "shell":
            self.refresh_inventory()

    def refresh_inventory(self) -> None:
        self.generation += 1
        focus = self.focused
        # Disabling a focused action otherwise transfers Enter to its neighbour.
        if isinstance(focus, ActionButton) and focus.item.context == "row":
            self.set_focus(self.table)
        self.table.loading = True
        self.present()
        self.run_worker(
            self.read_inventory(self.table, self.generation, focus),
            group="inventory",
            exclusive=True,
        )

    async def read_inventory(
        self, table: InventoryTable, generation: int, focus: Widget | None
    ) -> None:
        try:
            snapshot = await asyncio.to_thread(self.observations.observe, table.scope)
            if snapshot.scope != table.scope:
                raise Problem(Reason.CHANGED, "Workspace changed")
            if len({row.key for row in snapshot.rows}) != len(snapshot.rows):
                raise Problem(Reason.CONFLICT, "Ambiguous inventory keys")
        except Problem as error:
            snapshot = Snapshot(
                table.scope,
                "",
                "",
                0,
                problem=error.reason,
                blockers=(error.detail, error.remedy),
                fresh=False,
            )
        if self.generation != generation or table is not self.table:
            return
        table.observe(snapshot)
        self.present()
        if self.context.owner == "shell":
            if generation == 1 or self.focused is None:
                self.set_focus(table)
            elif (
                isinstance(focus, ActionButton)
                and focus.item.context == "row"
                and not focus.disabled
                and self.focused is table
            ):
                self.set_focus(focus)

    def on_data_table_row_highlighted(self, event: DataTable.RowHighlighted) -> None:
        if event.data_table is self.table:
            self.present()

    def present(self) -> None:
        table = self.table
        body, message, tone = summary(table)
        self.summaries[table.scope].update(body)
        self.bar.present(Context("shell", table.reason), message, tone)
        if isinstance(self.screen, Dialog) and self.screen.view == "details":
            row = table.selected
            self.screen.body.update(Text(table.reason or (details(row) if row else "")))
        self.refresh_bindings()

    def on_data_table_row_selected(self, event: DataTable.RowSelected) -> None:
        row = self.table.selected
        if event.data_table is self.table and row and event.row_key.value == row.key:
            self.action_invoke("shell.details")

    def on_button_pressed(self, event: Button.Pressed) -> None:
        if isinstance(event.button, ActionButton):
            self.action_invoke(event.button.item.id)

    def action_invoke(self, identifier: str) -> None:
        if self.check_action("invoke", (identifier,)) is not True:
            return
        item = lookup(identifier)
        if item.placement == Placement.TAB:
            if self.tabs.active == item.destination:
                self.table.focus()
            else:
                self.set_focus(None)
                self.tabs.active = item.destination
        elif item.command == "refresh":
            self.refresh_inventory()
        else:
            self.open_dialog(item)

    def open_dialog(self, item: Action) -> None:
        table = self.table
        origin = Origin(
            table.scope,
            table.target,
            table.filter_text,
            table.scroll_y,
            self.focused,
            item.destination,
        )
        choices: tuple[Action, ...] = ()
        if item.destination == "more":
            choices = self.bar.layout_result.overflow
        elif item.destination == "help":
            choices = tuple(action for action in owned("shell") if action != item)
        text = (
            details(table.selected)
            if item.context == "row" and table.selected
            else table.filter_text
        )
        dialog = Dialog(
            item.destination,
            text=text,
            choices=tuple(option(choice, self.context) for choice in choices),
        )
        self.push_screen(dialog, lambda result: self.restore(origin, result))

    def restore(self, origin: Origin, result: Result | None) -> None:
        table = self.table
        if table.scope != origin.source or self.context.owner != "shell":
            return
        focus = origin.focus
        self.set_focus(table if focus and focus.disabled else focus, scroll_visible=False)
        table.scroll_to(y=origin.scroll, animate=False)
        if result and result.action.owner == "shell":
            if result.action.context != "row" or origin.target == table.target:
                self.action_invoke(result.action.id)
            return
        if origin.destination == "filter":
            table.filter_text = result.value if result else origin.filter_text
        self.refresh_inventory()
