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

from llm_recipes.tui.components.bar import ActionBar, ActionButton, PointerPress
from llm_recipes.tui.components.frame import ScreenHeading, frame_margin
from llm_recipes.tui.navigation.registry import DECISIONS, Action, Context, lookup


def undersized(size: Size) -> bool:
    return size.width < 80 or size.height < 24


def confirmation_blocked(size: Size) -> bool:
    return size.width < 40 or size.height < 12


@dataclass(frozen=True, slots=True)
class Result:
    action: Action
    value: str = ""


class QuitRequested(Message):
    def __init__(self, origin: Dialog | ResizeGuard) -> None:
        super().__init__()
        self.origin = origin


class MenuOptions(OptionList):
    def __init__(self) -> None:
        super().__init__(markup=False, compact=True)
        self.pointer_press = PointerPress()
        self._pressed_option: int | None = None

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
        screen_id: str | None = None,
    ) -> None:
        super().__init__(id=screen_id or view)
        self.view = view
        self.bar = ActionBar(view)
        self.body = Static(Text(text))

    @property
    def exit_warning(self) -> str:
        return ""

    def compose(self) -> ComposeResult:
        with Vertical(classes="dialog"):
            yield Static(self.view.title(), classes="title")
            with VerticalScroll():
                yield self.body
            yield self.bar

    def on_resize(self) -> None:
        self.present_bar()
        self.refresh_bindings()

    def on_screen_suspend(self) -> None:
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


class Decision(Dialog):
    """Show the exact consequences before returning a confirmation to its owner."""

    AUTO_FOCUS = "ActionButton"
    DEFAULT_CSS = """
    Decision { background: $background; }
    Decision .decision-frame { width: 100%; height: 100%; }
    Decision .decision-spacer { height: 1; }
    Decision .decision-content {
        height: 1fr; padding: 2 0 1 0; align-horizontal: center;
    }
    Decision .decision-effects {
        height: auto; min-height: 7; max-width: 94; width: 100%;
        padding: 1 2; background: $panel;
    }
    Decision ScreenHeading .badge { color: $warning; }
    """

    def __init__(
        self,
        view: str,
        *,
        target: str,
        state: str,
        question: str,
        effects: str,
        hint: str,
        actions: tuple[str, ...] = (),
    ) -> None:
        super().__init__(view)
        self.target = target
        self.state = state
        self.question = question
        self.effects = effects
        self.hint = hint
        self.actions = actions
        self.heading = ScreenHeading()
        self.content = VerticalScroll(classes="decision-content")
        self.body.add_class("decision-effects")
        self.bar.add_class("-frame")

    def compose(self) -> ComposeResult:
        with Vertical(classes="decision-frame"):
            yield Static(classes="decision-spacer")
            yield self.heading
            with self.content:
                yield self.body
            yield self.bar

    def on_mount(self) -> None:
        self.heading.show_target(self.target, self.state)
        self.body.update(self.consequences())
        self.present_bar()

    def consequences(self) -> Text:
        style = f"bold {self.app.current_theme.warning}"
        return Text(overflow="fold").append(self.question, style).append(f"\n\n{self.effects}")

    def effects_fit(self) -> bool:
        size = self.app.size
        if undersized(size):
            return False
        width = min(94, size.width - 2 * frame_margin(size.width)) - 4
        # Heading and margins, viewport and panel padding, plus the two bar rows.
        fixed_rows = 11 if size.width >= 160 else 10
        return len(self.consequences().wrap(self.app.console, width)) <= size.height - fixed_rows

    def present_bar(self) -> None:
        width = self.app.size.width
        self.heading.align_below_strip(width)
        self.content.styles.margin = (0, frame_margin(width))
        fits = self.effects_fit()
        hint = self.hint if fits else "Resize to see all consequences before confirming."
        self.bar.present(
            Context(self.view, actions=self.actions, blocked=not fits), hint, "warning"
        )
        if not fits and self.active:
            self.set_focus(self.bar.buttons[0], scroll_visible=False)

    def dispatch(self, item: Action) -> None:
        if item.command == "back" or self.effects_fit():
            super().dispatch(item)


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
