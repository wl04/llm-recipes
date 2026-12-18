"""One status line and one focusable action row per active view."""

from dataclasses import dataclass

from rich.cells import cell_len
from rich.text import Text
from textual.app import ComposeResult
from textual.containers import Horizontal, Vertical
from textual.widgets import Button, Static

from llm_recipes.tui.navigation.registry import Action, Context, Placement, owned


@dataclass(frozen=True, slots=True)
class Layout:
    visible: tuple[Action, ...]
    overflow: tuple[Action, ...]
    blocked: bool = False


def button_width(item: Action) -> int:
    return cell_len(item.label) + 4  # Focus marker and one cell of padding on each side.


def arrange(actions: tuple[Action, ...], width: int) -> Layout:
    visible = [item for item in actions if item.placement != Placement.OVERFLOW]
    for placement in (Placement.HINT, Placement.SECONDARY):
        for item in reversed(visible.copy()):
            if sum(map(button_width, visible)) <= width:
                break
            if item.placement == placement:
                visible.remove(item)
    if sum(map(button_width, visible)) > width:
        return Layout(tuple(item for item in actions if item.placement == Placement.BACK), (), True)
    return Layout(tuple(visible), tuple(item for item in actions if item not in visible))


class ActionButton(Button):
    def __init__(self, item: Action) -> None:
        super().__init__(id=item.id.replace(".", "-"), compact=True, flat=True)
        self.item = item
        self.styles.width = button_width(item)
        self.on_blur()

    def on_focus(self) -> None:
        self.label = Text(f"> {self.item.label}")

    def on_blur(self) -> None:
        self.label = Text(f"  {self.item.label}")


class ActionBar(Vertical):
    def __init__(self, owner: str, *alternate_owners: str) -> None:
        super().__init__()
        self.context = Context(owner)
        self.actions = tuple(
            item
            for view in (owner, *alternate_owners)
            for item in owned(view)
            if item.placement not in (Placement.HELP, Placement.TAB)
        )
        self.layout_result = Layout((), ())
        self.status = Static("", classes="status")
        self.message = ""
        self.buttons = tuple(ActionButton(item) for item in self.actions)
        for button in self.buttons:
            button.display = (
                button.item.placement != Placement.OVERFLOW
                and button.item.availability(self.context) is not False
            )
        self.row = Horizontal(*self.buttons)

    def compose(self) -> ComposeResult:
        yield self.status
        yield self.row

    def present(self, context: Context, message: str, tone: str = "normal") -> None:
        self.context = context
        self.message = message
        self.status.set_classes(f"status {tone}")
        self.on_resize()

    def on_resize(self) -> None:
        applicable = tuple(
            item
            for item in self.actions
            if item.id not in self.context.inline_actions
            and item.availability(self.context) is not False
        )
        self.layout_result = arrange(applicable, self.row.content_size.width)
        for button in self.buttons:
            button.display = button.item in self.layout_result.visible
            button.disabled = button.item.availability(self.context) is not True
            button.tooltip = Text(reason) if (reason := button.item.reason(self.context)) else None
        message = "Resize to continue" if self.layout_result.blocked else self.message
        self.status.update(Text(message, no_wrap=True, overflow="ellipsis"))
