"""Dashboard controls for previewing and approving standalone runtime builds."""

import json
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from subprocess import SubprocessError
from tarfile import TarError
from typing import ClassVar, Literal

import runtime_build_jobs as jobs
import runtime_build_plan as builds
from launcher import Recipe, discover_recipes
from preparation_tui import PreparationScreen
from rich.text import Text
from runtime_trial_run_tui import RuntimeTrialRunScreen
from runtime_trial_tui import RuntimeTrialView
from textual import on, work
from textual.app import ComposeResult
from textual.containers import Grid, Horizontal, Vertical, VerticalScroll
from textual.screen import ModalScreen
from textual.widgets import (
    Button,
    Collapsible,
    Input,
    Label,
    RichLog,
    Select,
    Static,
    TabbedContent,
)
from textual.widgets.select import InvalidSelectValueError

BUILD_ERRORS = (OSError, ValueError, RuntimeError, SubprocessError, TarError, TypeError, KeyError)


@dataclass(frozen=True)
class _Selection:
    scope: jobs.BuildScope
    family: str
    release: str
    latest: bool


@dataclass(frozen=True)
class _Preview:
    selection: _Selection
    revision: int
    plan: builds.RuntimeBuildPlan


class RuntimeBuildReview(ModalScreen[bool]):
    AUTO_FOCUS = "#runtime-preview"
    BINDINGS: ClassVar = [("escape", "back", "Back")]
    CSS = """
    RuntimeBuildReview { align: center middle; }
    #runtime-review-frame { width: 96%; height: 95%; border: round $accent; padding: 0 1; }
    #runtime-review-title { text-style: bold; }
    #runtime-preview { height: 1fr; }
    #runtime-review-actions { height: 1; }
    #runtime-review-actions Button { min-width: 0; margin-right: 1; }
    """

    def __init__(
        self,
        plan: builds.RuntimeBuildPlan,
        summary: str,
        details: str,
        is_current: Callable[[], bool],
    ) -> None:
        super().__init__()
        self.plan = plan
        self.summary = summary
        self.details = details
        self._is_current = is_current

    def compose(self) -> ComposeResult:
        with Vertical(id="runtime-review-frame"):
            yield Static("Review build", id="runtime-review-title")
            with VerticalScroll(id="runtime-preview"):
                yield Static(self.summary, id="runtime-preview-summary", markup=False)
                with Collapsible(
                    title="Pinned inputs and fingerprints", id="runtime-preview-details"
                ):
                    yield Static(self.details, id="runtime-review", markup=False)
            with Horizontal(id="runtime-review-actions"):
                yield Button("Back", id="runtime-review-back", compact=True)
                yield Button("Build image…", id="runtime-build", variant="warning", compact=True)

    def focus_review(self) -> None:
        if self.app.screen is self and self.is_mounted and self.focused is None:
            self.set_focus(self.query_one("#runtime-preview", VerticalScroll))

    def action_back(self) -> None:
        self.dismiss(False)

    @on(Button.Pressed, "#runtime-review-back")
    def _back_pressed(self) -> None:
        self.action_back()

    @on(Button.Pressed, "#runtime-build")
    def _build_pressed(self) -> None:
        if not self._is_current():
            self.dismiss(False)
            return
        self.app.push_screen(RuntimeBuildConfirmation(self.plan), self._confirmed)

    def _confirmed(self, confirmed: bool | None) -> None:
        if confirmed:
            self.dismiss(True)


class RuntimeBuildConfirmation(ModalScreen[bool]):
    AUTO_FOCUS = "#runtime-confirm-cancel"
    BINDINGS: ClassVar = [("escape", "close", "Back")]
    CSS = """
    RuntimeBuildConfirmation { align: center middle; }
    #runtime-confirm-dialog { width: 94%; max-width: 76; height: auto; max-height: 95%;
                              border: round $accent; padding: 0 1; }
    #runtime-confirm-dialog Horizontal { height: 1; }
    #runtime-confirm-dialog Button { margin-right: 1; min-width: 0; }
    """

    def __init__(self, plan: builds.RuntimeBuildPlan) -> None:
        super().__init__()
        self.plan = plan

    def compose(self) -> ComposeResult:
        with VerticalScroll(id="runtime-confirm-dialog"):
            yield Static(
                f"Build {self.plan.family}/{self.plan.release}?\n"
                f"Preview: {self.plan.fingerprint}\n"
                "This runs Docker using the reviewed inputs and does not select a recipe image.",
                markup=False,
            )
            with Horizontal():
                yield Button("Back", id="runtime-confirm-cancel", compact=True)
                yield Button(
                    "Confirm build", id="runtime-confirm-build", variant="warning", compact=True
                )

    def action_close(self) -> None:
        self.dismiss(False)

    def on_button_pressed(self, event: Button.Pressed) -> None:
        self.dismiss(event.button.id == "runtime-confirm-build")


class RuntimeBuildView(VerticalScroll):
    """Keep runtime selections and approvals independent of recipe and instance rows."""

    DEFAULT_CSS = """
    RuntimeBuildView { height: 1fr; }
    #runtime-setup-title { text-style: bold; }
    #runtime-fields { grid-size: 2; grid-columns: 18 1fr; grid-rows: 1; height: auto; }
    #runtime-source-details { margin: 1 0; }
    #runtime-prefix, #runtime-selection-status, #runtime-upstream-hint { height: auto; }
    #runtime-status { height: auto; max-height: 3; }
    #runtime-actions, #runtime-history { height: 1; }
    #runtime-actions Button, #runtime-history Button { min-width: 0; }
    #runtime-history { margin-top: 1; }
    """

    def __init__(self, application: Path, tabs: TabbedContent) -> None:
        super().__init__()
        self.tabs = tabs
        self.checkout = ""
        self.prefix: Path | None = None
        self._location_error = ""
        try:
            self.prefix = jobs.runtime_build_prefix(application)
        except (OSError, ValueError, RuntimeError) as error:
            self._location_error = str(error)
        else:
            checkout = (
                application
                if (application / ".git").exists()
                else builds.installed_source_checkout(application)
            )
            if checkout is not None:
                self.checkout = str(checkout)
        self._revision = 0
        self._previewing = False
        self.building = False

    def compose(self) -> ComposeResult:
        yield Static("Build setup", id="runtime-setup-title")
        with Grid(id="runtime-fields"):
            yield Label("Runtime family")
            yield Select(
                [(family, family) for family in builds.FAMILIES],
                allow_blank=False,
                id="runtime-family",
                compact=True,
            )
            yield Label("Build mode")
            yield Select(
                [("Exact pinned release", "exact"), ("Latest compatible (upstream)", "latest")],
                value="exact",
                allow_blank=False,
                id="runtime-mode",
                compact=True,
            )
            yield Label("Pinned release", id="runtime-release-label")
            yield Select[str]([], id="runtime-release", compact=True)
        yield Static("", id="runtime-selection-status", markup=False)
        with Collapsible(
            title="Build source" if self.checkout else "Set build source",
            collapsed=bool(self.checkout),
            id="runtime-source-details",
        ):
            yield Label("Source checkout")
            yield Input(
                self.checkout,
                placeholder="Absolute path to the source checkout",
                id="runtime-source",
                compact=True,
            )
            prefix = self.prefix if self.prefix else "Runtime builds unavailable"
            yield Static(f"Installation: {prefix}", id="runtime-prefix", markup=False)
        with Horizontal(id="runtime-actions"):
            yield Button(
                "Preview build",
                id="runtime-preview-build",
                variant="primary",
                compact=True,
                disabled=True,
            )
        hint = Static("Preview checks upstream.", id="runtime-upstream-hint")
        hint.display = False
        yield hint
        yield Static("", id="runtime-status", markup=False)
        with Horizontal(id="runtime-history"):
            yield Button(
                "Build jobs", id="runtime-jobs", compact=True, disabled=self.prefix is None
            )

    def on_mount(self) -> None:
        self.watch(
            self.query_one("#runtime-source", Input), "value", self._reload_releases, init=False
        )
        self.watch(
            self.query_one("#runtime-family", Select), "value", self._reload_releases, init=False
        )
        self.watch(
            self.query_one("#runtime-release", Select), "value", self._invalidate, init=False
        )
        self.watch(self.query_one("#runtime-mode", Select), "value", self._mode_changed, init=False)
        self.watch(self.tabs, "active", self._tab_changed, init=False)
        self._reload_releases()

    def _scope(self) -> jobs.BuildScope:
        if self.prefix is None:
            raise ValueError(self._location_error)
        raw = self.query_one("#runtime-source", Input).value.strip()
        source = Path(raw).expanduser()
        if not source.is_absolute():
            raise ValueError("Enter the absolute path of the source checkout.")
        return jobs.BuildScope(source.resolve(), self.prefix)

    def _selection(self) -> _Selection:
        scope = self._scope()
        family = self.query_one("#runtime-family", Select).value
        release = self.query_one("#runtime-release", Select).value
        if not isinstance(family, str) or not isinstance(release, str):
            raise ValueError("Select a runtime family and release or baseline variant.")
        latest = self.query_one("#runtime-mode", Select).value == "latest"
        return _Selection(scope, family, release, latest)

    def _reload_releases(self) -> None:
        release = self.query_one("#runtime-release", Select)
        family = self.query_one("#runtime-family", Select).value
        raw = self.query_one("#runtime-source", Input).value.strip()
        source = self.query_one("#runtime-source-details", Collapsible)
        source.title = f"Build source: {Path(raw).name}" if raw else "Set build source"
        source.tooltip = raw or None
        names: list[str] = []
        try:
            scope = self._scope()
            if isinstance(family, str):
                runtime = scope.checkout / "runtimes" / family
                if (runtime / "runtime.json").is_file():
                    names.append("default")
                names.extend(
                    path.parent.name
                    for path in sorted((runtime / "releases").glob("*/runtime.json"))
                )
        except (OSError, ValueError, RuntimeError) as error:
            status = str(error)
        else:
            status = ""
            if not names:
                status = "No configured releases found in this checkout for the selected family."
        current = release.value
        release.set_options([(name, name) for name in names])
        if names:
            release.value = current if current in names else names[0]
        self._invalidate()
        field_status = self.query_one("#runtime-selection-status", Static)
        field_status.update(status)
        field_status.display = bool(status)

    def _mode_changed(self) -> None:
        latest = self.query_one("#runtime-mode", Select).value == "latest"
        self.query_one("#runtime-release-label", Label).update(
            "Baseline variant" if latest else "Pinned release"
        )
        self._invalidate()
        self.query_one("#runtime-upstream-hint", Static).display = latest

    def _tab_changed(self, active: str) -> None:
        if active != "runtimes":
            self._invalidate()

    def _invalidate(self) -> None:
        self._revision += 1
        if not self.building:
            self._status("Inputs changed. Preview again." if self._previewing else "")
        self._enable_buttons()

    def _status(self, message: str) -> None:
        status = self.query_one("#runtime-status", Static)
        status.update(message)
        status.display = bool(message)

    def _enable_buttons(self) -> None:
        selected = isinstance(self.query_one("#runtime-release", Select).value, str)
        unavailable = self._previewing or self.building
        self.query_one("#runtime-preview-build", Button).disabled = unavailable or not selected

    def on_button_pressed(self, event: Button.Pressed) -> None:
        if self.tabs.active != "runtimes":
            return
        action = event.button.id
        if action == "runtime-jobs":
            self.show_jobs()
        elif action == "runtime-preview-build" and not self._previewing and not self.building:
            self._begin_preview()

    def _begin_preview(self) -> None:
        self._invalidate()
        try:
            selection = self._selection()
        except (OSError, ValueError, RuntimeError) as error:
            self._status(str(error))
            return
        self._previewing = True
        self._enable_buttons()
        self._status("Checking upstream…" if selection.latest else "Reading exact build inputs…")
        self._preview(selection, self._revision)

    @work(thread=True)
    def _preview(self, selection: _Selection, revision: int) -> None:
        planner = builds.plan_latest_build if selection.latest else builds.plan_exact_build
        try:
            plan = planner(
                selection.scope.checkout,
                selection.scope.prefix,
                selection.family,
                selection.release,
            )
            review = plan.review()
            raw = json.dumps({"plan_sha256": plan.fingerprint, **review}, indent=2)
            held = ", ".join(plan.held_components) or "none"
            summary = (
                f"Candidate: {plan.family}/{plan.release}\n"
                f"Engine source: {review['upstream_ref'] or 'see pinned inputs'}\n"
                f"Held components: {held}\n"
                f"Base image: {plan.base_image}\n"
                f"Build: Docker, network, disk and RAM · up to {plan.max_jobs} parallel jobs\n"
                "No GPU or model files required. Building does not switch any recipe."
            )
        except BUILD_ERRORS as error:
            self.app.call_from_thread(self._previewed, selection, revision, None, str(error))
        else:
            self.app.call_from_thread(self._previewed, selection, revision, plan, raw, summary)

    def _matches(self, selection: _Selection, revision: int) -> bool:
        if self.tabs.active != "runtimes" or revision != self._revision:
            return False
        try:
            return selection == self._selection()
        except OSError, ValueError, RuntimeError:
            return False

    def _previewed(
        self,
        selection: _Selection,
        revision: int,
        plan: builds.RuntimeBuildPlan | None,
        text: str,
        summary: str = "",
    ) -> None:
        self._previewing = False
        self._enable_buttons()
        if not self._matches(selection, revision):
            return
        if plan is None:
            self._status(text)
            return
        if self.app.screen is not self.screen:
            self._status("")
            return
        self._status("")
        self.query_one("#runtime-preview-build", Button).focus()
        preview = _Preview(selection, revision, plan)
        self.app.push_screen(
            RuntimeBuildReview(plan, summary, text, lambda: self._matches(selection, revision)),
            lambda confirmed: self._confirm(confirmed, preview),
        )

    def _confirm(self, confirmed: bool | None, preview: _Preview) -> None:
        if not self._matches(preview.selection, preview.revision) or self.building:
            self._status("Inputs changed. Preview again.")
            return
        if not confirmed:
            return
        self._invalidate()
        self.building = True
        self._enable_buttons()
        self._status("Validating and recording the approved plan…")
        self._build(preview.selection.scope, self._revision, preview.plan)

    @work(thread=True)
    def _build(self, scope: jobs.BuildScope, revision: int, plan: builds.RuntimeBuildPlan) -> None:
        job: jobs.BuildJob | None = None
        try:
            job = jobs.approve_runtime_build(plan)
            self.app.call_from_thread(self._approved, scope, revision, job.identifier)
            job = jobs.run_runtime_build(scope, job.identifier)
        except BUILD_ERRORS as error:
            message = f"Runtime build failed: {error}"
            if job is not None:
                message += f" · Job {job.identifier}"
        else:
            message = f"Runtime build {job.state} · Job {job.identifier}"
        self.app.call_from_thread(self._finished, message)

    def _approved(self, scope: jobs.BuildScope, revision: int, identifier: str) -> None:
        self._status(f"Building · Job {identifier}")
        if (
            revision == self._revision
            and self.tabs.active == "runtimes"
            and self.screen is self.app.screen
        ):
            self.app.push_screen(RuntimeJobsScreen(scope, identifier), self._jobs_closed)

    def _finished(self, message: str) -> None:
        self.building = False
        self._status(message)
        self._enable_buttons()

    def show_jobs(self) -> None:
        try:
            scope = self._scope()
        except (OSError, ValueError, RuntimeError) as error:
            self.tabs.active = "runtimes"
            self.query_one("#runtime-source-details", Collapsible).collapsed = False
            self._status(str(error))
        else:
            self.app.push_screen(RuntimeJobsScreen(scope), self._jobs_closed)

    def _jobs_closed(self, result: builds.RuntimeBuildPlan | Literal["recipes"] | None) -> None:
        if result == "recipes":
            self.tabs.active = "recipes"
        elif isinstance(result, builds.RuntimeBuildPlan):
            self.tabs.active = "runtimes"
            assert self.prefix is not None
            installed = builds.installed_source_checkout(self.prefix / "app")
            source = self.query_one("#runtime-source", Input)
            source.value = str(installed) if installed is not None else ""
            family = self.query_one("#runtime-family", Select)
            self.query_one("#runtime-source-details", Collapsible).collapsed = bool(source.value)
            self.query_one("#runtime-mode", Select).value = "latest" if result.latest else "exact"
            family.value = result.family
            self._reload_releases()
            release = self.query_one("#runtime-release", Select)
            try:
                release.value = result.variant
            except InvalidSelectValueError:
                release.clear()
            self._invalidate()
            self._status("Review a fresh build for this installation. No build has started.")


class RuntimeJobsScreen(ModalScreen[builds.RuntimeBuildPlan | Literal["recipes"] | None]):
    BINDINGS: ClassVar = [("escape", "close", "Close")]
    CSS = """
    RuntimeJobsScreen { align: center middle; }
    #runtime-jobs-dialog { width: 96%; max-width: 108; height: 92%; max-height: 34;
        border: round $accent; padding: 0 1; }
    #runtime-job-scope { border: none; padding: 0; }
    #runtime-job-log, #runtime-job-review { height: 1fr; }
    #runtime-job-status { height: auto; max-height: 4; text-style: bold; }
    #runtime-job-review { margin-top: 1; }
    #runtime-job-picker { height: 1; }
    #runtime-job-picker Label { width: 11; }
    #runtime-job-picker Select { width: 1fr; }
    #runtime-job-provenance { border: none; padding: 0; }
    #runtime-job-actions { height: 1; }
    #runtime-job-actions Button { margin-right: 1; min-width: 0; }
    """

    def __init__(self, scope: jobs.BuildScope, preferred: str | None = None) -> None:
        super().__init__()
        self.scope = scope
        self.preferred = preferred
        self.busy = False
        self._opening_preparation = False
        self._reading = False
        self._built: tuple[str, builds.RuntimeBuildPlan] | None = None
        self._showing_logs = False
        self._log: str | None = None

    def compose(self) -> ComposeResult:
        with Vertical(id="runtime-jobs-dialog"):
            with Collapsible(
                title=f"Build jobs · {self.scope.checkout.name}", id="runtime-job-scope"
            ):
                yield Static(
                    f"Checkout: {self.scope.checkout}\nInstallation: {self.scope.prefix}",
                    id="runtime-job-scope-paths",
                    markup=False,
                )
            with Horizontal(id="runtime-job-picker"):
                yield Label("Job")
                yield Select[str]([], id="runtime-jobs-list", prompt="Choose a build", compact=True)
            yield Static("Reading runtime jobs…", id="runtime-job-status", markup=False)
            with VerticalScroll(id="runtime-job-review"):
                trial = RuntimeTrialView(self.scope)
                trial.display = False
                yield trial
                with Collapsible(title="Build details", id="runtime-job-provenance"):
                    yield Static("", id="runtime-job-details", markup=False)
            yield RichLog(id="runtime-job-log", max_lines=100, min_width=8, wrap=True)
            with Horizontal(id="runtime-job-actions"):
                yield Button("Refresh jobs", id="runtime-job-refresh", compact=True)
                yield Button("Build log", id="runtime-job-toggle-logs", compact=True)
                yield Button("Cancel job", id="runtime-job-cancel", variant="warning", compact=True)
                yield Button("Reconcile", id="runtime-job-reconcile", compact=True)
                yield Button("Close", id="runtime-job-close", compact=True)

    def on_mount(self) -> None:
        self._display(None, "Reading runtime jobs…", "", False)
        self._refresh()
        self.set_interval(2, self._observe)

    def action_close(self) -> None:
        if not self.busy:
            self.dismiss()

    @on(RuntimeTrialView.Perform)
    def _perform_trial_action(self, request: RuntimeTrialView.Perform) -> None:
        request.stop()
        if not self._can_use_trial_action(request):
            return
        if request.action.kind == "prepare":
            self._opening_preparation = True
            self._find_preparation_recipe(request)
        elif self._built is not None:
            _, plan = self._built
            self.app.push_screen(
                RuntimeTrialRunScreen(
                    request.action.kind,
                    request.action.argv,
                    f"{plan.family}/{plan.release}",
                    request.recipe,
                    str(request.action.data_root),
                    lambda: self._can_use_trial_action(request, require_visible=False),
                    existing_image=request.action.existing_image,
                ),
                self._trial_closed,
            )

    def _can_use_trial_action(
        self, request: RuntimeTrialView.Perform, *, require_visible: bool = True
    ) -> bool:
        return (
            self.is_mounted
            and not self.busy
            and not self._opening_preparation
            and self.query_one("#runtime-jobs-list", Select).value == request.identifier
            and (not require_visible or self.app.screen is self)
            and self.query_one(RuntimeTrialView).is_current_action(request)
        )

    @work(thread=True)
    def _find_preparation_recipe(self, request: RuntimeTrialView.Perform) -> None:
        try:
            recipe = discover_recipes(
                self.scope.prefix / "app/recipes", name=request.recipe, prefix=self.scope.prefix
            )[request.recipe]
        except BUILD_ERRORS as error:
            self.app.call_from_thread(self._preparation_ready, request, None, str(error))
        else:
            self.app.call_from_thread(self._preparation_ready, request, recipe)

    def _preparation_ready(
        self, request: RuntimeTrialView.Perform, recipe: Recipe | None, error: str = ""
    ) -> None:
        self._opening_preparation = False
        if not self._can_use_trial_action(request):
            return
        if recipe is None:
            self.notify(f"Could not open preparation: {error}", severity="error")
            return
        self.app.push_screen(
            PreparationScreen(recipe, request.action.data_root, for_verification=True),
            lambda _: self._trial_closed(True),
        )

    def _trial_closed(self, attempted: bool | None) -> None:
        if attempted and self.is_mounted:
            self.query_one(RuntimeTrialView).refresh_check()

    @on(RuntimeTrialView.Recover)
    def _recover_verification(self, event: RuntimeTrialView.Recover) -> None:
        event.stop()
        current = self.query_one("#runtime-jobs-list", Select).value
        if self.busy or self._built is None or current != event.identifier:
            return
        identifier, plan = self._built
        if identifier == current:
            self.dismiss(plan if event.target == "build" else "recipes")

    @on(Select.Changed, "#runtime-jobs-list")
    def _selection_changed(self, event: Select.Changed) -> None:
        current = event.select.value
        if event.value != current:
            return
        if self._built is not None and self._built[0] != current:
            self._display(None, "Reading selected build job…", "", False)
        self._observe()

    def on_button_pressed(self, event: Button.Pressed) -> None:
        action = event.button.id
        if action == "runtime-job-close":
            self.action_close()
        elif action == "runtime-job-toggle-logs" and self._built is not None:
            self._showing_logs = not self._showing_logs
            self._update_panels()
        elif not self.busy and not self._reading:
            if action == "runtime-job-refresh":
                self._refresh()
            elif action in {"runtime-job-cancel", "runtime-job-reconcile"}:
                self._inspect_selected(action)

    def _refresh(self) -> None:
        self._reading = True
        self._list_jobs()

    @work(thread=True)
    def _list_jobs(self) -> None:
        try:
            records = list(jobs.list_runtime_builds(self.scope))
        except BUILD_ERRORS as error:
            self.app.call_from_thread(self._listed, [], str(error))
        else:
            self.app.call_from_thread(self._listed, records)

    def _listed(self, records: list[tuple[str, jobs.BuildJob]], error: str = "") -> None:
        if not self.is_mounted:
            return
        self._reading = False
        select = self.query_one("#runtime-jobs-list", Select)
        current = self.preferred or select.value
        self.preferred = None
        select.set_options(
            [(f"{label} · {job.identifier[:8]}", job.identifier) for label, job in records]
        )
        if not records:
            self._display(
                None,
                error or "No runtime build jobs for this checkout and installation.",
                "",
                False,
            )
            return
        select.value = (
            current
            if any(current == job.identifier for _, job in records)
            else records[0][1].identifier
        )
        self._observe()

    def _observe(self) -> None:
        if not self.busy and not self._reading:
            self._inspect_selected("show")

    def _inspect_selected(self, action: str) -> None:
        select = self.query_one("#runtime-jobs-list", Select)
        if isinstance(identifier := select.value, str):
            self._reading = True
            self.busy = action != "show"
            select.disabled = self.busy
            self._read_job(identifier, action)

    @work(thread=True)
    def _read_job(self, identifier: str, action: str) -> None:
        try:
            if action == "runtime-job-cancel":
                jobs.cancel_runtime_build(self.scope, identifier)
            elif action == "runtime-job-reconcile":
                jobs.reconcile_runtime_build(self.scope, identifier)
            plan, job = jobs.read_runtime_build(self.scope, identifier)
            candidate = plan if job.state == "succeeded" and job.image_id is not None else None
            state = {"succeeded": "Image built", "approved": "Approved, waiting to start"}.get(
                job.state, job.state
            )
            status = f"Build: {state}"
            details = [f"Job: {identifier}"]
            if job.image_id is not None:
                details.append(f"Image: {job.image_id}")
            if job.attempt is not None:
                details.append(f"Log: {job.attempt_directory(self.scope) / 'build.log'}")
            if action == "runtime-job-cancel":
                status += "\nCancellation requested. Reconcile if the attempt was interrupted."
            log = self._load_log(job)
        except BUILD_ERRORS as error:
            status, log, running = f"Could not read build job: {error}", "", False
            details, candidate = [], None
        else:
            running = job.state == "running"
        self.app.call_from_thread(
            self._display, identifier, status, log, running, candidate, "\n".join(details)
        )

    def _load_log(self, job: jobs.BuildJob) -> str:
        try:
            return jobs.runtime_build_log_tail(self.scope, job)
        except BUILD_ERRORS as error:
            return f"Build log unavailable: {error}"

    def _display(
        self,
        identifier: str | None,
        status: str,
        log: str,
        running: bool,
        candidate: builds.RuntimeBuildPlan | None = None,
        details: str = "",
    ) -> None:
        if not self.is_mounted:
            return
        if identifier is not None:
            self._reading = self.busy = False
        select = self.query_one("#runtime-jobs-list", Select)
        select.disabled = self.busy
        if identifier is not None and select.value != identifier:
            self._observe()
            return
        self.query_one("#runtime-job-status", Static).update(status)
        self.query_one("#runtime-job-details", Static).update(details)
        self.query_one("#runtime-job-provenance").display = bool(details)
        if log != self._log:
            self._log = log
            widget = self.query_one("#runtime-job-log", RichLog)
            widget.clear()
            if log:
                widget.write(Text(log))
        for selector in ("#runtime-job-cancel", "#runtime-job-reconcile"):
            self.query_one(selector, Button).display = running
        previous = self._built[0] if self._built is not None else None
        self._built = (identifier, candidate) if identifier is not None and candidate else None
        built = self._built[0] if self._built is not None else None
        if built != previous:
            self._showing_logs = False
            self.query_one("#runtime-job-review", VerticalScroll).scroll_home(animate=False)
        self.query_one(RuntimeTrialView).set_build(built)
        self._update_panels()

    def _update_panels(self) -> None:
        has_trial = self._built is not None
        self.query_one("#runtime-job-log").display = not has_trial or self._showing_logs
        self.query_one("#runtime-job-review").display = has_trial and not self._showing_logs
        logs = self.query_one("#runtime-job-toggle-logs", Button)
        logs.display = has_trial
        logs.label = "Verification" if self._showing_logs else "Build log"
