"""Shared cell geometry and landmarks for workspace and review screens."""

from rich.text import Text
from textual.app import ComposeResult
from textual.containers import Horizontal, Vertical, VerticalScroll
from textual.geometry import Size
from textual.widget import Widget
from textual.widgets import Input, Static, TabPane

from llm_recipes.application.contracts import Workspace
from llm_recipes.tui.components.inventory import InventoryTable, plain
from llm_recipes.tui.navigation.registry import lookup

_INVENTORY_CAPTIONS = {
    Workspace.PROFILES: "Saved profiles",
    Workspace.MODELS: "Models",
    Workspace.RUNTIMES: "Runtime families",
    Workspace.INSTANCES: "Running",
    Workspace.JOBS: "Operations",
}


def frame_margin(columns: int) -> int:
    if columns >= 160:
        return 8
    return 4 if columns >= 120 else 2


def roomy_rows(size: Size) -> bool:
    """Separate independent items only when both terminal dimensions allow it."""
    return size.width >= 120 and size.height >= 30


class ScreenHeading(Horizontal):
    """Keep the target and state on one row, outside the decision panels."""

    DEFAULT_CSS = """
    ScreenHeading { height: 1; background: $background; }
    ScreenHeading Static { height: 1; text-style: bold; text-overflow: ellipsis; }
    ScreenHeading .target { width: 1fr; color: $launcher-title; padding-left: 1; }
    ScreenHeading .badge {
        width: auto; max-width: 40%; padding: 0 1; background: $launcher-bar; color: $foreground;
    }
    """

    def __init__(self) -> None:
        super().__init__()
        self.target = Static(classes="target")
        self.badge = Static(classes="badge")

    def compose(self) -> ComposeResult:
        yield self.target
        yield self.badge

    def align_below_strip(self, columns: int) -> None:
        margin = frame_margin(columns)
        self.styles.margin = (2 if columns >= 160 else 1, margin, 0, margin)

    def show_target(self, target: str, state: str, *, detail: str = "") -> None:
        title = Text(plain(target), no_wrap=True, overflow="ellipsis")
        if detail:
            muted = self.app.get_theme_variable_defaults()["launcher-muted"]
            title.append(f"   {plain(detail)}", f"not bold {muted}")
        self.target.update(title)
        self.badge.update(Text(plain(state), no_wrap=True, overflow="ellipsis"))


class WorkspaceStrip(Horizontal):
    """Show workspace context without enabling covered tab actions."""

    DEFAULT_CSS = """
    WorkspaceStrip { height: 1; background: $launcher-bar; }
    WorkspaceStrip Static { width: auto; height: 1; padding: 0 1; color: $launcher-muted; }
    WorkspaceStrip .current {
        color: $accent; background: $launcher-selected; text-style: bold;
    }
    """

    def __init__(self, current: str) -> None:
        super().__init__()
        self.current = current

    def compose(self) -> ComposeResult:
        for scope in Workspace:
            label = lookup(f"shell.{scope}").label
            yield Static(f" {label} ", classes="current" if label == self.current else "")

    def on_resize(self) -> None:
        self.styles.padding = (0, frame_margin(self.app.size.width))


class WorkspaceFrame(TabPane):
    """Mount the shared root layout without owning selection or commands."""

    def __init__(
        self,
        scope: Workspace,
        table: InventoryTable,
        field: Input,
        *,
        before_table: tuple[Widget, ...] = (),
        after_table: tuple[Widget, ...] = (),
    ) -> None:
        super().__init__(f" {lookup(f'shell.{scope}').label} ", id=scope)
        self.set_class(
            scope in (Workspace.MODELS, Workspace.INSTANCES, Workspace.JOBS), "-compact-heading"
        )
        self.table = table
        self.field = field
        self.before_table = before_table
        self.after_table = after_table
        self.heading = ScreenHeading()
        self.inventory = Vertical(classes="inventory")
        self.inventory_title = Static(_INVENTORY_CAPTIONS[scope], classes="inventory-title")
        self.selection_title = Static(classes="selection-title")
        self.summary = VerticalScroll(classes="summary")
        self.body = Static()
        self.field.display = False
        self.table.show_header = False

    def compose(self) -> ComposeResult:
        yield self.heading
        with self.inventory:
            yield self.field
            yield self.inventory_title
            yield from self.before_table
            yield self.table
            yield from self.after_table
        with self.summary:
            yield self.selection_title
            yield self.body

    def show_selection(self, label: str, *, selected: bool = False) -> None:
        self.selection_title.display = bool(label)
        marker = "Selected  " if selected else ""
        self.selection_title.update(Text(marker + plain(label), overflow="fold"))
