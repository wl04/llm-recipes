"""Controls for scalar adapter settings with exact, typed choice values."""

import math

from rich.text import Text
from textual.app import ComposeResult
from textual.containers import Vertical
from textual.widgets import Button, Checkbox, Input, Select, Static

from llm_recipes.application.contracts import Setting
from llm_recipes.domain.contracts import Problem, Reason, Scalar, canonical
from llm_recipes.tui.components.inventory import plain


def same(left: Scalar, right: Scalar) -> bool:
    return type(left) is type(right) and left == right


def bounds(setting: Setting, value: Scalar) -> str:
    if isinstance(value, int | float):
        if setting.minimum is not None and value < setting.minimum:
            return f"Minimum: {setting.minimum}"
        if setting.maximum is not None and value > setting.maximum:
            return f"Maximum: {setting.maximum}"
        if setting.multiple_of and value % setting.multiple_of:
            return f"Multiple of {setting.multiple_of} required"
    return ""


class Field(Vertical):
    def __init__(self, setting: Setting, draft: dict[str, Scalar], *, inactive: str = "") -> None:
        super().__init__()
        self.setting = setting
        self.initial = draft.get(setting.key, setting.default)
        self.choices = setting.choices
        self.control: Input | Checkbox | Select[int] | None = None
        self.caption = Static()
        self.reset_button = Button("Reset this value", classes="setting-reset", compact=True)
        self.reset_button.display = False
        self._explicit = setting.key in draft
        self.inactive = inactive
        self.unsupported = bool(bounds(setting, self.initial))
        if inactive:
            return
        if self.choices and setting.kind in ("choice", "str", "int", "float", "bool"):
            index = next((i for i, v in enumerate(self.choices) if same(v, self.initial)), None)
            if index is None:
                self.unsupported = True
                index = len(self.choices)
                self.choices = (*self.choices, self.initial)
            self.control = Select[int](
                ((Text(canonical(v)), i) for i, v in enumerate(self.choices)),
                allow_blank=False,
                value=index,
            )
        elif setting.kind == "bool" and isinstance(self.initial, bool):
            self.control = Checkbox("Enabled", value=self.initial, compact=True)
        elif (
            (setting.kind == "int" and type(self.initial) is int)
            or (setting.kind == "float" and type(self.initial) is float)
            or (
                setting.kind == "str"
                and isinstance(self.initial, str)
                and plain(self.initial) == self.initial
            )
        ):
            self.control = Input(value=str(self.initial), compact=True)
        else:
            self.unsupported = True

    def compose(self) -> ComposeResult:
        yield self.caption
        if self.control is not None:
            yield self.control
        yield self.reset_button

    def set_default(self) -> None:
        control = self.control
        default = self.setting.default
        if isinstance(control, Checkbox) and isinstance(default, bool):
            with control.prevent(Checkbox.Changed):
                control.value = default
        elif isinstance(control, Input):
            with control.prevent(Input.Changed):
                control.value = str(default)
        elif isinstance(control, Select):
            for index, choice in enumerate(self.choices):
                if same(choice, default):
                    with control.prevent(Select.Changed):
                        control.value = index
                    break
        self._explicit = False

    def overridden(self, value: Scalar) -> bool:
        return self._explicit or not same(value, self.setting.default)

    def value(self) -> Scalar:
        control = self.control
        if control is None:
            return self.initial if self._explicit else self.setting.default
        if isinstance(control, Checkbox):
            return control.value
        if isinstance(control, Select) and isinstance(control.value, int):
            return self.choices[control.value]
        if not isinstance(control, Input) or control.value == str(self.initial):
            return self.initial
        if self.setting.kind == "str":
            return control.value
        try:
            number = int(control.value) if self.setting.kind == "int" else float(control.value)
            if isinstance(number, float) and not math.isfinite(number):
                raise ValueError
        except ValueError as error:
            raise Problem(
                Reason.INVALID, f"{self.setting.label}: expected {self.setting.kind}"
            ) from error
        if reason := bounds(self.setting, number):
            raise Problem(Reason.INVALID, f"{self.setting.label}: {reason}")
        return number

    def describe(self, value: Scalar, overridden: bool, problems: list[str]) -> None:
        setting = self.setting
        source = "default"
        if overridden:
            source = "draft" if self._explicit and same(value, self.initial) else "edited"
        labels = [
            f"{setting.label} {setting.unit} ({source})",
            f"default: {canonical(setting.default)}",
        ]
        if setting.minimum is not None:
            labels.append(f"min: {setting.minimum}")
        if setting.maximum is not None:
            labels.append(f"max: {setting.maximum}")
        if setting.multiple_of is not None:
            labels.append(f"multiple of {setting.multiple_of}")
        if setting.effects:
            labels.append(", ".join(setting.effects))
        if self.inactive:
            labels.append(f"Inactive / retained: {canonical(value)} / {self.inactive}")
        elif self.unsupported and source == "draft":
            labels.append(f"Unsupported / retained: {canonical(self.initial)}")
        lines = (" / ".join(labels), *problems, setting.description)
        self.caption.update(Text("\n".join(plain(line) for line in lines)))
        self.reset_button.display = overridden or bool(problems)
