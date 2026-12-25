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
from llm_recipes.domain.contracts import (
    Options,
    Problem,
    Reason,
    Scalar,
    canonical,
    validate_options,
)
from llm_recipes.tui.components.inventory import plain
from llm_recipes.tui.navigation.dialogs import undersized
from llm_recipes.tui.observations.reads import explain
from llm_recipes.tui.settings.fields import Field, same


def unmet_requirements(setting: Setting, values: dict[str, Scalar]) -> Options:
    return tuple(
        (key, required)
        for key, required in setting.requires
        if key not in values or not same(values[key], required)
    )


class SettingsEditor(ModalScreen[Options]):
    """Return a validated draft on Apply. The synchronous domain validator raises Problem."""

    BINDINGS: ClassVar[list[BindingType]] = [("escape", "back", "Back")]

    def __init__(
        self,
        descriptors: tuple[Setting, ...],
        draft: Options,
        validate: Callable[[Options], None],
        *,
        inline: frozenset[str] = frozenset(),
        conversion: bool | None = None,
    ) -> None:
        super().__init__(id="settings")
        validate_options(draft)
        self.draft = dict(draft)
        self.validate_draft = validate
        self.descriptors = {item.key: item for item in descriptors}
        if len(self.descriptors) != len(descriptors):
            raise Problem(Reason.INVALID, "Duplicate setting descriptor")
        self.inline = inline
        self.conversion = conversion
        self.unknown: dict[Button, tuple[str, Vertical]] = {}
        self.removed: set[str] = set()
        self.empty = Static("No advanced settings apply. Edit the supported values in the profile.")
        self.status = Static(classes="status")
        self.discard = Button("Discard edits", id="settings-discard", compact=True)
        self.discard.display = False

    def compose(self) -> ComposeResult:
        self.fields: dict[str, Field] = {}
        for key, item in self.descriptors.items():
            if key in self.inline:
                continue
            inactive = ""
            if key == "draft_bits" and self.conversion is not True:
                if self.conversion is False:
                    inactive = "Native EXL3 drafts need no conversion."
                elif self.inline:
                    inactive = (
                        "Conversion requires a matching unquantized draft."
                        if self.draft.get("draft")
                        else "Draft model is off. Reset only this value or go Back to enable it."
                    )
            if not inactive or key in self.draft:
                self.fields[key] = Field(item, self.draft, inactive=inactive)
        with Vertical(classes="dialog"):
            yield Static("Settings / edit draft", classes="title")
            with VerticalScroll():
                for key, value in self.draft.items():
                    if key not in self.descriptors and key not in self.inline:
                        text = plain(f"Unsupported / retained: {key} = {canonical(value)} (draft)")
                        reset = Button("Reset this value", classes="setting-reset", compact=True)
                        row = Vertical(Static(Text(text)), reset)
                        self.unknown[reset] = (key, row)
                        row.styles.height = "auto"
                        yield row
                yield self.empty
                advanced = []
                for field in self.fields.values():
                    if field.setting.advanced and not self.inline:
                        advanced.append(field)
                    else:
                        yield field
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
        self.status.update("Esc: Back / Focus Apply draft and press Enter")
        self.render_fields(*self.read_fields())

    def read_fields(self) -> tuple[dict[str, Scalar], dict[str, Problem]]:
        values = {
            key: self.draft.get(key, setting.default)
            for key, setting in self.descriptors.items()
            if key in self.inline
        }
        errors: dict[str, Problem] = {}
        for key, field in self.fields.items():
            try:
                values[key] = field.value()
            except Problem as error:
                errors[key] = error
        return values, errors

    def render_fields(self, values: dict[str, Scalar], errors: dict[str, Problem]) -> None:
        for key, field in self.fields.items():
            missing = unmet_requirements(field.setting, values)
            value = values.get(key)
            overridden = key not in values or field.overridden(value)
            problems = [self.requirement_label(*item) for item in missing] if overridden else []
            if (error := errors.get(key)) is not None:
                problems.append(explain(error))
            field.display = (not missing and not field.inactive) or overridden or bool(problems)
            field.describe(value, overridden, problems)
        self.empty.display = len(self.unknown) == len(self.removed) and not any(
            field.display for field in self.fields.values()
        )

    def requirement_label(self, key: str, required: Scalar) -> str:
        controller = self.descriptors.get(key)
        label = controller.label if controller else key
        if isinstance(required, bool):
            value = "Enabled" if required else "Disabled"
        else:
            value = canonical(required)
        return f"Requires {label}: {value}"

    @property
    def active(self) -> bool:
        return self.app.screen is self and not undersized(self.app.size)

    def action_apply(self) -> None:
        if not self.active:
            return
        values, errors = self.read_fields()
        if errors:
            self.show_problem(self.fields[next(iter(errors))], values, errors)
            return

        overrides = {key: value for key, value in self.draft.items() if key not in self.removed}
        for key, field in self.fields.items():
            if field.overridden(values[key]):
                overrides[key] = values[key]
            else:
                overrides.pop(key, None)
        options = tuple(overrides.items())
        try:
            self.validate_draft(options)
        except Problem as error:
            if (failed_field := self.fields.get(error.resource)) is not None:
                self.show_problem(failed_field, values, {error.resource: error})
            else:
                self.status.update(Text(explain(error), no_wrap=True, overflow="ellipsis"))
            return
        self.dismiss(options)

    def show_problem(
        self, field: Field, values: dict[str, Scalar], errors: dict[str, Problem]
    ) -> None:
        self.render_fields(values, errors)
        self.status.update("Fix the indicated setting, then Apply draft.")
        if field.setting.advanced and not self.inline:
            advanced = self.query_one(Collapsible)
            advanced.collapsed = False
            # Queue field focus after the section's own scroll request.
            advanced.call_after_refresh(self.focus_problem, field)
        else:
            self.call_after_refresh(self.focus_problem, field)

    def problem_action_available(self, field: Field) -> bool:
        return (
            self.active
            and field.display
            and field.reset_button.display
            and (
                bool(self.inline)
                or not field.setting.advanced
                or not self.query_one(Collapsible).collapsed
            )
        )

    def focus_problem(self, field: Field) -> None:
        if self.problem_action_available(field):
            self.set_focus(field.control or field.reset_button, scroll_visible=False)
            field.scroll_visible(animate=False, top=True)

    def reset_field(self, field: Field) -> None:
        if not self.problem_action_available(field):
            return
        field.set_default()
        self.refresh_fields()
        if field.display and field.control is not None:
            self.set_focus(field.control)
        else:
            self.set_focus(self.query_one("#settings-apply", Button))

    @property
    def has_changes(self) -> bool:
        try:
            for key, field in self.fields.items():
                value = field.value()
                if not same(value, field.initial) or field.overridden(value) != (key in self.draft):
                    return True
            return bool(self.removed)
        except Problem:
            return True

    def action_back(self) -> None:
        if not self.active:
            return
        if self.has_changes:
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
        elif self.active and event.button in self.unknown:
            key, row = self.unknown[event.button]
            if key not in self.removed:
                self.removed.add(key)
                row.display = False
                self.refresh_fields()
                self.set_focus(self.query_one("#settings-apply", Button))
        elif isinstance(field := event.button.parent, Field) and event.button is field.reset_button:
            self.reset_field(field)
