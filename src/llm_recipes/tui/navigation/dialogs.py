"""Launcher screens, action choosers, confirmation decisions and the resize guard."""

from dataclasses import dataclass
from typing import ClassVar

from rich.text import Text
from textual import events
from textual.app import ComposeResult
from textual.binding import Binding, BindingType
from textual.containers import Vertical, VerticalScroll
from textual.geometry import Size
from textual.message import Message
from textual.screen import ModalScreen, Screen
from textual.widgets import Button, OptionList, Static
from textual.widgets.option_list import Option

from llm_recipes.tui.components.bar import ActionBar, ActionButton, PointerPress
from llm_recipes.tui.navigation.registry import DECISIONS, Action, Context, lookup, owned


def undersized(size: Size) -> bool:
    return size.width < 80 or size.height < 24


def confirmation_blocked(size: Size) -> bool:
    return size.width < 40 or size.height < 12


@dataclass(frozen=True, slots=True)
class Result:
    action: Action
    value: str = ""


class ShortcutOption(Option):
    """Keep unavailable commands inspectable without advertising an active key."""

    def __init__(self, item: Action, context: Context) -> None:
        self.label = item.label_for(context)
        self.shortcut = item.shortcut
        self.reason = item.reason(context)
        super().__init__(self.caption(), id=item.id)

    def caption(self, color: str = "") -> Text:
        text = Text(self.label)
        if self.shortcut:
            style = f"bold {color}" if color and not self.reason else ""
            text.append("    ").append(self.shortcut, style)
        if self.reason:
            text.append(f"    Disabled: {self.reason}")
        return text


def help_options(context: Context) -> tuple[Option, ...]:
    return tuple(
        ShortcutOption(item, context)
        for item in owned(context.owner)
        if item.availability(context) is not False
    )


class QuitRequested(Message):
    def __init__(self, origin: Dialog | ResizeGuard) -> None:
        super().__init__()
        self.origin = origin


class MenuOptions(OptionList):
    def __init__(self, *choices: Option) -> None:
        super().__init__(*choices, markup=False, compact=True)
        self.pointer_press = PointerPress()
        self._pressed_option: int | None = None

    def on_mount(self) -> None:
        if not self.app.no_color and any(isinstance(row, ShortcutOption) for row in self.options):
            self.paint_shortcuts()
            self.watch(self, "highlighted", self.move_highlight, init=False)

    def move_highlight(self, previous: int | None, current: int | None) -> None:
        self.paint_shortcuts(*(i for i in (previous, current) if i is not None))

    def paint_shortcuts(self, *indices: int) -> None:
        if self.app.no_color:
            return
        color = self.app.get_theme_variable_defaults()["launcher-key"]
        for index in indices or range(self.option_count):
            if index < self.option_count and isinstance(row := self.options[index], ShortcutOption):
                prompt = row.caption("" if index == self.highlighted else color)
                self.replace_option_prompt_at_index(index, prompt)

    def on_mouse_down(self, event: events.MouseDown) -> None:
        # OptionList marks each rendered row, including its padding, with its option index.
        index = event.style.meta.get("option")
        self._pressed_option = index if isinstance(index, int) else None
        self.pointer_press.start()

    def on_click(self, event: events.Click) -> None:
        if self._pressed_option is None or self._pressed_option != event.style.meta.get("option"):
            self.pointer_press.cancel()
        self._pressed_option = None
        self.pointer_press.filter_click(event)

    def on_resize(self) -> None:
        self.pointer_press.cancel()

    def on_leave(self) -> None:
        self.pointer_press.cancel()


class RootScreen(Screen[None]):
    def __init__(self) -> None:
        super().__init__(id="_default")

    def on_screen_suspend(self) -> None:
        for bar in self.query(ActionBar):
            bar.cancel_pointer_presses()


class Dialog(ModalScreen[Result]):
    BINDINGS: ClassVar[list[BindingType]] = [
        Binding(lookup("details.back").binding, "back", show=False)
    ]

    def __init__(
        self,
        view: str,
        *,
        text: str = "",
        choices: tuple[Option, ...] = (),
        screen_id: str | None = None,
    ) -> None:
        super().__init__(id=screen_id or view)
        self.view = view
        self.text = text
        self.menu = MenuOptions(*choices)
        self.bar = ActionBar(view)
        self.body = Static(Text(text))

    @property
    def exit_warning(self) -> str:
        return ""

    def compose(self) -> ComposeResult:
        with Vertical(classes="dialog"):
            yield Static(self.view.title(), classes="title")
            if self.view in ("more", "help"):
                if self.view == "help":
                    yield Static("Read-only shortcuts. Arrows: browse   Esc: Back")
                    if self.text:
                        yield self.body
                yield self.menu
            else:
                with VerticalScroll():
                    yield self.body
            yield self.bar

    def on_resize(self) -> None:
        self.menu.pointer_press.cancel()
        self.present_bar()
        self.refresh_bindings()

    def on_screen_suspend(self) -> None:
        self.menu.pointer_press.cancel()
        self.bar.cancel_pointer_presses()

    def present_bar(self) -> None:
        blocked = confirmation_blocked(self.app.size)
        self.bar.present(Context(self.view, blocked=blocked), "")

    def action_back(self) -> None:
        self.dispatch(lookup(f"{self.view}.back"))

    def on_button_pressed(self, event: Button.Pressed) -> None:
        event.stop()
        if isinstance(event.button, ActionButton):
            self.dispatch(event.button.item)

    @property
    def active(self) -> bool:
        return self.app.screen is self and not undersized(self.app.size)

    def dispatch(self, item: Action) -> None:
        if not self.active or item.availability(self.bar.context) is not True:
            return
        if item.command == "back":
            self.dismiss()
        elif (
            item.command in DECISIONS
            and not self.bar.layout_result.blocked
            and not confirmation_blocked(self.app.size)
        ):
            self.dismiss(Result(item))


class More(Dialog):
    def __init__(self, actions: tuple[Action, ...], context: Context) -> None:
        super().__init__("more", choices=tuple(ShortcutOption(item, context) for item in actions))
        self.enabled = {item.id: item for item in actions if item.availability(context) is True}

    def refresh_options(self, actions: tuple[Action, ...], context: Context) -> None:
        highlighted = self.menu.highlighted_option
        self.enabled = {item.id: item for item in actions if item.availability(context) is True}
        self.menu.pointer_press.cancel()
        self.menu.set_options(
            tuple(ShortcutOption(item, context) for item in actions)
            or (Option(Text("No additional commands.")),)
        )
        if highlighted and highlighted.id and any(item.id == highlighted.id for item in actions):
            self.menu.highlighted = self.menu.get_option_index(highlighted.id)
        self.menu.paint_shortcuts()

    def on_option_list_option_selected(self, event: OptionList.OptionSelected) -> None:
        event.stop()
        if self.active and event.option_id and (item := self.enabled.get(event.option_id)):
            self.dismiss(Result(item))


class Decision(Dialog):
    AUTO_FOCUS = "ActionButton"


class ResizeGuard(ModalScreen[None]):
    BINDINGS: ClassVar[list[BindingType]] = [
        Binding(lookup("guard.quit").binding, "request_quit", show=False)
    ]
    AUTO_FOCUS = ""

    def __init__(self) -> None:
        super().__init__(id="guard")
        self.message = Static()
        self.bar = ActionBar("guard")

    def compose(self) -> ComposeResult:
        with Vertical(classes="dialog"):
            yield self.message
            yield self.bar

    def on_resize(self) -> None:
        width, height = self.app.size
        self.bar.display = height >= 4
        missing = " and ".join(
            part for part, short in (("width", width < 80), ("height", height < 24)) if short
        )
        self.message.update(
            "Resize to 80\u00d724"
            if height < 6
            else f"Increase {missing}\nCurrent: {width}\u00d7{height}\n"
            "Minimum: 80\u00d724\nRecommended: 120\u00d730"
        )
        blocked = confirmation_blocked(self.app.size)
        self.bar.present(
            Context("guard", blocked=blocked),
            "Resize to quit safely" if blocked else "Ctrl+Q: Quit",
        )
        self.refresh_bindings()

    def on_button_pressed(self, event: Button.Pressed) -> None:
        event.stop()
        self.action_request_quit()

    def action_request_quit(self) -> None:
        if (
            self.app.screen is self
            and undersized(self.app.size)
            and not confirmation_blocked(self.app.size)
            and lookup("guard.quit").availability(self.bar.context)
        ):
            self.post_message(QuitRequested(self))
