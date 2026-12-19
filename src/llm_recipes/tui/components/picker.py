"""Choose an exact candidate from the caller's resource snapshot."""

from typing import ClassVar

from rich.text import Text
from textual.app import ComposeResult
from textual.binding import BindingType
from textual.containers import Horizontal, Vertical
from textual.screen import ModalScreen
from textual.widgets import Button, OptionList, Static
from textual.widgets.option_list import Option

from llm_recipes.application.contracts import Snapshot, Workspace
from llm_recipes.domain.contracts import Problem, Reason
from llm_recipes.tui.components.inventory import Target, plain
from llm_recipes.tui.navigation.dialogs import undersized

HEADINGS = {
    Workspace.MODELS: "Choose model variant",
    Workspace.RUNTIMES: "Choose runtime release",
    Workspace.PROFILES: "Choose replacement profile",
    Workspace.JOBS: "Choose benchmark report",
}


class ResourcePicker(ModalScreen[Target]):
    """Return only a chosen identity. Never resolve a missing selection by position."""

    BINDINGS: ClassVar[list[BindingType]] = [("escape", "back", "Back")]

    def __init__(self, snapshot: Snapshot, selected: Target | None = None) -> None:
        super().__init__(id="picker")
        if snapshot.scope not in HEADINGS:
            raise Problem(Reason.INVALID, "Unsupported selection scope")
        self.heading = HEADINGS[snapshot.scope]
        options: list[Option] = []
        self.targets: list[Target | None] = []
        if snapshot.problem or not snapshot.fresh or not snapshot.store:
            reason = snapshot.problem or "refresh to inspect"
            options.append(Option(Text(f"Inspection unavailable: {reason}"), disabled=True))
        else:
            for row in snapshot.rows:
                label = f"{row.label} / {row.state} / {row.summary}"
                identity = f"{row.key} / revision: {row.revision}"
                options.append(Option(Text(f"{plain(label)}\n{plain(identity)}")))
                self.targets.append(Target(snapshot.store, row.key, row.revision))
            if selected and selected not in self.targets:
                options.insert(0, Option(Text(f"Selection unavailable: {plain(selected.key)}")))
                self.targets.insert(0, None)
            if not options:
                options.append(Option(Text(f"No {snapshot.scope}"), disabled=True))
        self.initial = self.targets.index(selected) if selected in self.targets else 0
        self.choices = OptionList(*options, markup=False, compact=True)

    def compose(self) -> ComposeResult:
        with Vertical(classes="dialog"):
            yield Static(self.heading, classes="title")
            yield self.choices
            yield Static("Arrows: select / Enter: choose / Esc: Back", classes="status")
            with Horizontal(classes="draft-actions"):
                yield Button("Back", id="picker-back", compact=True)
                yield Button("Choose", id="picker-choose", compact=True, disabled=not self.targets)

    def on_mount(self) -> None:
        if self.targets:
            self.choices.highlighted = self.initial
        self.set_focus(self.choices)

    def on_option_list_option_selected(self, event: OptionList.OptionSelected) -> None:
        if (
            event.option_list is self.choices
            and 0 <= event.option_index < self.choices.option_count
            and self.choices.get_option_at_index(event.option_index) is event.option
            and not event.option.disabled
        ):
            self.choose(event.option_index)

    def choose(self, index: int | None) -> None:
        if not self.active or index is None or not 0 <= index < len(self.targets):
            return
        if target := self.targets[index]:
            self.dismiss(target)

    def on_button_pressed(self, event: Button.Pressed) -> None:
        event.stop()
        if event.button.id == "picker-back":
            self.action_back()
        elif event.button.id == "picker-choose":
            self.choose(self.choices.highlighted)

    @property
    def active(self) -> bool:
        return self.app.screen is self and not undersized(self.app.size)

    def action_back(self) -> None:
        if self.active:
            self.dismiss()
