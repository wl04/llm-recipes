"""Compact controls for the common settings in the profile draft."""

from rich.text import Text
from textual.app import ComposeResult
from textual.containers import Horizontal
from textual.widgets import Button, Checkbox, Input, Select, Static

from llm_recipes.application.contracts import Setting
from llm_recipes.domain.contracts import Scalar, canonical
from llm_recipes.tui.components.inventory import plain
from llm_recipes.tui.settings.fields import same

INLINE = frozenset({"context", "vision", "mtp", "cache_bits", "draft"})


def origin(key: str, values: dict[str, Scalar], saved: dict[str, Scalar]) -> str:
    if key not in values:
        return "Default"
    if key in saved and same(values[key], saved[key]):
        return "Saved"
    return "Draft"


class NativeRow(Horizontal):
    DEFAULT_CSS = """
    NativeRow { height: 1; }
    NativeRow Static { width: 1fr; height: 1; }
    NativeRow Checkbox { width: 17; }
    NativeRow Button { min-width: 7; width: auto; margin-left: 1; }
    NativeRow Input { width: 1fr; }
    NativeRow Select { width: 13; }
    NativeRow Select:focus SelectCurrent, NativeRow Button:focus {
        background: $primary; background-tint: transparent;
        color: $launcher-on-focus; text-style: bold;
    }
    Screen:nocolor NativeRow Select:focus SelectCurrent,
    Screen:nocolor NativeRow Button:focus { text-style: reverse bold; }
    NativeRow .setting-label { width: 10; }
    NativeRow .setting-unit { width: 16; }
    NativeRow .cache-label { width: 20; }
    """

    def __init__(self, key: str, label: str, picker: str = "") -> None:
        super().__init__(classes="entry" if key == "context" else "")
        self.key = key
        self.caption = label
        self.source = Static()
        self.reset = Button("Reset", compact=True)
        self.picker = Button(picker, compact=True) if picker else None
        identifier = "profile-" + key.replace("_", "-")
        self.control: Input | Checkbox | Select[int]
        if key == "context":
            self.control = Input(id=identifier, compact=True, max_length=9)
        elif key == "cache_bits":
            self.control = Select[int](
                [("Checking…", -1)], id=identifier, compact=True, allow_blank=False
            )
        else:
            self.control = Checkbox(label, id=identifier, compact=True)
        self.display = key == "context"
        self.choices: tuple[Scalar, ...] = ()

    def compose(self) -> ComposeResult:
        if isinstance(self.control, Input):
            yield Static(self.caption, classes="setting-label")
            self.source.add_class("setting-unit")
        elif isinstance(self.control, Select):
            yield Static(self.caption, classes="cache-label")
        yield self.control
        yield self.source
        if self.picker:
            yield self.picker
        yield self.reset

    def on_descendant_focus(self) -> None:
        if isinstance(self.control, Checkbox) and self.control.has_focus and self.app.no_color:
            self.control.label = Text(self.caption, style="bold reverse")

    def on_descendant_blur(self) -> None:
        if isinstance(self.control, Checkbox) and self.app.no_color:
            self.control.label = self.caption

    def show_value(self, setting: Setting, value: Scalar, source: str) -> None:
        self.display = True
        self.reset.display = source != "Default"
        control = self.control
        if isinstance(control, Input):
            source = f" tokens · {source}"
        elif isinstance(control, Checkbox):
            with control.prevent(Checkbox.Changed):
                control.value = value is True
            if not isinstance(value, bool):
                source = f"Invalid: {plain(canonical(value))}"
            else:
                source = f"{'On' if value else 'Off'} · {source}"
        else:
            with control.prevent(Select.Changed):
                choices = setting.choices
                index = next((i for i, v in enumerate(choices) if same(value, v)), None)
                if index is None:
                    index = len(choices)
                    choices = (*choices, value)
                if self.choices != choices:
                    self.choices = choices
                    control.set_options(
                        (
                            f"{choice} {setting.unit}"
                            if i < len(setting.choices)
                            else f"Invalid: {plain(canonical(choice))}",
                            i,
                        )
                        for i, choice in enumerate(choices)
                    )
                control.value = index
        self.source.update(Text(source))
