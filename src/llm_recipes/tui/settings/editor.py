"""Edit descriptor-backed values locally. Only the caller can persist a returned draft."""

from collections.abc import Callable
from typing import ClassVar

from rich.text import Text
from textual.app import ComposeResult
from textual.binding import BindingType
from textual.containers import Horizontal, Vertical, VerticalScroll
from textual.screen import ModalScreen
from textual.widgets import Button, Collapsible, Static

from llm_recipes.application.contracts import Setting
from llm_recipes.domain.contracts import Options, Problem, Reason, canonical, validate_options
from llm_recipes.tui.components.inventory import plain
from llm_recipes.tui.navigation.dialogs import undersized
from llm_recipes.tui.observations.reads import explain
from llm_recipes.tui.settings.fields import Field, same


class SettingsEditor(ModalScreen[Options]):
    """Return a validated draft on Apply. The synchronous domain validator raises Problem."""

    BINDINGS: ClassVar[list[BindingType]] = [
        ("escape", "back", "Back"),
        ("ctrl+enter", "apply", "Apply draft"),
    ]

    def __init__(
        self, descriptors: tuple[Setting, ...], draft: Options, validate: Callable[[Options], None]
    ) -> None:
        super().__init__(id="settings")
        validate_options(draft)
        self.draft = dict(draft)
        self.validate_draft = validate
        self.descriptors = descriptors
        if len({item.key for item in descriptors}) != len(descriptors):
            raise Problem(Reason.INVALID, "Duplicate setting descriptor")
        self.status = Static(classes="status")
        self.discard = Button("Discard edits", id="settings-discard", compact=True)
        self.discard.display = False

    def compose(self) -> ComposeResult:
        self.fields = {item.key: Field(item, self.draft) for item in self.descriptors}
        with Vertical(classes="dialog"):
            yield Static("Settings / edit draft", classes="title")
            with VerticalScroll():
                for key, value in self.draft.items():
                    if key not in self.fields:
                        text = plain(f"Unsupported / retained: {key} = {canonical(value)}")
                        yield Static(Text(text))
                for field in self.fields.values():
                    if not field.setting.advanced:
                        yield field
                advanced = [field for field in self.fields.values() if field.setting.advanced]
                if advanced:
                    with Collapsible(title="Advanced", collapsed=True):
                        yield from advanced
            yield self.status
            with Horizontal(classes="draft-actions"):
                yield Button("Back", id="settings-back", compact=True)
                yield Button("Apply draft", id="settings-apply", compact=True)
                yield self.discard

    def on_mount(self) -> None:
        self.refresh_fields()

    def on_checkbox_changed(self) -> None:
        self.refresh_fields()

    def on_input_changed(self) -> None:
        self.refresh_fields()

    def on_select_changed(self) -> None:
        self.refresh_fields()

    def refresh_fields(self) -> None:
        self.discard.display = False
        self.status.update("Esc: Back / Ctrl+Enter: Apply draft")
        values = self.draft.copy()
        for key, field in self.fields.items():
            try:
                values[key] = field.value()
            except Problem:
                values.pop(key, None)
            field.describe(key not in values or not same(values[key], field.initial))
        for field in self.fields.values():
            field.display = all(
                key in values and same(values[key], value) for key, value in field.setting.requires
            )

    @property
    def active(self) -> bool:
        return self.app.screen is self and not undersized(self.app.size)

    def action_apply(self) -> None:
        if not self.active:
            return
        values = self.draft.copy()
        try:
            for key, field in self.fields.items():
                value = field.value()
                if field.display or not same(value, field.initial):
                    values[key] = value
            options = tuple(values.items())
            self.validate_draft(options)
        except Problem as error:
            self.status.update(Text(explain(error), no_wrap=True, overflow="ellipsis"))
            return
        self.dismiss(options)

    def action_back(self) -> None:
        if not self.active:
            return
        try:
            dirty = any(not same(field.value(), field.initial) for field in self.fields.values())
        except Problem:
            dirty = True
        if dirty:
            self.discard.display = True
            self.status.update("Unsaved changes. Keep editing or discard edits.")
        else:
            self.dismiss()

    def on_button_pressed(self, event: Button.Pressed) -> None:
        event.stop()
        if event.button.id == "settings-back":
            self.action_back()
        elif event.button.id == "settings-apply":
            self.action_apply()
        elif self.active and event.button is self.discard and self.discard.display:
            self.dismiss()
