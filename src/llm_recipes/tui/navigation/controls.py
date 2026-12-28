"""Contextual commands and read-only shortcuts for the initiating screen."""

from dataclasses import dataclass, replace
from typing import Literal

from rich.text import Text
from textual.app import ComposeResult
from textual.containers import Vertical
from textual.keys import key_to_character
from textual.widgets import OptionList
from textual.widgets.option_list import Option

from llm_recipes.tui.components.frame import ScreenHeading, WorkspaceStrip, frame_margin
from llm_recipes.tui.components.inventory import plain
from llm_recipes.tui.navigation.dialogs import Dialog, MenuOptions, Result, confirmation_blocked
from llm_recipes.tui.navigation.registry import Action, Context, Placement, display_key, owned


@dataclass(frozen=True, slots=True)
class ControlsOrigin:
    target: str
    state: str
    task: str = "Current task"
    help_lines: tuple[str, ...] = ()


def guide_line(label: str, *, heading: bool = False) -> Option:
    """Keep guidance out of keyboard navigation without dimming it."""
    return Option(Text(label, style="bold" if heading else ""), disabled=True)


class ControlOption(Option):
    def __init__(self, item: Action, context: Context, *, typing: bool) -> None:
        self.item = item
        self.label = item.label_for(context)
        self.reason = item.reason(context)
        self.shortcut = " / ".join(
            display_key(key)
            for key in item.keys
            if not self.reason and (not typing or key_to_character(key) is None)
        )
        super().__init__(self.caption(), id=item.id)

    def caption(self, color: str = "") -> Text:
        text = Text(self.label)
        if self.shortcut:
            style = f"bold {color}".strip()
            text.append("    ").append(self.shortcut, style)
        if self.reason:
            text.append(f"    Disabled: {plain(self.reason)}")
        return text


def help_groups(
    context: Context, task: str, *, has_overflow: bool
) -> tuple[tuple[str, tuple[Action, ...]], ...]:
    tasks: list[Action] = []
    navigation: list[Action] = []
    for declaration in owned(context.owner):
        item = declaration.for_inventory(context)
        if item.placement == Placement.TAB or item.destination == "help":
            continue
        if item.placement == Placement.MORE and not has_overflow:
            continue
        if item.availability(context) is False:
            continue
        if (
            item.placement in (Placement.BACK, Placement.MORE)
            or item.command in ("refresh", "authenticate")
            or item.destination in ("quit", "filter", "diagnostics")
        ):
            navigation.append(item)
        else:
            tasks.append(item)
    return (task, tuple(tasks)), ("Navigation and inspection", tuple(navigation))


def more_options(actions: tuple[Action, ...], context: Context, *, typing: bool) -> list[Option]:
    return [ControlOption(item, context, typing=typing) for item in actions] or [
        Option(Text("No additional commands."), disabled=True)
    ]


class ControlsOverlay(Dialog):
    AUTO_FOCUS = "MenuOptions"
    DEFAULT_CSS = """
    ControlsOverlay { align: center middle; background: $background; }
    ControlsOverlay > Vertical { width: 100%; height: 100%; }
    ControlsOverlay MenuOptions {
        height: 1fr; border: none; padding: 0 1; background: $panel;
    }
    ControlsOverlay MenuOptions:focus { background-tint: transparent; }
    ControlsOverlay MenuOptions > .option-list--option-disabled { color: $foreground; }
    ControlsOverlay .controls-title {
        height: 1; text-style: bold; padding: 0 1; background: $panel;
    }
    """

    def __init__(
        self,
        view: Literal["more", "help"],
        origin: ControlsOrigin,
        context: Context,
        *,
        overflow: tuple[Action, ...] = (),
        typing: bool = False,
    ) -> None:
        super().__init__(view)
        self.instance_menu = view == "more" and context.owner == "instance"
        self.origin = origin
        self.origin_context = context
        self.typing = typing
        self.heading = ScreenHeading()
        self.menu = MenuOptions()
        self.bar.add_class("-frame")
        self.body.add_class("controls-title")
        self.body.update("More actions" if view == "more" else "Help · Read only")
        options = self.options(overflow, context)
        self.menu.set_options(options)
        if self.instance_menu:
            benchmark = next(
                (
                    i
                    for i, row in enumerate(options)
                    if isinstance(row, ControlOption)
                    and row.item.id == "instance.benchmark"
                    and row.item.availability(context) is True
                ),
                None,
            )
            if benchmark is not None:
                self.menu.highlighted = benchmark
                return
        self.menu.highlighted = next((i for i, row in enumerate(options) if not row.disabled), None)

    def options(self, overflow: tuple[Action, ...], context: Context) -> list[Option]:
        if self.view == "more":
            return more_options(overflow, context, typing=self.typing)
        options: list[Option] = []
        for label, items in help_groups(context, self.origin.task, has_overflow=bool(overflow)):
            if not items:
                continue
            options.append(guide_line(label, heading=True))
            if label == self.origin.task:
                options.extend(guide_line(line) for line in self.origin.help_lines)
            options.extend(ControlOption(item, context, typing=self.typing) for item in items)
        if context.owner == "shell":
            options.append(guide_line("On the tab strip, Left or Right switches workspaces."))
        return options

    def compose(self) -> ComposeResult:
        with Vertical():
            if self.instance_menu:
                yield WorkspaceStrip("Instances")
            yield self.heading
            yield self.body
            yield self.menu
            yield self.bar

    def on_mount(self) -> None:
        self.menu.watch(self.menu, "highlighted", self.paint_highlight, init=False)
        self.paint_shortcuts()

    def paint_highlight(self, previous: int | None, current: int | None) -> None:
        self.paint_shortcuts(*(i for i in (previous, current) if i is not None))

    def paint_shortcuts(self, *indices: int) -> None:
        if self.app.no_color:
            return
        color = self.app.get_theme_variable_defaults()["launcher-key"]
        for index in indices or range(self.menu.option_count):
            if index < self.menu.option_count and isinstance(
                row := self.menu.options[index], ControlOption
            ):
                self.menu.replace_option_prompt_at_index(
                    index, row.caption("" if index == self.menu.highlighted else color)
                )

    def present_bar(self) -> None:
        columns = self.app.size.width
        margin = frame_margin(columns)
        self.heading.align_below_strip(columns)
        if self.instance_menu:
            margin = max(2, (columns - 94) // 2)
            self.body.styles.margin = (2, margin, 0, margin)
            self.menu.styles.height = 10
        else:
            self.body.styles.margin = (1, margin, 0, margin)
        self.menu.styles.margin = (0, margin)
        self.heading.show_target(self.origin.target, self.origin.state)
        message = (
            "Arrows: inspect. Enter or click: open the command."
            if self.view == "more"
            else "Shortcuts apply after closing Help. Tab and Enter operate source buttons."
        )
        self.bar.present(Context(self.view, blocked=confirmation_blocked(self.app.size)), message)

    def on_resize(self) -> None:
        self.menu.pointer_press.cancel()
        super().on_resize()

    def on_screen_suspend(self) -> None:
        self.menu.pointer_press.cancel()
        super().on_screen_suspend()

    def update_origin(
        self, origin: ControlsOrigin, context: Context, overflow: tuple[Action, ...]
    ) -> None:
        selected = self.menu.highlighted_option
        identifier = selected.id if selected else None
        scroll = self.menu.scroll_y
        self.origin = replace(origin, target=self.origin.target)
        self.origin_context = context
        self.menu.pointer_press.cancel()
        options = self.options(overflow, context)
        self.menu.set_options(options)
        self.menu.highlighted = next(
            (i for i, option in enumerate(options) if identifier and option.id == identifier), None
        )
        self.paint_shortcuts()
        self.menu.scroll_to(y=scroll, animate=False, immediate=True)
        self.heading.show_target(self.origin.target, self.origin.state)

    def on_option_list_option_selected(self, event: OptionList.OptionSelected) -> None:
        event.stop()
        option = event.option
        if (
            self.view == "more"
            and self.active
            and option is self.menu.highlighted_option
            and isinstance(option, ControlOption)
            and option.item.availability(self.origin_context) is True
        ):
            self.dismiss(Result(option.item))
