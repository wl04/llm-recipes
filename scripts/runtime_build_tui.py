"""Dashboard controls for previewing and approving standalone runtime builds."""

import json
from dataclasses import dataclass
from pathlib import Path
from subprocess import SubprocessError
from tarfile import TarError
from typing import ClassVar

import runtime_build_jobs as jobs
import runtime_build_plan as builds
from rich.text import Text
from runtime_trial_tui import RuntimeTrialScreen
from textual import on, work
from textual.app import ComposeResult
from textual.containers import Horizontal, Vertical, VerticalScroll
from textual.screen import ModalScreen
from textual.widgets import Button, Input, Label, RichLog, Select, Static, TabbedContent

BUILD_ERRORS = (OSError, ValueError, RuntimeError, SubprocessError, TarError, TypeError, KeyError)


@dataclass(frozen=True)
class _Selection:
    scope: jobs.BuildScope
    family: str
    release: str


@dataclass(frozen=True)
class _Preview:
    selection: _Selection
    revision: int
    plan: builds.RuntimeBuildPlan


class RuntimeBuildConfirmation(ModalScreen[bool]):
    BINDINGS: ClassVar = [("escape", "close", "Back")]
    CSS = """
    RuntimeBuildConfirmation { align: center middle; }
    #runtime-confirm-dialog { width: 76; height: auto; border: round $accent; padding: 1; }
    #runtime-confirm-dialog Horizontal { height: 3; }
    #runtime-confirm-dialog Button { margin-right: 1; }
    """

    def __init__(self, plan: builds.RuntimeBuildPlan) -> None:
        super().__init__()
        self.plan = plan

    def compose(self) -> ComposeResult:
        with Vertical(id="runtime-confirm-dialog"):
            yield Static(
                f"Build {self.plan.family}/{self.plan.release}?\n"
                f"Preview: {self.plan.fingerprint}\n"
                "This runs Docker using the reviewed inputs and does not select a recipe image.",
                markup=False,
            )
            with Horizontal():
                yield Button("Back", id="runtime-confirm-cancel")
                yield Button("Confirm build", id="runtime-confirm-build", variant="warning")

    def action_close(self) -> None:
        self.dismiss(False)

    def on_button_pressed(self, event: Button.Pressed) -> None:
        self.dismiss(event.button.id == "runtime-confirm-build")


class RuntimeBuildView(Vertical):
    """Keep runtime selections and approvals independent of recipe and instance rows."""

    DEFAULT_CSS = """
    RuntimeBuildView { height: 1fr; }
    #runtime-prefix, #runtime-status { height: auto; }
    #runtime-actions { height: 3; }
    #runtime-actions Button { margin-right: 1; }
    #runtime-preview { height: 1fr; padding: 0 1; }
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
        self._reviewed: _Preview | None = None
        self._previewing = False
        self.building = False

    def compose(self) -> ComposeResult:
        yield Label("Source checkout")
        yield Input(
            self.checkout, placeholder="Absolute path to the source checkout", id="runtime-source"
        )
        prefix = (
            f"Installation prefix: {self.prefix}" if self.prefix else "Runtime builds unavailable"
        )
        yield Static(prefix, id="runtime-prefix", markup=False)
        yield Label("Runtime family")
        yield Select(
            [(family, family) for family in builds.FAMILIES], allow_blank=False, id="runtime-family"
        )
        yield Label("Exact release / baseline variant")
        yield Select[str]([], id="runtime-release")
        with Horizontal(id="runtime-actions"):
            yield Button("Preview exact", id="runtime-exact", disabled=True)
            yield Button("Check latest compatible", id="runtime-latest", disabled=True)
            yield Button("Build image…", id="runtime-build", variant="warning", disabled=True)
            yield Button("Runtime jobs", id="runtime-jobs", disabled=self.prefix is None)
        yield Static("", id="runtime-status", markup=False)
        with VerticalScroll(id="runtime-preview"):
            yield Static("", id="runtime-review", markup=False)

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
        return _Selection(scope, family, release)

    def _reload_releases(self) -> None:
        release = self.query_one("#runtime-release", Select)
        family = self.query_one("#runtime-family", Select).value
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
            status = "Select a release to preview; checking upstream is optional."
            if not names:
                status = "No configured releases found in this checkout for the selected family."
        current = release.value
        release.set_options([(name, name) for name in names])
        if names:
            release.value = current if current in names else names[0]
        self._invalidate()
        self._status(status)

    def _tab_changed(self, active: str) -> None:
        if active != "runtimes":
            self._invalidate()

    def _invalidate(self) -> None:
        self._revision += 1
        if self._reviewed is not None or self._previewing:
            self._status("Selection changed. Preview again to build.")
        self._reviewed = None
        self.query_one("#runtime-review", Static).update("")
        self._enable_buttons()

    def _status(self, message: str) -> None:
        self.query_one("#runtime-status", Static).update(message)

    def _enable_buttons(self) -> None:
        selected = isinstance(self.query_one("#runtime-release", Select).value, str)
        unavailable = self._previewing or self.building
        for button in self.query("#runtime-exact, #runtime-latest").results(Button):
            button.disabled = unavailable or not selected
        self.query_one("#runtime-build", Button).disabled = unavailable or self._reviewed is None

    def on_button_pressed(self, event: Button.Pressed) -> None:
        if self.tabs.active != "runtimes":
            return
        action = event.button.id
        if action == "runtime-jobs":
            self.show_jobs()
        elif not self._previewing and not self.building:
            if action in {"runtime-exact", "runtime-latest"}:
                self._begin_preview(latest=action == "runtime-latest")
            elif action == "runtime-build" and (preview := self._reviewed) is not None:
                if not self._matches(preview.selection, preview.revision):
                    self._invalidate()
                    return
                self.app.push_screen(
                    RuntimeBuildConfirmation(preview.plan),
                    lambda confirmed: self._confirm(confirmed, preview),
                )

    def _begin_preview(self, *, latest: bool) -> None:
        self._invalidate()
        try:
            selection = self._selection()
        except (OSError, ValueError, RuntimeError) as error:
            self._status(str(error))
            return
        self._previewing = True
        self._enable_buttons()
        self._status("Checking upstream…" if latest else "Reading exact build inputs…")
        self._preview(selection, self._revision, latest=latest)

    @work(thread=True)
    def _preview(self, selection: _Selection, revision: int, *, latest: bool) -> None:
        planner = builds.plan_latest_build if latest else builds.plan_exact_build
        try:
            plan = planner(
                selection.scope.checkout,
                selection.scope.prefix,
                selection.family,
                selection.release,
            )
            review = json.dumps({"plan_sha256": plan.fingerprint, **plan.review()}, indent=2)
        except BUILD_ERRORS as error:
            self.app.call_from_thread(self._previewed, selection, revision, None, str(error))
        else:
            self.app.call_from_thread(self._previewed, selection, revision, plan, review)

    def _matches(self, selection: _Selection, revision: int) -> bool:
        if self.tabs.active != "runtimes" or revision != self._revision:
            return False
        try:
            return selection == self._selection()
        except OSError, ValueError, RuntimeError:
            return False

    def _previewed(
        self, selection: _Selection, revision: int, plan: builds.RuntimeBuildPlan | None, text: str
    ) -> None:
        self._previewing = False
        if self._matches(selection, revision):
            self._reviewed = _Preview(selection, revision, plan) if plan is not None else None
            self._status("Review the preview before building." if plan else text)
            if plan is not None:
                self.query_one("#runtime-review", Static).update(text)
                self.query_one("#runtime-preview", VerticalScroll).scroll_home(animate=False)
        self._enable_buttons()

    def _confirm(self, confirmed: bool | None, preview: _Preview) -> None:
        if not confirmed:
            return
        if (
            self._reviewed is not preview
            or not self._matches(preview.selection, preview.revision)
            or self.building
        ):
            self._status("Selection changed. Preview again to build.")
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
            self.app.push_screen(RuntimeJobsScreen(scope, identifier))

    def _finished(self, message: str) -> None:
        self.building = False
        self._status(message)
        self._enable_buttons()

    def show_jobs(self) -> None:
        try:
            scope = self._scope()
        except (OSError, ValueError, RuntimeError) as error:
            self._status(str(error))
        else:
            self.app.push_screen(RuntimeJobsScreen(scope))


class RuntimeJobsScreen(ModalScreen[None]):
    BINDINGS: ClassVar = [("escape", "close", "Close")]
    CSS = """
    RuntimeJobsScreen { align: center middle; }
    #runtime-jobs-dialog { width: 94%; height: 90%; border: round $accent; padding: 0 1; }
    #runtime-job-log { height: 1fr; }
    #runtime-job-status { height: auto; max-height: 8; }
    #runtime-job-actions { height: 3; }
    #runtime-job-actions Button { margin-right: 1; }
    """

    def __init__(self, scope: jobs.BuildScope, preferred: str | None = None) -> None:
        super().__init__()
        self.scope = scope
        self.preferred = preferred
        self.busy = False
        self._reading = False
        self._built: tuple[str, str] | None = None

    def compose(self) -> ComposeResult:
        with Vertical(id="runtime-jobs-dialog"):
            yield Static(
                f"Runtime build jobs · {self.scope.checkout}\n{self.scope.prefix}", markup=False
            )
            yield Select[str]([], id="runtime-jobs-list", compact=True)
            yield Static("Reading runtime jobs…", id="runtime-job-status", markup=False)
            yield Button("Verify with a recipe…", id="runtime-job-verify", disabled=True)
            yield RichLog(id="runtime-job-log", max_lines=100, min_width=8, wrap=True)
            with Horizontal(id="runtime-job-actions"):
                yield Button("Refresh", id="runtime-job-refresh")
                yield Button(
                    "Cancel job", id="runtime-job-cancel", variant="warning", disabled=True
                )
                yield Button("Reconcile", id="runtime-job-reconcile", disabled=True)
                yield Button("Close", id="runtime-job-close")

    def on_mount(self) -> None:
        self._refresh()
        self.set_interval(2, self._observe)

    def action_close(self) -> None:
        if not self.busy:
            self.dismiss()

    @on(Select.Changed, "#runtime-jobs-list")
    def _selection_changed(self) -> None:
        current = self.query_one("#runtime-jobs-list", Select).value
        if self._built is not None and self._built[0] != current:
            self._built = None
            self.query_one("#runtime-job-verify", Button).disabled = True
        self._observe()

    def on_button_pressed(self, event: Button.Pressed) -> None:
        action = event.button.id
        if action == "runtime-job-close":
            self.action_close()
        elif action == "runtime-job-verify" and self._built is not None and not self.busy:
            identifier, candidate = self._built
            if self.query_one("#runtime-jobs-list", Select).value == identifier:
                self.app.push_screen(RuntimeTrialScreen(self.scope, identifier, candidate))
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
            [(f"{label} · {job.identifier}", job.identifier) for label, job in records]
        )
        self._display(None, error or "No runtime build jobs in this scope.", "", False)
        if records:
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
            status = f"{plan.family}/{plan.release} · {job.state} · {identifier}"
            candidate = (
                f"{plan.family}/{plan.release}"
                if job.state == "succeeded" and job.image_id is not None
                else None
            )
            if candidate is not None:
                status += "\nImage built — not verified with a recipe by this job."
            if job.image_id is not None:
                status += f"\nImage: {job.image_id}"
            if job.attempt is not None:
                status += f"\nLog: {job.attempt_directory(self.scope) / 'build.log'}"
            if action == "runtime-job-cancel":
                status += "\nCancellation requested. Reconcile if the attempt was interrupted."
            log = jobs.runtime_build_log_tail(self.scope, job)
        except BUILD_ERRORS as error:
            status, log, running = str(error), "", False
            candidate = None
        else:
            running = job.state == "running"
        self.app.call_from_thread(self._display, identifier, status, log, running, candidate)

    def _display(
        self,
        identifier: str | None,
        status: str,
        log: str,
        running: bool,
        candidate: str | None = None,
    ) -> None:
        if not self.is_mounted:
            return
        self._reading = self.busy = False
        select = self.query_one("#runtime-jobs-list", Select)
        select.disabled = False
        if identifier is not None and select.value != identifier:
            self._observe()
            return
        self.query_one("#runtime-job-status", Static).update(status)
        widget = self.query_one("#runtime-job-log", RichLog)
        widget.clear()
        if log:
            widget.write(Text(log))
        self.query_one("#runtime-job-cancel", Button).disabled = not running
        self.query_one("#runtime-job-reconcile", Button).disabled = not running
        self._built = (identifier, candidate) if identifier and candidate else None
        self.query_one("#runtime-job-verify", Button).disabled = self._built is None
