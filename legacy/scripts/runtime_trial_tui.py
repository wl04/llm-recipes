"""Read-only verification controls for a completed runtime build."""

import shlex
from dataclasses import dataclass
from pathlib import Path
from subprocess import SubprocessError
from tarfile import TarError
from typing import Literal

from paths import data_home
from runtime_build_jobs import BuildScope
from runtime_build_plan import BuildInstallationError
from runtime_trial_run_tui import TrialOperation
from runtime_trial_status import (
    TrialHandoff,
    TrialImageReview,
    inspect_trial_handoff,
    trial_recipes,
)
from textual import on, work
from textual.app import ComposeResult
from textual.containers import Horizontal, Vertical
from textual.message import Message
from textual.widgets import Button, Collapsible, Input, Label, Select, Static

_HANDOFF_ERRORS = (
    OSError,
    ValueError,
    RuntimeError,
    SubprocessError,
    TarError,
    KeyError,
    TypeError,
)
_Recovery = Literal["build", "recipes"]
_Inputs = tuple[str, str]


@dataclass(frozen=True)
class TrialAction:
    kind: Literal["prepare"] | TrialOperation
    data_root: Path
    argv: tuple[str, ...]
    existing_image: TrialImageReview | None = None

    @property
    def label(self) -> str:
        if self.kind == "attach" and self.existing_image is not None:
            return "Verify existing image"
        return {
            "prepare": "Review preparation",
            "attach": "Verify recipe",
            "resume": "Resume verification",
            "adopt": "Use for this recipe",
        }[self.kind]


def _next_action(report: TrialHandoff) -> TrialAction | None:
    if report.data_root is None:
        return None
    if report.prepare_command:
        return TrialAction("prepare", report.data_root, report.prepare_command)
    if report.adopt_command:
        return TrialAction("adopt", report.data_root, report.adopt_command, report.existing_image)
    if report.verify_command:
        kind: TrialOperation = "resume" if report.verify_command[-1] == "resume" else "attach"
        return TrialAction(kind, report.data_root, report.verify_command, report.existing_image)
    return None


class RuntimeTrialView(Vertical):
    """Present the next verification action; never execute a trial command."""

    DEFAULT_CSS = """
    RuntimeTrialView { height: auto; }
    #runtime-trial-heading { text-style: bold; color: $accent; }
    #runtime-trial-status { text-style: bold; }
    .trial-row, #runtime-trial-actions { height: 1; }
    .trial-row Label { width: 11; }
    .trial-row Select, .trial-row Static, .trial-row Input { width: 1fr; }
    #runtime-trial-actions Button, #runtime-trial-scope Button { min-width: 0; margin-right: 1; }
    #runtime-trial-diagnostics { border: none; padding: 0; }
    """

    class Recover(Message):
        def __init__(self, identifier: str, target: _Recovery) -> None:
            super().__init__()
            self.identifier = identifier
            self.target: _Recovery = target

    class Perform(Message):
        def __init__(self, identifier: str, inputs: _Inputs, action: TrialAction) -> None:
            super().__init__()
            self.identifier = identifier
            self.recipe, self.requested_root = inputs
            self.action = action

    def __init__(self, scope: BuildScope) -> None:
        super().__init__()
        self.scope = scope
        self._identifier: str | None = None
        self._recipe_options: tuple[str, ...] = ()
        self._root = str(data_home())
        self._loading = False
        self._catalog_revision = 0
        self._revision = 0
        self._inspected_inputs: _Inputs | None = None
        self._action: TrialAction | None = None
        self._preparation: TrialAction | None = None
        self._recovery: _Recovery | None = None

    def compose(self) -> ComposeResult:
        yield Static("Recipe verification", id="runtime-trial-heading")
        with Horizontal(id="runtime-trial-recipe-row", classes="trial-row"):
            yield Label("Recipe")
            yield Static("", id="runtime-trial-recipe-name", markup=False)
            yield Select[str]([], prompt="Choose a recipe", id="runtime-trial-recipe", compact=True)
        with Horizontal(id="runtime-trial-scope", classes="trial-row"):
            yield Label("Data root")
            yield Static("", id="runtime-trial-root-summary", markup=False)
            yield Input(self._root, id="runtime-trial-root", compact=True)
            yield Button("Change", id="runtime-trial-change-root", compact=True)
        yield Static("", id="runtime-trial-status", markup=False)
        yield Static("", id="runtime-trial-blockers", markup=False)
        with Horizontal(id="runtime-trial-actions"):
            primary = Button("", id="runtime-trial-primary", compact=True, variant="primary")
            primary.display = False
            yield primary
            yield Button("Preparation…", id="runtime-trial-prepare", compact=True)
            yield Button("Refresh check", id="runtime-trial-refresh", compact=True)
        with Collapsible(title="Verification details", id="runtime-trial-diagnostics"):
            yield Static("", id="runtime-trial-error", markup=False)

    def set_build(self, identifier: str | None) -> None:
        if self._identifier == identifier:
            return
        self._identifier = identifier
        self.display = identifier is not None
        self._recipe_options = ()
        self.query_one("#runtime-trial-recipe", Select).set_options([])
        self._root = str(data_home())
        self.refresh_check()

    def refresh_check(self) -> None:
        self._catalog_revision += 1
        self._revision += 1
        self._inspected_inputs = None
        self._loading = self._identifier is not None
        self._hide_recipe_inputs()
        self._show("Finding recipes for this build…" if self._loading else "")
        if self._identifier is not None:
            self._load_recipes(self._identifier, self._catalog_revision)

    def _hide_recipe_inputs(self) -> None:
        for selector in (
            "#runtime-trial-recipe-row",
            "#runtime-trial-recipe",
            "#runtime-trial-scope",
            "#runtime-trial-root",
        ):
            self.query_one(selector).display = False

    @work(thread=True)
    def _load_recipes(self, identifier: str, revision: int) -> None:
        try:
            recipes = trial_recipes(self.scope.prefix / "app", self.scope, identifier)
        except _HANDOFF_ERRORS as error:
            self.app.call_from_thread(self._recipes_loaded, revision, (), error)
        else:
            self.app.call_from_thread(self._recipes_loaded, revision, recipes)

    def _recipes_loaded(
        self, revision: int, recipes: tuple[str, ...], error: Exception | None = None
    ) -> None:
        if not self.is_mounted or revision != self._catalog_revision:
            return
        self._loading = False
        self._recipe_options = recipes
        if isinstance(error, BuildInstallationError):
            self._show_installation_blocker(error)
            return
        if error is not None:
            self._show(
                "Verification blocked: could not inspect installed recipes.", diagnostics=str(error)
            )
            return
        if not recipes:
            self._show("No installed recipes use this runtime family.", recovery="recipes")
            return

        recipe = self.query_one("#runtime-trial-recipe", Select)
        previous = recipe.value
        recipe.set_options([(name, name) for name in recipes])
        if len(recipes) == 1:
            recipe.value = recipes[0]
        elif previous in recipes:
            recipe.value = previous
        recipe.display = len(recipes) > 1
        selected = self.query_one("#runtime-trial-recipe-name", Static)
        selected.display = not recipe.display
        if selected.display:
            selected.update(recipes[0])
            selected.tooltip = recipes[0]
        self.query_one("#runtime-trial-recipe-row").display = True
        self._update_root_summary()
        self.query_one("#runtime-trial-scope").display = True
        self._check()

    def _show_installation_blocker(self, error: BuildInstallationError) -> None:
        self._recipe_options = ()
        self._hide_recipe_inputs()
        summary = f"Verification blocked: {error.summary}"
        if error.can_review_build:
            summary += " Open build setup to review a fresh build."
        self._show(
            summary,
            diagnostics=str(error),
            recovery="build" if error.can_review_build else None,
        )

    def _update_root_summary(self, resolved: Path | None = None) -> None:
        root = self.query_one("#runtime-trial-root-summary", Static)
        display_root = self._root if resolved is None else str(resolved)
        root.update(display_root)
        root.tooltip = display_root

    def _show_root_editor(self, editing: bool) -> None:
        self.query_one("#runtime-trial-root", Input).display = editing
        self.query_one("#runtime-trial-root-summary", Static).display = not editing
        button = self.query_one("#runtime-trial-change-root", Button)
        button.label = "Cancel" if editing else "Change"

    def _editing_root(self) -> bool:
        return self.query_one("#runtime-trial-root", Input).display

    def _inputs(self) -> _Inputs | None:
        recipe = self.query_one("#runtime-trial-recipe", Select).value
        if self._loading or not isinstance(recipe, str) or recipe not in self._recipe_options:
            return None
        if self._editing_root():
            return None
        return recipe, self._root

    @on(Select.Changed, "#runtime-trial-recipe")
    def _recipe_changed(self, event: Select.Changed) -> None:
        if event.value == event.select.value and not self._loading and self._recipe_options:
            self._check()

    @on(Input.Submitted, "#runtime-trial-root")
    def _set_root(self, event: Input.Submitted) -> None:
        if not event.value.strip():
            self._show("Enter a data root, then press Enter.")
            return
        self._root = event.value.strip()
        self._show_root_editor(False)
        self._update_root_summary()
        self.query_one("#runtime-trial-change-root", Button).focus()
        self._check()

    @on(Button.Pressed, "#runtime-trial-change-root")
    def _edit_root(self) -> None:
        editor = self.query_one("#runtime-trial-root", Input)
        if editor.display:
            self._show_root_editor(False)
            self._check()
            return
        self._revision += 1
        self._inspected_inputs = None
        editor.value = self._root
        self._show_root_editor(True)
        editor.focus()
        self._show("Press Enter to check the new data root.")

    @on(Button.Pressed, "#runtime-trial-refresh")
    def _refresh_pressed(self) -> None:
        self.refresh_check()

    @on(Button.Pressed, "#runtime-trial-primary")
    def _perform_next_action(self) -> None:
        if (identifier := self._identifier) is None:
            return
        if self._recovery is not None:
            self.post_message(self.Recover(identifier, self._recovery))
        elif self._action is not None:
            self._request_action(self._action)

    @on(Button.Pressed, "#runtime-trial-prepare")
    def _review_preparation(self) -> None:
        if self._preparation is not None:
            self._request_action(self._preparation)

    def _request_action(self, action: TrialAction) -> None:
        if self._identifier is None or (inputs := self._inputs()) is None:
            return
        request = self.Perform(self._identifier, inputs, action)
        if not self.is_current_action(request):
            self.refresh_check()
            self.notify("The data root changed. Review the fresh check before continuing.")
            return
        self.post_message(request)

    def is_current_action(self, request: Perform) -> bool:
        if (
            self._identifier != request.identifier
            or self._inputs() != (request.recipe, request.requested_root)
            or self._inputs() != self._inspected_inputs
            or request.action not in (self._action, self._preparation)
        ):
            return False
        try:
            resolved = Path(request.requested_root).expanduser().resolve(strict=True)
        except OSError, ValueError, RuntimeError:
            return False
        return resolved == request.action.data_root

    def _check(self) -> None:
        if self._editing_root():
            return
        key = self._inputs()
        if key is not None and key == self._inspected_inputs:
            return
        self._revision += 1
        self._inspected_inputs = key
        if key is None or self._identifier is None:
            self._show("Choose a recipe to check verification.")
            return
        self._show("Checking local prerequisites…")
        self._inspect(self._identifier, self._revision, key)

    @work(thread=True)
    def _inspect(self, identifier: str, revision: int, key: _Inputs) -> None:
        recipe, root = key
        try:
            report = inspect_trial_handoff(
                self.scope.prefix / "app", self.scope, identifier, recipe, Path(root)
            )
        except _HANDOFF_ERRORS as error:
            self.app.call_from_thread(self._inspected, revision, key, None, str(error))
        else:
            self.app.call_from_thread(self._inspected, revision, key, report)

    def _inspected(
        self, revision: int, key: _Inputs, report: TrialHandoff | None, error: str = ""
    ) -> None:
        if not self.is_mounted or revision != self._revision or key != self._inputs():
            return
        if report is None:
            self._show("Verification blocked: could not check this recipe.", diagnostics=error)
            return
        if report.installation_error is not None:
            self._show_installation_blocker(report.installation_error)
            return
        self._update_root_summary(report.data_root)
        self._show(report.status, report=report)

    def _show(
        self,
        status: str,
        *,
        report: TrialHandoff | None = None,
        diagnostics: str = "",
        recovery: _Recovery | None = None,
    ) -> None:
        self._action = _next_action(report) if report is not None else None
        self._preparation = (
            TrialAction("prepare", self._action.data_root, ())
            if self._action is not None and self._action.kind in {"attach", "resume"}
            else None
        )
        self.query_one("#runtime-trial-prepare", Button).display = self._preparation is not None
        self._recovery = recovery
        if self._action is not None and self._action.kind == "prepare":
            status = "Preparation required before verification."
            if report is not None and report.existing_image is not None:
                status = "Preparation required before fresh verification."
        self.query_one("#runtime-trial-status", Static).update(status)
        blockers = self.query_one("#runtime-trial-blockers", Static)
        summaries = report.blockers if report is not None else ()
        summary = "; ".join(summaries[:2])
        if len(summaries) > 2:
            summary += f"; {len(summaries) - 2} more in details"
        blockers.update(summary)
        blockers.display = bool(summary)
        primary = self.query_one("#runtime-trial-primary", Button)
        if recovery:
            primary.label = "Open build setup" if recovery == "build" else "Browse recipes"
        elif self._action is not None:
            primary.label = self._action.label
        primary.display = self._action is not None or recovery is not None
        self.query_one("#runtime-trial-refresh", Button).disabled = self._loading

        detail: list[str] = [diagnostics] if diagnostics else []
        if report is not None:
            detail.extend(report.prerequisites)
            if report.existing_image is not None:
                detail.append(f"Recorded image: {report.existing_image.image_id}")
        if self._action is not None:
            detail.append("Command for this scope:\n" + shlex.join(self._action.argv))
        panel = self.query_one("#runtime-trial-diagnostics", Collapsible)
        panel.display = bool(detail)
        self.query_one("#runtime-trial-error", Static).update("\n\n".join(detail))
