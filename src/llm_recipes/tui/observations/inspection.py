"""Modal inspection: scoped refresh and foreground access, never implicit commands."""

from collections.abc import Callable
from typing import ClassVar

from rich.text import Text
from textual.binding import Binding, BindingType
from textual.keys import key_to_character
from textual.widgets import Input

from llm_recipes.domain.contracts import Problem, Reason
from llm_recipes.tui.components.bar import ActionButton
from llm_recipes.tui.navigation.controls import ControlsOrigin, ControlsOverlay
from llm_recipes.tui.navigation.dialogs import Dialog, QuitRequested, Result
from llm_recipes.tui.navigation.registry import Action, Context, lookup, owned
from llm_recipes.tui.observations.reads import Reads, explain


def bindings(view: str) -> list[BindingType]:
    return [
        Binding(key, f"inspect_action('{item.id}', '{key}')", item.label, show=False)
        for item in owned(view)
        if item.binding and item.command != "back"
        for key in item.keys
    ]


class Inspection[T](Dialog):
    BINDINGS: ClassVar[list[BindingType]] = []

    def __init__(
        self,
        view: str,
        reads: Reads,
        offline: bool,
        query: Callable[[], T],
        show_result: Callable[[T], None],
        *,
        screen_id: str | None = None,
    ) -> None:
        super().__init__(view, screen_id=screen_id)
        self.reads = reads
        self.offline = offline
        self.query_result = query
        self.show_result = show_result
        self.message = "Inspecting…"
        self.tone = "normal"
        self.context = Context(view)
        self.pending = False
        self.return_focus: ActionButton | None = None

    @property
    def polling(self) -> bool:
        return False

    def on_mount(self) -> None:
        self.reload()

    def reload(self, *, manual: bool = False) -> None:
        if self.active and not self.pending:
            self.reads.start(self.query_result, self.receive, manual=manual)

    def receive(self, result: T | Problem) -> None:
        if not self.active:
            return
        if isinstance(result, Problem):
            self.present(
                explain(result),
                "Inspection unavailable",
                "failed",
                interactive=result.reason == Reason.INTERACTIVE,
            )
        else:
            self.show_result(result)
        if self.active and self.return_focus:
            button, self.return_focus = self.return_focus, None
            if self.focused is self.bar.buttons[0] and button.display and not button.disabled:
                self.set_focus(button, scroll_visible=False)

    def present(
        self,
        text: str | Text,
        message: str,
        tone: str = "normal",
        *,
        interactive: bool = False,
        actions: tuple[str, ...] = (),
        disabled_reasons: tuple[tuple[str, str], ...] = (),
    ) -> None:
        self.body.update(Text(text) if isinstance(text, str) else text)
        self.context = Context(
            self.view,
            interactive=interactive and self.reads.authenticate is not None,
            actions=actions,
            disabled_reasons=disabled_reasons,
        )
        self.message = message
        self.tone = tone
        if isinstance(self.focused, ActionButton) and not self.focused.item.availability(
            self.context
        ):
            self.set_focus(self.bar.buttons[0], scroll_visible=False)
        self.present_bar()
        self.refresh_bindings()

    def present_bar(self) -> None:
        prefix = "Offline / " if self.offline else ""
        self.bar.present(self.context, prefix + self.message, self.tone)

    def check_action(self, action: str, parameters: tuple[object, ...]) -> bool | None:
        if action == "inspect_action":
            if len(parameters) != 2:
                return False
            if isinstance(self.focused, Input):
                key = str(parameters[1])
                if key_to_character(key) is not None:
                    return False
            return self.active and lookup(str(parameters[0])).availability(self.context)
        return super().check_action(action, parameters)

    def action_inspect_action(self, identifier: str, _key: str) -> None:
        self.dispatch(lookup(identifier))

    def dispatch(self, item: Action) -> None:
        if not self.active or not item.availability(self.context):
            return
        if item.command == "back":
            self.reads.stop()
            self.dismiss()
        elif item.destination == "quit" and not self.pending:
            self.post_message(QuitRequested(self))
        elif item.destination in ("more", "help"):
            overflow = self.bar.layout_result.overflow
            if item.destination == "help" or overflow:
                self.open_controls(
                    ControlsOverlay(
                        "more" if item.destination == "more" else "help",
                        self.controls_origin,
                        self.context,
                        overflow=overflow,
                        typing=isinstance(self.focused, Input),
                    )
                )
        elif item.command == "refresh":
            self.reload(manual=True)
        elif item.command == "authenticate":
            self.reads.stop()
            error = self.reads.challenge()
            if self.active and error:
                self.message, self.tone = error, "failed"
                self.present_bar()
            elif self.active and item.availability(self.context):
                self.reload()

    @property
    def controls_origin(self) -> ControlsOrigin:
        return ControlsOrigin(self.view.replace("_", " ").capitalize(), self.message)

    def open_controls(self, dialog: Dialog) -> None:
        focus = self.focused
        self.reads.stop()

        def restore(result: Result | None) -> None:
            if self.active and focus and focus.is_mounted and focus.display and not focus.disabled:
                self.set_focus(focus, scroll_visible=False)
            self.restore(result)

        self.app.push_screen(dialog, restore)

    def restore(self, result: Result | None) -> None:
        if result:
            self.dispatch(result.action)
        else:
            self.reload()
