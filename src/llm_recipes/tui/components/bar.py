"""One status line and one focusable action row per active view."""

from dataclasses import dataclass

from rich.cells import cell_len
from rich.text import Text
from textual import events
from textual.app import ComposeResult
from textual.containers import Horizontal, Vertical
from textual.content import Content
from textual.geometry import Offset
from textual.widget import Widget
from textual.widgets import Button, DataTable, Input, OptionList, Static

from llm_recipes.tui.components.frame import frame_margin
from llm_recipes.tui.navigation.registry import (
    DECISIONS,
    FORMS,
    Action,
    Context,
    Placement,
    display_key,
    owned,
)


@dataclass(frozen=True, slots=True)
class Layout:
    visible: tuple[Action, ...]
    overflow: tuple[Action, ...]
    blocked: bool = False


BAR_ORDER = (Placement.BACK, Placement.PRIMARY, Placement.SECONDARY, Placement.MORE, Placement.HINT)


def button_width(item: Action, context: Context | None = None) -> int:
    if item.enter_when_focused:
        return cell_len(f"Enter {item.label_for(context)}") + 2
    if context and item.id == "shell.details":
        # Reserve the initial profile caption before the first inventory read completes.
        return max(cell_len("Enter View profile"), cell_len(item.caption_for(context))) + 2
    if item.id == "shell.start":
        return cell_len(item.caption_for(context)) + 2
    if context and context.owner == "review" and {"job", "expand"} <= set(context.actions):
        if item.id == "review.expand":
            return cell_len("s Hide details") + 2
        if item.id in (
            "review.review_start",
            "review.instance",
            "review.outcome",
            "review.installation",
            "review.job",
        ):
            return cell_len(item.caption) + 2
    # Reserve the longest hint so focus changes never move a pointer target.
    if "ctrl+p" in item.keys and (
        item.owner in (*FORMS, "filter") or (context and context.recovery_view)
    ):
        return cell_len(f"Ctrl+P {item.label}") + 4
    return cell_len(item.caption_for(context)) + 4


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
        if item.placement_for(context) != Placement.OVERFLOW
        and (not has_more or item.id not in unavailable)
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
        self.label = Text(item.caption)
        self.styles.width = button_width(item, Context(item.owner))

    def present(self, context: Context, focused: Widget | None) -> None:
        key = self.item.keys[0] if self.item.keys else ""
        if key == "enter" and focused is not self:
            target = Input if context.owner in ("filter", "editor") else (DataTable, OptionList)
            if self.disabled or not isinstance(focused, target):
                key = "ctrl+s" if self.item.id == "editor.save" else ""
        if self.item.enter_when_focused and (
            focused is self
            or (
                self.item.id in ("review.build", "review.prepare_build", "review.use_runtime")
                and context.build_version
                and isinstance(focused, OptionList)
                and not self.disabled
            )
            or (
                isinstance(focused, ActionButton)
                and focused.item.context == "import mode"
                and focused.item.command != "move"
                and self.item.id == f"import_gguf.approve_{focused.item.command.replace('-', '_')}"
            )
        ):
            key = "enter"
        if isinstance(focused, Input) and "ctrl+p" in self.item.keys:
            key = "ctrl+p"
        if (
            isinstance(focused, Input)
            and context.recovery_view
            and key in ("ctrl+a", "ctrl+k", "ctrl+left", "ctrl+right")
        ):
            # The search field owns Home, delete-to-end and word movement.
            key = ""
        label = self.item.label_for(context)
        self.highlight_key = bool(key)
        self.label = Text(f"{display_key(key)} {label}" if key else label)


class ActionBar(Vertical):
    def __init__(self, owner: str, *alternate_owners: str) -> None:
        super().__init__()
        self.context = Context(owner)
        self.actions = tuple(
            item
            for placement in (*BAR_ORDER, Placement.OVERFLOW)
            for view in (owner, *alternate_owners)
            for item in owned(view)
            if item.bar_slot == placement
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
        self.watch(self.screen, "focused", self.refresh_captions)
        if self.has_class("-frame"):
            self.row.styles.padding = (0, frame_margin(self.app.size.width))

    def on_resize(self) -> None:
        self.cancel_pointer_presses()
        self.update_layout()

    def refresh_captions(self) -> None:
        for button in self.buttons:
            if button.display:
                button.present(self.context, self.screen.focused)

    def update_layout(self) -> None:
        if self.context.owner == "shell":
            for button, declaration in zip(self.buttons, self.actions, strict=True):
                button.item = declaration.for_inventory(self.context)
        applicable = tuple(
            button.item
            for button in self.buttons
            if (
                button.item.id not in self.context.inline_actions
                or button.item.id == self.context.inventory_enter
            )
            and button.item.availability(self.context) is not False
        )
        margin = frame_margin(self.size.width) if self.has_class("-frame") else 0
        self.row.styles.padding = (0, margin)
        self.status.styles.padding = (0, margin + 1)
        overflow = tuple(key for key, _ in self.context.disabled_reasons)
        if self.context.inline_actions:
            overflow += ("shell.install", "shell.filter")
        elif self.context.profile_action is not None:
            overflow += (
                "shell.import",
                "shell.export",
                "shell.duplicate",
                "shell.remove",
                "shell.filter",
                "shell.install",
            )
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
                    if (
                        item.placement_for(self.context) == Placement.PRIMARY
                        or (self.context.empty_instances and item.id == "shell.endpoints")
                    )
                    and item.availability(self.context) is True
                    and (
                        item.id not in {"review.instance", "job.instance"}
                        or "instance_ready" in self.context.actions
                    )
                    and item.id
                    not in {"review.cleanup", "review.stop", "review.release", "review.rebind"}
                ),
                None,
            )
        for button in self.buttons:
            button.display = button.item in self.layout_result.visible
            if button.display:
                button.styles.width = button_width(button.item, self.context)
            button.disabled = button.item.availability(self.context) is not True
            button.set_class(button.item == recommended, "-recommended")
            button.tooltip = Text(reason) if (reason := button.item.reason(self.context)) else None
        if self.is_mounted:
            self.refresh_captions()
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
