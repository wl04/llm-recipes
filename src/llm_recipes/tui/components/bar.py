"""One status line and one focusable action row per active view."""

from dataclasses import dataclass

from rich.cells import cell_len
from rich.text import Text
from textual import events
from textual.app import ComposeResult
from textual.containers import Horizontal, Vertical
from textual.content import Content
from textual.geometry import Offset
from textual.widgets import Button, Static

from llm_recipes.tui.components.frame import frame_margin
from llm_recipes.tui.navigation.registry import DECISIONS, Action, Context, Placement, owned


@dataclass(frozen=True, slots=True)
class Layout:
    visible: tuple[Action, ...]
    overflow: tuple[Action, ...]
    blocked: bool = False


BAR_ORDER = (Placement.BACK, Placement.PRIMARY, Placement.SECONDARY, Placement.MORE, Placement.HINT)


def button_width(item: Action, context: Context | None = None) -> int:
    if item.id == "review.build":
        return cell_len(f"Enter {item.label}") + 2
    return cell_len(item.caption_for(context)) + 4  # Focus marker and Button's two text cells.


def arrange(
    actions: tuple[Action, ...],
    width: int,
    *,
    unavailable: tuple[str, ...] = (),
    context: Context | None = None,
) -> Layout:
    has_more = any(item.placement == Placement.MORE for item in actions)
    visible = [
        item
        for item in actions
        if item.placement != Placement.OVERFLOW and (not has_more or item.id not in unavailable)
    ]
    cells = sum(button_width(item, context) for item in visible)
    if has_more:
        # In bars narrower than the minimum terminal, keep commands ahead of hints.
        hints = 0
        if width < 80:
            hints = sum(button_width(a, context) for a in visible if a.placement == Placement.HINT)
        for placement in (Placement.SECONDARY, Placement.HINT):
            for item in reversed(visible.copy()):
                if cells <= width or (placement == Placement.SECONDARY and cells - hints <= width):
                    break
                if item.placement == placement:
                    visible.remove(item)
                    cells -= button_width(item, context)
    if cells > width:
        back = tuple(
            item
            for item in actions
            if item.placement == Placement.BACK and button_width(item, context) <= width
        )
        return Layout(back, (), True)
    return Layout(tuple(visible), tuple(item for item in actions if item not in visible))


class PointerPress:
    def __init__(self) -> None:
        self._pressed = False
        self._interrupted = False
        self._stale_release: tuple[Offset, int] | None = None

    def start(self) -> None:
        self._pressed = True

    def cancel(self) -> None:
        self._interrupted |= self._pressed
        self._pressed = False

    def filter_click(self, event: events.Click) -> None:
        offset, link = event.screen_offset, event.chain
        # A disabled control may not receive the release of the interrupted press.
        starts_chain = (
            link == 1
            or self._stale_release == (offset, link - 1)
            or (self._pressed and self._interrupted)
        )
        if not self._pressed or not starts_chain:
            event.prevent_default()
            event.stop()
        # Textual counts a cancelled release. Use its chain, not the time when
        # the forwarded Click was constructed.
        self._stale_release = (
            (offset, link) if self._interrupted and not self._pressed and starts_chain else None
        )
        self._pressed = self._interrupted = False


class PointerButton(Button):
    highlight_key = False

    def __init__(self, label: str = "", *, id: str, flat: bool = False) -> None:
        super().__init__(label, id=id, compact=True, flat=flat)
        self.pointer_press = PointerPress()

    def render(self) -> Content:
        assert isinstance(self.label, Content)
        if (
            not self.highlight_key
            or self.has_focus
            or self.disabled
            or self.app.no_color
            or self.has_class("-recommended")
        ):
            return self.label
        color = self.app.get_theme_variable_defaults()["launcher-key"]
        key, _, _ = self.label.plain.partition(" ")
        return self.label.stylize(f"bold {color}", 0, len(key))

    def on_mouse_down(self) -> None:
        self.pointer_press.start()

    def on_click(self, event: events.Click) -> None:
        self.pointer_press.filter_click(event)

    def on_resize(self) -> None:
        self.pointer_press.cancel()

    def on_leave(self) -> None:
        self.pointer_press.cancel()


class ActionButton(PointerButton):
    def __init__(self, item: Action) -> None:
        super().__init__(id=item.id.replace(".", "-"), flat=True)
        self.item = item
        self.action_caption = item.caption
        self.styles.width = button_width(item)
        self.framed = False
        self.on_blur()

    def on_focus(self) -> None:
        if self.item.id == "review.build":
            self.label = Text(f"Enter {self.action_caption}")
        elif not self.framed:
            self.label = Text(f"> {self.action_caption}")

    def on_blur(self) -> None:
        self.label = Text(self.action_caption if self.framed else f"  {self.action_caption}")

    def present(self, context: Context, *, framed: bool = False) -> None:
        caption = self.item.caption_for(context)
        if self.action_caption != caption or self.framed != framed:
            self.framed = framed
            self.highlight_key = framed and bool(self.item.keys)
            self.action_caption = caption
            self.styles.width = button_width(self.item, context)
            self.on_blur()
            if self.has_focus:
                self.on_focus()


class ActionBar(Vertical):
    def __init__(self, owner: str, *alternate_owners: str) -> None:
        super().__init__()
        self.context = Context(owner)
        self.actions = tuple(
            item
            for placement in (*BAR_ORDER, Placement.OVERFLOW)
            for view in (owner, *alternate_owners)
            for item in owned(view)
            if item.placement == placement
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
        self.update_layout()

    def cancel_pointer_presses(self) -> None:
        for button in self.buttons:
            button.pointer_press.cancel()

    def on_mount(self) -> None:
        if self.has_class("-frame"):
            self.row.styles.padding = (0, frame_margin(self.app.size.width))

    def on_resize(self) -> None:
        self.cancel_pointer_presses()
        self.update_layout()

    def update_layout(self) -> None:
        applicable = tuple(
            item
            for item in self.actions
            if item.id not in self.context.inline_actions
            and item.availability(self.context) is not False
        )
        margin = frame_margin(self.size.width) if self.has_class("-frame") else 0
        self.row.styles.padding = (0, margin)
        self.status.styles.padding = (0, margin + 1)
        overflow = tuple(key for key, _ in self.context.disabled_reasons)
        if self.context.inline_actions:
            overflow += ("shell.install", "shell.filter")
        elif any(
            item.id == "shell.start" and item.availability(self.context) for item in applicable
        ):
            overflow += (
                "shell.new",
                "shell.import",
                "shell.export",
                "shell.duplicate",
                "shell.remove",
            )
        self.layout_result = arrange(
            applicable,
            self.size.width - 2 * margin,
            unavailable=overflow,
            context=self.context,
        )
        recommended = None
        if self.context.owner not in ("quit", "guard", *DECISIONS):
            recommended = next(
                (
                    item
                    for item in self.layout_result.visible
                    if item.placement == Placement.PRIMARY
                    and item.availability(self.context) is True
                    and item.id
                    not in {"review.cleanup", "review.stop", "review.release", "review.rebind"}
                ),
                None,
            )
        framed = self.has_class("-frame") and self.context.owner == "review"
        for button in self.buttons:
            button.display = button.item in self.layout_result.visible
            button.present(self.context, framed=framed)
            button.disabled = button.item.availability(self.context) is not True
            button.set_class(button.item == recommended, "-recommended")
            button.tooltip = Text(reason) if (reason := button.item.reason(self.context)) else None
        reason = next(
            (
                button.item.reason(self.context)
                for button in self.buttons
                if button.display and button.disabled and button.item.placement == Placement.PRIMARY
            ),
            "",
        )
        message = "Resize to continue" if self.layout_result.blocked else self.message or reason
        self.status.update(Text(message, no_wrap=True, overflow="ellipsis"))
