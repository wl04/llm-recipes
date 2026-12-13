"""Read-only verification controls for a completed runtime build."""

import shlex
from pathlib import Path
from subprocess import SubprocessError
from tarfile import TarError
from typing import Literal

from paths import data_home
from runtime_build_jobs import BuildScope
from runtime_build_plan import BuildInstallationError
from runtime_trial_status import TrialHandoff, inspect_trial_handoff, trial_recipes
from textual import on, work
from textual.app import ComposeResult
from textual.containers import Horizontal, Vertical
from textual.message import Message
from textual.widgets import Button, Collapsible, Input, Select, Static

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


def _next_command(report: TrialHandoff) -> tuple[str, tuple[str, ...]] | None:
    if report.prepare_command:
        return "Copy preparation preview", report.prepare_command
    if report.adopt_command:
        return "Copy adoption command", report.adopt_command
    if report.verify_command:
        label = (
            "Copy resume command"
            if report.verify_command[-1] == "resume"
            else "Copy verification command"
        )
        return label, report.verify_command
    return None


class RuntimeTrialView(Vertical):
    """Present the next verification action; never execute a trial command."""

    DEFAULT_CSS = """
    RuntimeTrialView { height: auto; }
    #runtime-trial-scope, #runtime-trial-actions { height: 1; }
    #runtime-trial-actions Button, #runtime-trial-scope Button { margin-right: 1; }
    #runtime-trial-root-summary { width: 1fr; height: 1; }
    #runtime-trial-status, #runtime-trial-recipe-name, #runtime-trial-detail { height: auto; }
    """

    class Recover(Message):
        def __init__(self, identifier: str, target: _Recovery) -> None:
            super().__init__()
            self.identifier = identifier
            self.target: _Recovery = target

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
        self._command: tuple[str, tuple[str, ...]] | None = None
        self._recovery: _Recovery | None = None
        self._refresh_on_return = False

    def compose(self) -> ComposeResult:
        yield Static("", id="runtime-trial-recipe-name", markup=False)
        yield Select[str]([], prompt="Choose a recipe", id="runtime-trial-recipe", compact=True)
        with Horizontal(id="runtime-trial-scope"):
            yield Static("", id="runtime-trial-root-summary", markup=False)
            yield Button("Change data root", id="runtime-trial-change-root", compact=True)
        yield Input(self._root, id="runtime-trial-root", compact=True)
        yield Static("", id="runtime-trial-status", markup=False)
        with Horizontal(id="runtime-trial-actions"):
            primary = Button("", id="runtime-trial-primary", compact=True, variant="primary")
            primary.display = False
            yield primary
            yield Button("Refresh check", id="runtime-trial-refresh", compact=True)
        yield Static("", id="runtime-trial-detail", markup=False)
        with Collapsible(title="Verification details", id="runtime-trial-diagnostics"):
            yield Static("", id="runtime-trial-error", markup=False)

    def set_build(self, identifier: str | None) -> None:
        if self._identifier == identifier:
            return
        self._identifier = identifier
        self.display = identifier is not None
        self._recipe_options = ()
        self._refresh_on_return = False
        self.query_one("#runtime-trial-recipe", Select).set_options([])
        self._root = str(data_home())
        self.refresh_check()

    def refresh_check(self) -> None:
        self._refresh_on_return = False
        self._catalog_revision += 1
        self._revision += 1
        self._inspected_inputs = None
        self._loading = self._identifier is not None
        self._hide_recipe_inputs()
        self._show("Finding recipes for this build…" if self._loading else "")
        if self._identifier is not None:
            self._load_recipes(self._identifier, self._catalog_revision)

    def refresh_after_terminal(self) -> None:
        if self._refresh_on_return and self.display and not self._editing_root():
            self.refresh_check()

    def _hide_recipe_inputs(self) -> None:
        for selector in (
            "#runtime-trial-recipe-name",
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
            selected.update(f"Recipe: {recipes[0]}")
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

    def _update_root_summary(self) -> None:
        root = self.query_one("#runtime-trial-root-summary", Static)
        root.update(f"Data root: {self._root}")
        root.tooltip = self._root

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
        event.input.display = False
        self._update_root_summary()
        self.query_one("#runtime-trial-change-root", Button).focus()
        self._check()

    @on(Button.Pressed, "#runtime-trial-change-root")
    def _edit_root(self) -> None:
        editor = self.query_one("#runtime-trial-root", Input)
        if editor.display:
            editor.display = False
            self._check()
            return
        self._revision += 1
        self._inspected_inputs = None
        editor.value = self._root
        editor.display = True
        editor.focus()
        self._show("Press Enter to check the new data root.")

    @on(Button.Pressed, "#runtime-trial-refresh")
    def _refresh_pressed(self) -> None:
        self.refresh_check()

    @on(Button.Pressed, "#runtime-trial-primary")
    def _perform_next_action(self) -> None:
        if self._recovery is not None and self._identifier is not None:
            self.post_message(self.Recover(self._identifier, self._recovery))
        elif self._command is not None and self._inputs() == self._inspected_inputs:
            self.app.copy_to_clipboard(shlex.join(self._command[1]))
            self._refresh_on_return = True
            self.notify("Command copied. Run it in your terminal.")

    def _check(self) -> None:
        if self._editing_root():
            return
        key = self._inputs()
        if key is not None and key == self._inspected_inputs:
            return
        self._refresh_on_return = False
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
        self._show(report.status, report=report)

    def _show(
        self,
        status: str,
        *,
        report: TrialHandoff | None = None,
        diagnostics: str = "",
        recovery: _Recovery | None = None,
    ) -> None:
        self._command = _next_command(report) if report is not None else None
        self._recovery = recovery
        self.query_one("#runtime-trial-status", Static).update(status)
        primary = self.query_one("#runtime-trial-primary", Button)
        if recovery:
            primary.label = "Open build setup" if recovery == "build" else "Browse recipes"
        elif self._command is not None:
            primary.label = self._command[0]
        primary.display = self._command is not None or recovery is not None
        self.query_one("#runtime-trial-refresh", Button).disabled = self._loading
        self.query_one("#runtime-trial-diagnostics", Collapsible).display = bool(diagnostics)
        self.query_one("#runtime-trial-error", Static).update(diagnostics)

        detail: list[str] = []
        if report is not None:
            detail.extend(report.prerequisites)
        if self._command is not None:
            label, argv = self._command
            if label == "Copy adoption command":
                detail.append("Adoption switches only this recipe's local runtime selection.")
            detail.extend(
                ("Run in your terminal. This button only copies the command.", shlex.join(argv))
            )
        contents = self.query_one("#runtime-trial-detail", Static)
        contents.display = bool(detail)
        contents.update("\n\n".join(detail))
