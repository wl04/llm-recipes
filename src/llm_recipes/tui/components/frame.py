"""Shared cell geometry and landmarks for workspace and review screens."""

from rich.text import Text
from textual.app import ComposeResult
from textual.containers import Horizontal
from textual.geometry import Size
from textual.widgets import Static

from llm_recipes.application.contracts import Workspace
from llm_recipes.tui.components.inventory import plain
from llm_recipes.tui.navigation.registry import lookup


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
