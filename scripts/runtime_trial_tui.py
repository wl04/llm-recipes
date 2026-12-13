"""Read-only dashboard handoff to the scoped runtime trial commands."""

import shlex
from pathlib import Path
from subprocess import SubprocessError
from typing import ClassVar

from paths import data_home
from runtime_build_jobs import BuildScope
from runtime_trial_status import TrialHandoff, inspect_trial_handoff, trial_recipes
from textual import on, work
from textual.app import ComposeResult
from textual.containers import Grid, VerticalScroll
from textual.screen import ModalScreen
from textual.widgets import Button, Input, Label, Select, Static

_HANDOFF_ERRORS = (OSError, ValueError, RuntimeError, SubprocessError, KeyError, TypeError)
_INSTRUCTIONS = "Choose a recipe and data root, then Check. Commands run only in your terminal."


def _commands(report: TrialHandoff | None) -> dict[str, tuple[str, tuple[str, ...] | None]]:
    return {
        "prepare": ("Prepare preview", report.prepare_command if report else None),
        "verify": ("Verify or resume", report.verify_command if report else None),
        "adopt": (
            "Adopt locally (changes this recipe's runtime selection)",
            report.adopt_command if report else None,
        ),
    }


class RuntimeTrialScreen(ModalScreen[None]):
    """Show scoped prerequisites and commands without running trial actions."""

    BINDINGS: ClassVar = [("escape", "close", "Close")]
    CSS = """
    RuntimeTrialScreen { align: center middle; }
    #runtime-trial-dialog { width: 94%; height: 94%; border: round $accent; padding: 0 1; }
    #runtime-trial-actions { grid-size: 2; grid-rows: 1; grid-gutter: 0 1; height: auto; }
    #runtime-trial-actions Button { width: 100%; min-width: 0; }
    #runtime-trial-detail { margin-top: 1; }
    """

    def __init__(self, scope: BuildScope, identifier: str, candidate: str) -> None:
        super().__init__()
        self.scope = scope
        self.identifier = identifier
        self.candidate = candidate
        self._recipes_loaded = False
        self._revision = 0
        self._checking = False
        self._reviewed: tuple[tuple[str, str], TrialHandoff] | None = None

    def compose(self) -> ComposeResult:
        with VerticalScroll(id="runtime-trial-dialog"):
            yield Static(f"Verify with a recipe · {self.candidate}", markup=False)
            yield Label("Recipe")
            yield Select[str](
                [], prompt="Choose a compatible recipe", id="runtime-trial-recipe", compact=True
            )
            yield Label("Data root")
            yield Input(str(data_home()), id="runtime-trial-root", compact=True)
            with Grid(id="runtime-trial-actions"):
                yield Button("Check", id="runtime-trial-check", compact=True, disabled=True)
                yield Button("Close", id="runtime-trial-close", compact=True)
                yield Button(
                    "Copy Prepare", id="runtime-trial-prepare", compact=True, disabled=True
                )
                yield Button("Copy Verify", id="runtime-trial-verify", compact=True, disabled=True)
                yield Button("Copy Adopt", id="runtime-trial-adopt", compact=True, disabled=True)
            yield Static(
                "Finding compatible installed recipes…", id="runtime-trial-detail", markup=False
            )

    def on_mount(self) -> None:
        self._load_recipes()

    def action_close(self) -> None:
        self.dismiss()

    @work(thread=True)
    def _load_recipes(self) -> None:
        try:
            recipes = trial_recipes(self.scope.prefix / "app", self.scope, self.identifier)
        except _HANDOFF_ERRORS as error:
            self.app.call_from_thread(self._show_recipes, (), str(error))
        else:
            self.app.call_from_thread(self._show_recipes, recipes)

    def _show_recipes(self, recipes: tuple[str, ...], error: str = "") -> None:
        if not self.is_active:
            return
        recipe = self.query_one("#runtime-trial-recipe", Select)
        recipe.set_options([(name, name) for name in recipes])
        recipe.disabled = not recipes
        if len(recipes) == 1:
            recipe.value = recipes[0]
        self._recipes_loaded = bool(recipes)
        self._show(error or (_INSTRUCTIONS if recipes else "No compatible installed recipes."))

    def _inputs(self) -> tuple[str, str] | None:
        recipe = self.query_one("#runtime-trial-recipe", Select).value
        models = self.query_one("#runtime-trial-root", Input).value
        return (recipe, models) if isinstance(recipe, str) and models.strip() else None

    @on(Select.Changed, "#runtime-trial-recipe")
    @on(Input.Changed, "#runtime-trial-root")
    def _inputs_changed(self) -> None:
        self._revision += 1
        self._checking = False
        self._reviewed = None
        if self._recipes_loaded:
            self._show(_INSTRUCTIONS)

    def on_button_pressed(self, event: Button.Pressed) -> None:
        action = event.button.id
        if action == "runtime-trial-close":
            self.action_close()
        elif action == "runtime-trial-check":
            self._check()
        elif self._reviewed is not None:
            key, report = self._reviewed
            if self._inputs() != key:
                return
            for command_id, (label, argv) in _commands(report).items():
                if action == f"runtime-trial-{command_id}" and argv is not None:
                    self.app.copy_to_clipboard(shlex.join(argv))
                    self.notify(f"{label} command copied.")
                    return

    def _check(self) -> None:
        if self._checking or not self._recipes_loaded or (key := self._inputs()) is None:
            return
        self._revision += 1
        self._checking = True
        self._reviewed = None
        self._show("Checking the chosen recipe and data root…")
        self._inspect(self._revision, key)

    @work(thread=True)
    def _inspect(self, revision: int, key: tuple[str, str]) -> None:
        recipe, models = key
        try:
            report = inspect_trial_handoff(
                self.scope.prefix / "app", self.scope, self.identifier, recipe, Path(models)
            )
        except _HANDOFF_ERRORS as error:
            self.app.call_from_thread(self._inspected, revision, key, None, str(error))
        else:
            self.app.call_from_thread(self._inspected, revision, key, report)

    def _inspected(
        self,
        revision: int,
        key: tuple[str, str],
        report: TrialHandoff | None,
        error: str = "",
    ) -> None:
        if not self.is_active or revision != self._revision or self._inputs() != key:
            return
        self._checking = False
        if report is None:
            self._show(error)
            return
        self._reviewed = (key, report)
        sections = [report.status]
        if report.prerequisites:
            checklist = "\n".join(f"• {item}" for item in report.prerequisites)
            sections.append(f"Prerequisites:\n{checklist}")
        commands = [
            f"{label}:\n{shlex.join(argv)}" for label, argv in _commands(report).values() if argv
        ]
        if commands:
            sections += ["Run the command in a terminal, then Check again.", *commands]
        self._show("\n\n".join(sections))

    def _show(self, message: str) -> None:
        self.query_one("#runtime-trial-detail", Static).update(message)
        self.query_one("#runtime-trial-check", Button).disabled = (
            self._checking or not self._recipes_loaded or self._inputs() is None
        )
        report = self._reviewed[1] if self._reviewed is not None else None
        for command_id, (_, argv) in _commands(report).items():
            self.query_one(f"#runtime-trial-{command_id}", Button).disabled = argv is None
