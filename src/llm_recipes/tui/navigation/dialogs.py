"""Details, local filter, action choosers and confirmation decisions."""

from collections.abc import Callable
from dataclasses import dataclass
from typing import ClassVar

from rich.text import Text
from textual.app import ComposeResult
from textual.binding import Binding, BindingType
from textual.containers import Vertical, VerticalScroll
from textual.geometry import Size
from textual.screen import ModalScreen
from textual.widgets import Button, Input, OptionList, Static
from textual.widgets.option_list import Option

from llm_recipes.application.contracts import Receipt
from llm_recipes.tui.components.bar import ActionBar, ActionButton
from llm_recipes.tui.navigation.registry import DECISIONS, Action, Context, lookup, owned


def undersized(size: Size) -> bool:
    return size.width < 80 or size.height < 24


def confirmation_blocked(size: Size) -> bool:
    return size.width < 40 or size.height < 12


@dataclass(frozen=True, slots=True)
class Result:
    action: Action
    value: str = ""
    receipt: Receipt | None = None


def option(item: Action, context: Context) -> Option:
    reason = item.reason(context)
    keys = item.binding.replace("question_mark", "?").replace(",", " / ")
    label = f"{item.label}    {keys}"
    if reason:
        label += f"    Disabled: {reason}"
    return Option(Text(label), id=item.id, disabled=bool(reason))


def help_options(context: Context) -> tuple[Option, ...]:
    return tuple(
        option(item, context)
        for item in owned(context.owner)
        if item.destination not in ("help", "more") and item.availability(context) is not False
    )


SESSION_QUIT_BLOCKED = "Keep the launcher open while the Job runs. Go Back and check Jobs."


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
        compact_quit: bool = False,
        screen_id: str | None = None,
        quit_blocked: Callable[[], bool] | None = None,
    ) -> None:
        # A compact confirmation may cover an existing quit decision.
        super().__init__(id="compact-quit" if compact_quit else screen_id or view)
        self.view = view
        self.text = text
        self.choices = choices
        self.compact_quit = compact_quit
        self.quit_blocked = quit_blocked
        self.quit_refused = bool(view == "quit" and quit_blocked and quit_blocked())
        self.bar = ActionBar(view)
        self.body = Static(Text(text))

    def compose(self) -> ComposeResult:
        with Vertical(classes="dialog"):
            yield Static(self.view.title(), classes="title")
            if self.view in ("more", "help"):
                if self.view == "help":
                    yield Static("Tab / Shift+Tab: focus   Arrows: select   Esc: Back")
                yield OptionList(*self.choices, markup=False, compact=True)
            elif self.view == "filter":
                yield Static("Match name, state or summary. Clear the field to see all rows.")
                yield Input(value=self.text, placeholder="Filter this workspace")
            elif self.view == "quit":
                if self.quit_refused:
                    self.body.update(SESSION_QUIT_BLOCKED)
                else:
                    self.body.update(
                        "Quit the launcher? Unsaved input will be lost. "
                        "Detached jobs continue. Check Jobs after reopening."
                    )
                yield self.body
            else:
                with VerticalScroll():
                    yield self.body
            yield self.bar

    def on_resize(self) -> None:
        self.present_bar()
        self.refresh_bindings()

    def present_bar(self) -> None:
        blocked = confirmation_blocked(self.app.size)
        self.bar.present(
            Context(self.view, blocked=blocked, quit_blocked=self.quit_refused), "Esc: Back"
        )

    def action_back(self) -> None:
        self.dispatch(lookup(f"{self.view}.back"))

    def on_input_submitted(self) -> None:
        if self.view == "filter":
            self.dispatch(lookup("filter.apply"))

    def on_button_pressed(self, event: Button.Pressed) -> None:
        event.stop()
        if isinstance(event.button, ActionButton):
            self.dispatch(event.button.item)

    def on_option_list_option_selected(self, event: OptionList.OptionSelected) -> None:
        if (
            self.view in ("help", "more")
            and self.active
            and event.option_id
            and not event.option.disabled
        ):
            self.dismiss(Result(lookup(event.option_id)))

    @property
    def active(self) -> bool:
        return self.app.screen is self and (self.compact_quit or not undersized(self.app.size))

    def dispatch(self, item: Action) -> None:
        if not self.active or item.availability(self.bar.context) is not True:
            return
        if item.command == "back":
            self.dismiss()
        elif not self.bar.layout_result.blocked and not confirmation_blocked(self.app.size):
            if item.command == "apply":
                self.dismiss(Result(item, self.query_one(Input).value))
            elif item.command in DECISIONS:
                self.dismiss(Result(item))
            elif item.command == "exit":
                if self.quit_blocked and self.quit_blocked():
                    self.quit_refused = True
                    self.body.update(SESSION_QUIT_BLOCKED)
                    self.present_bar()
                    self.set_focus(self.bar.buttons[0], scroll_visible=False)
                else:
                    self.app.exit()


class Decision(Dialog):
    AUTO_FOCUS = "ActionButton"


class ResizeGuard(ModalScreen[None]):
    BINDINGS: ClassVar[list[BindingType]] = [
        Binding(lookup("guard.quit").binding, "request_quit", show=False)
    ]
    AUTO_FOCUS = ""

    def __init__(self, *, quit_blocked: Callable[[], bool] | None = None) -> None:
        super().__init__(id="guard")
        self.quit_blocked = quit_blocked
        self.message = Static()
        self.bar = ActionBar("guard")

    def compose(self) -> ComposeResult:
        with Vertical(classes="dialog"):
            yield self.message
            yield self.bar

    def on_resize(self) -> None:
        width, height = self.app.size
        self.message.update(
            f"Resize: {width}\u00d7{height}\nMinimum: 80\u00d724\nRecommended: 120\u00d730"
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
            and lookup("guard.quit").availability(self.bar.context)
        ):
            self.app.push_screen(Dialog("quit", compact_quit=True, quit_blocked=self.quit_blocked))
