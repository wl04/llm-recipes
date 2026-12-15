"""Controls for scalar adapter settings with exact, typed choice values."""

import math

from rich.text import Text
from textual.app import ComposeResult
from textual.containers import Vertical
from textual.widgets import Checkbox, Input, Select, Static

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
    def __init__(self, setting: Setting, draft: dict[str, Scalar]) -> None:
        super().__init__()
        self.setting = setting
        self.initial = draft.get(setting.key, setting.default)
        self.choices = setting.choices
        self.control: Input | Checkbox | Select[int] | None = None
        self.caption = Static()
        self.source = "draft" if setting.key in draft else "default"
        self.unsupported = bool(bounds(setting, self.initial))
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

    def value(self) -> Scalar:
        control = self.control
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

    def describe(self, edited: bool) -> None:
        setting = self.setting
        source = "edited" if edited else self.source
        labels = [
            f"{setting.label} {setting.unit} ({source})",
            f"default: {canonical(setting.default)}",
        ]
        if setting.minimum is not None:
            labels.append(f"min: {setting.minimum}")
        if setting.maximum is not None:
            labels.append(f"max: {setting.maximum}")
        if setting.effects:
            labels.append(", ".join(setting.effects))
        if self.unsupported and not edited:
            labels.append(f"Unsupported / retained: {canonical(self.initial)}")
        self.caption.update(Text(plain(" / ".join(labels)) + "\n" + plain(setting.description)))
