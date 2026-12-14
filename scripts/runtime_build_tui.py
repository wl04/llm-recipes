"""Dashboard controls for previewing and approving standalone runtime builds."""

import asyncio
import json
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from functools import partial
from pathlib import Path
from subprocess import SubprocessError
from tarfile import TarError
from typing import ClassVar, Literal

import runtime_build_jobs as jobs
import runtime_build_plan as builds
from candidate_tests_tui import CandidateTestScreen
from job_progress_tui import OWNED_JOB_GROUP, JobRecorded, replace_log_tail
from launcher import Recipe, discover_recipes
from pinned_runtime_tui import PinnedRuntimeReviewScreen
from preparation_tui import PreparationScreen
from runtime_candidate_device_tui import CandidateDeviceCheckScreen
from runtime_candidate_tests import (
    CandidateTestAttempt,
    CandidateTestReview,
    approve_candidate_tests,
    run_candidate_tests,
)
from runtime_inventory import RuntimeInventoryEntry, observe_runtime_inventory
from runtime_inventory_tui import RuntimeInventoryScreen, RuntimeInventoryTable
from runtime_trial_run_tui import RuntimeTrialRunScreen
from runtime_trial_tui import RuntimeTrialView
from textual import on, work
from textual.app import App, ComposeResult
from textual.binding import Binding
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


class RuntimeBuildReview(CandidateTestScreen):
    """Keep the recipe picker and both approvals on the resolved build review."""

    AUTO_FOCUS = "#runtime-preview"

    def focus_review(self) -> None:
        if self.app.screen is self and self.is_mounted and self.focused is None:
            self.set_focus(self.query_one("#runtime-preview", VerticalScroll))

    def on_screen_suspend(self) -> None:
        self._suspended = True


class RuntimeBuildView(VerticalScroll):
    """Keep runtime selections and approvals independent of recipe and instance rows."""

    DEFAULT_CSS = """
    RuntimeBuildView { height: 1fr; }
    RuntimeInventoryTable { height: 1fr; min-height: 4; }
    #runtime-fields { grid-size: 2; grid-columns: 18 1fr; grid-rows: 1; height: auto; }
    #runtime-source-details { border: none; padding: 0; }
    #runtime-prefix, #runtime-selection-status, #runtime-inventory-notice {
        height: auto; max-height: 2;
    }
    #runtime-status { height: auto; max-height: 3; }
    RuntimeBuildView Horizontal { height: 1; }
    RuntimeBuildView Button { min-width: 0; margin-right: 1; }
    """

    def __init__(
        self,
        application: Path,
        tabs: TabbedContent,
        *,
        open_build_job: Callable[[jobs.BuildScope, str], None],
        on_scope: Callable[[Path | None], None] | None = None,
        members: Callable[[], Sequence[Recipe]] = tuple,
        open_pinned_job: Callable[[str], None] | None = None,
        test_existing: Callable[[jobs.BuildScope, str], None] | None = None,
        inventory_prefix: Path | None = None,
    ) -> None:
        super().__init__()
        self.tabs = tabs
        self._open_build_job = open_build_job
        self._on_scope = on_scope
        self._members = members
        self._open_pinned_job = open_pinned_job
        self._test_existing = test_existing
        self._inventory = RuntimeInventoryTable()
        self._checkout_error = ""
        self._custom_selection = False
        self._syncing = False
        self._build_job: tuple[jobs.BuildScope, str] | None = None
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
        self._inventory_prefix = inventory_prefix or self.prefix or application.parent
        installed = self._inventory_prefix / "app"
        self._snapshot = installed if installed.is_dir() else application
        self._revision = 0
        self._previewing = False
        self.building = False

    def compose(self) -> ComposeResult:
        yield self._inventory
        yield Static("", id="runtime-inventory-notice", markup=False)
        with Horizontal(id="runtime-actions"):
            yield Button(
                "Build latest…",
                id="runtime-preview-build",
                variant="primary",
                compact=True,
                disabled=True,
            )
            yield Button("Build pinned…", id="runtime-build-pinned", compact=True, disabled=True)
            yield Button(
                "Test existing image…", id="runtime-inventory-test", compact=True, disabled=True
            )
        with Horizontal(id="runtime-installed-actions"):
            yield Button(
                "Prepare pinned…", id="runtime-inventory-prepare", compact=True, disabled=True
            )
            yield Button(
                "Check runtime…", id="runtime-inventory-check", compact=True, disabled=True
            )
            yield Button("Versions…", id="runtime-open-inventory", compact=True, disabled=True)
            yield Button("View job", id="runtime-inventory-job", compact=True, disabled=True)
        yield Static("", id="runtime-status", markup=False)
        yield Button("View build job", id="runtime-view-job", compact=True, disabled=True)
        yield Static("", id="runtime-selection-status", markup=False)
        with Collapsible(title="Build source", id="runtime-source-details"):
            yield Label("Source checkout")
            yield Input(
                self.checkout,
                placeholder="Absolute path to the source checkout",
                id="runtime-source",
                compact=True,
            )
            with Grid(id="runtime-fields"):
                yield Label("Runtime family")
                yield Select(
                    [(family, family) for family in builds.FAMILIES],
                    allow_blank=False,
                    id="runtime-family",
                    compact=True,
                )
                yield Label("Baseline / pin")
                yield Select[str]([], id="runtime-release", compact=True)
            prefix = self.prefix if self.prefix else "Runtime builds unavailable"
            yield Static(f"Installation: {prefix}", id="runtime-prefix", markup=False)

    def on_mount(self) -> None:
        self.watch(
            self.query_one("#runtime-source", Input), "value", self._source_changed, init=False
        )
        self.watch(
            self.query_one("#runtime-family", Select), "value", self._reload_releases, init=False
        )
        self._reload_releases()
        self.watch(
            self.query_one("#runtime-release", Select), "value", self._release_changed, init=False
        )
        self.watch(self._inventory, "cursor_coordinate", self._row_changed, init=False)
        self.watch(self.tabs, "active", self._tab_changed, init=False)
        self.refresh_inventory()

    def refresh_inventory(self) -> None:
        """Read local descriptors and job records only when the tab is active."""
        if self.tabs.active == "runtimes":
            self._read_inventory()

    @work(exclusive=True, group="runtime-inventory")
    async def _read_inventory(self) -> None:
        inventory = await asyncio.to_thread(
            observe_runtime_inventory,
            self._snapshot,
            self._members(),
            prefix=self._inventory_prefix,
        )
        previous = self._inventory.selected
        self._inventory.populate(inventory)
        notice = self.query_one("#runtime-inventory-notice", Static)
        warnings = list(inventory.warnings)
        if not inventory.entries:
            warnings.insert(0, "No release descriptors found.")
        notice.update("\n".join(warnings))
        notice.display = bool(warnings)
        entry = self._inventory.selected
        if self._custom_selection:
            self._release_changed()
        elif entry is not None and (previous is None or previous.runtime != entry.runtime):
            self._row_changed()
        else:
            self._enable_buttons()

    def _row_changed(self) -> None:
        entry = self._inventory.selected
        if entry is None or self._syncing:
            return
        self._custom_selection = False
        if entry.runtime.family in builds.FAMILIES:
            self._syncing = True
            try:
                self.query_one("#runtime-family", Select).value = entry.runtime.family
                release = self.query_one("#runtime-release", Select)
                try:
                    release.value = entry.variant
                except InvalidSelectValueError:
                    release.clear()
            finally:
                self._syncing = False
        self._invalidate()

    def _release_changed(self) -> None:
        if self._syncing:
            return
        family = self.query_one("#runtime-family", Select).value
        release = self.query_one("#runtime-release", Select).value
        self._custom_selection = isinstance(release, str)
        group = next((group for group in self._inventory.families if group.name == family), None)
        if group is not None:
            for entry in group.versions:
                if entry.installed and entry.variant == release:
                    self._custom_selection = False
                    self._inventory.select_target(entry)
                    self._inventory.move_cursor(row=self._inventory.get_row_index(group.name))
                    break
        self._invalidate()

    def _scope(self) -> jobs.BuildScope:
        if self.prefix is None:
            raise ValueError(self._location_error)
        raw = self.query_one("#runtime-source", Input).value.strip()
        source = Path(raw).expanduser()
        if not source.is_absolute():
            raise ValueError("Enter the absolute path of the source checkout.")
        return jobs.BuildScope(source.resolve(), self.prefix)

    def _selection(self, *, latest: bool) -> _Selection:
        scope = self._scope()
        family = self.query_one("#runtime-family", Select).value
        release = self.query_one("#runtime-release", Select).value
        if not isinstance(family, str) or not isinstance(release, str):
            raise ValueError("Select a runtime family and release or baseline variant.")
        return _Selection(scope, family, release, latest)

    def _source_changed(self) -> None:
        if self._inventory.selected is None or self._custom_selection:
            self._reload_releases()
            return
        self._syncing = True
        try:
            self._reload_releases()
        finally:
            self._syncing = False
        self._row_changed()

    def _reload_releases(self) -> None:
        release = self.query_one("#runtime-release", Select)
        family = self.query_one("#runtime-family", Select).value
        raw = self.query_one("#runtime-source", Input).value.strip()
        source = self.query_one("#runtime-source-details", Collapsible)
        source.title = f"Build source: {Path(raw).name}" if raw else "Set build source"
        source.tooltip = raw or None
        names: list[str] = []
        checkout = None
        try:
            scope = self._scope()
            checkout = scope.checkout
            if isinstance(family, str):
                runtime = scope.checkout / "runtimes" / family
                names.extend(
                    path.parent.name
                    for path in sorted((runtime / "releases").glob("*/runtime.json"), reverse=True)
                )
                if (runtime / "runtime.json").is_file():
                    names.append("default")
        except (OSError, ValueError, RuntimeError) as error:
            status = str(error)
        else:
            status = ""
            if not names:
                status = "No configured releases found in this checkout for the selected family."
        if self._on_scope is not None:
            self._on_scope(checkout)
        current = release.value
        release.set_options(
            [("Family base" if name == "default" else name, name) for name in names]
        )
        if names:
            release.value = current if current in names else names[0]
        self._checkout_error = status
        self._invalidate()

    def _tab_changed(self, active: str) -> None:
        if active == "runtimes":
            self.refresh_inventory()
        else:
            self._invalidate()

    def _invalidate(self) -> None:
        self._revision += 1
        if not self.building:
            self._status("Inputs changed. Choose a build action again." if self._previewing else "")
        self._enable_buttons()

    def _status(self, message: str) -> None:
        status = self.query_one("#runtime-status", Static)
        status.update(message)
        status.display = bool(message)

    def _enable_buttons(self) -> None:
        self._enable_build_actions()
        entry = self._inventory.selected
        self.query_one("#runtime-open-inventory", Button).disabled = entry is None
        for operation in ("prepare", "check"):
            self.query_one(f"#runtime-inventory-{operation}", Button).disabled = not (
                entry and entry.installed and self._snapshot == self._inventory_prefix / "app"
            )
        job = self.query_one("#runtime-inventory-job", Button)
        job.display = bool(entry and entry.job and self._open_pinned_job)
        job.disabled = not job.display

    def _enable_build_actions(self) -> None:
        entry = self._inventory.selected
        supported = (
            self._custom_selection or entry is None or entry.runtime.family in builds.FAMILIES
        )
        selected = isinstance(self.query_one("#runtime-release", Select).value, str)
        self.query_one("#runtime-actions").display = supported
        for selector in ("#runtime-preview-build", "#runtime-build-pinned"):
            button = self.query_one(selector, Button)
            button.display = supported
            button.disabled = not supported or self.building or not selected
        self.query_one("#runtime-view-job", Button).disabled = self._build_job is None
        self.query_one("#runtime-view-job", Button).display = self._build_job is not None
        test = self.query_one("#runtime-inventory-test", Button)
        test.display = supported and self._test_existing is not None
        test.disabled = not (
            entry and supported and not self._custom_selection and selected and self._test_existing
        )
        status = self._checkout_error
        if self._custom_selection:
            family = self.query_one("#runtime-family", Select).value
            release = self.query_one("#runtime-release", Select).value
            status = f"Custom build: {family}/{release}"
        elif not status and not selected:
            status = "Selected release not found in the build checkout."
        field_status = self.query_one("#runtime-selection-status", Static)
        if not supported:
            status = "Pinned preparation only"
        if entry and not self._custom_selection:
            target = entry.variant
            if target == "default":
                target = f"Family base · {entry.runtime.image.rpartition(':')[2]}"
            status = f"Target: {target}" + (f"\n{status}" if status else "")
        field_status.update(status)
        field_status.display = bool(status)

    def on_button_pressed(self, event: Button.Pressed) -> None:
        if self.tabs.active != "runtimes" or event.button.disabled:
            return
        action = event.button.id
        entry = self._inventory.selected
        if action == "runtime-open-inventory" and entry is not None:
            family = self._inventory.family
            assert family is not None
            self.app.push_screen(
                RuntimeInventoryScreen(
                    self._snapshot,
                    (),
                    prefix=self._inventory_prefix,
                    entry=entry,
                    versions=family.versions,
                    inspected=self._inventory.inspected,
                ),
                self._versions_closed,
            )
        elif (
            action in {"runtime-inventory-prepare", "runtime-inventory-check"} and entry is not None
        ):
            self.app.push_screen(
                PinnedRuntimeReviewScreen(
                    self._inventory_prefix,
                    entry.runtime.locator,
                    check_only=action == "runtime-inventory-check",
                ),
                self._pinned_closed,
            )
        elif action == "runtime-inventory-job" and entry and entry.job and self._open_pinned_job:
            self._open_pinned_job(entry.job.identifier)
        elif action == "runtime-inventory-test" and entry and self._test_existing:
            try:
                scope = self._scope()
            except (OSError, ValueError, RuntimeError) as error:
                self._status(str(error))
                return
            self._test_existing(scope, entry.runtime.family)
        elif action == "runtime-view-job" and self._build_job is not None:
            self._open_build_job(*self._build_job)
        elif (
            action in {"runtime-preview-build", "runtime-build-pinned"}
            and not self.building
            and not self._previewing
        ):
            self._begin_preview(latest=action == "runtime-preview-build")

    def _versions_closed(self, result: RuntimeInventoryEntry | str | None) -> None:
        if isinstance(result, str):
            self._pinned_closed(result)
            return
        if result is not None:
            family = self._inventory.family
            if not family or result not in family.versions:
                self._status("Runtime versions changed. Choose a target again.")
                return
            self._inventory.select_target(result)
            self._row_changed()
        self._inventory.focus()

    def _pinned_closed(self, identifier: str | None) -> None:
        if identifier is not None and self._open_pinned_job is not None:
            self._open_pinned_job(identifier)

    def _begin_preview(self, *, latest: bool) -> None:
        self._invalidate()
        try:
            selection = self._selection(latest=latest)
        except (OSError, ValueError, RuntimeError) as error:
            self._status(str(error))
            return
        self._previewing = True
        self._status("Checking upstream…" if latest else "Reading exact build inputs…")
        focused = self.screen.focused
        self._preview(selection, self._revision, lambda: self.screen.focused is focused)

    @work(thread=True)
    def _preview(
        self, selection: _Selection, revision: int, retains_focus: Callable[[], bool]
    ) -> None:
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
            source = "Latest compatible stable" if selection.latest else "Exact pinned release"
            baseline = (
                "Family base (default)" if selection.release == "default" else selection.release
            )
            summary = (
                f"Candidate: {plan.family}/{plan.release}\n"
                f"{source} · Baseline: {baseline}\n"
                "The build produces an untagged image. No recipe will switch runtimes.\n"
                f"Docker, sudo credentials, network, disk and RAM · {plan.max_jobs} parallel jobs\n"
                f"Checkout revision: {review.get('source_commit', 'see pinned inputs')}\n"
                f"Engine source: {review['upstream_ref'] or 'see pinned inputs'}\n"
                f"Held components: {held}\n"
                f"Base image: {plan.base_image}"
            )
            if isinstance(rejected := review.get("rejected_releases"), list) and rejected:
                summary += "\nSkipped releases:\n" + "\n".join(map(str, rejected))
        except BUILD_ERRORS as error:
            self.app.call_from_thread(
                self._previewed, selection, revision, retains_focus, None, str(error)
            )
        else:
            self.app.call_from_thread(
                self._previewed, selection, revision, retains_focus, plan, raw, summary
            )

    def _matches(self, selection: _Selection, revision: int) -> bool:
        if self.tabs.active != "runtimes" or revision != self._revision:
            return False
        try:
            return selection == self._selection(latest=selection.latest)
        except OSError, ValueError, RuntimeError:
            return False

    def _previewed(
        self,
        selection: _Selection,
        revision: int,
        retains_focus: Callable[[], bool],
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
        if self.app.screen is not self.screen or not retains_focus():
            self._status("Choose a build action again to open a review.")
            return
        self._status("")
        preview = _Preview(selection, revision, plan)
        self._show_review(preview, summary, text)

    def _show_review(self, preview: _Preview, summary: str, details: str) -> None:
        def current() -> bool:
            return self._matches(preview.selection, preview.revision) and not self.building

        def confirm(choice: CandidateTestReview | Literal["build"] | None) -> None:
            if choice is None:
                return
            if not current():
                self._status("Inputs changed. Preview again.")
                return
            self._start_reviewed_build(preview, None if choice == "build" else choice)

        self.app.push_screen(
            RuntimeBuildReview(
                preview.plan, is_current=current, build_summary=summary, build_details=details
            ),
            confirm,
        )

    def _start_reviewed_build(
        self, preview: _Preview, tests: CandidateTestReview | None = None
    ) -> None:
        self._invalidate()
        self.building = True
        self._build_job = None
        self._enable_buttons()
        self._status("Validating and recording the approved plan…")
        self.app.run_worker(
            partial(self._build, preview.selection.scope, preview.plan, tests),
            thread=True,
            group=OWNED_JOB_GROUP,
        )

    def _build(
        self,
        scope: jobs.BuildScope,
        plan: builds.RuntimeBuildPlan,
        tests: CandidateTestReview | None,
    ) -> None:
        job: jobs.BuildJob | None = None
        action = "record the build approval"
        try:
            job = jobs.approve_runtime_build(plan)
            self.app.call_from_thread(self._approved, scope, job.identifier)
            action = "record the candidate test approval"
            batch = approve_candidate_tests(tests, identifier=job.identifier) if tests else None
            if batch is not None:
                self.app.call_from_thread(self.app.post_message, JobRecorded())
            action = "build the candidate"
            self.app.call_from_thread(self._status, f"Building · Job {job.identifier}")
            job = jobs.run_runtime_build(scope, job.identifier, expected_job=job)
        except BUILD_ERRORS as error:
            message = f"Could not {action}: {error}"
            if job is not None:
                message += f" · Job {job.identifier}"
        else:
            message = f"Runtime build {job.state} · Job {job.identifier}"
            if batch is not None and job.state == "succeeded":
                self.app.call_from_thread(
                    self._status, f"Image built · Testing · Job {job.identifier}"
                )
                try:
                    result = run_candidate_tests(batch, noninteractive=True)
                    passed = sum(item.status == "passed" for item in result.outcomes)
                    message += f" · Tests passed: {passed}/{len(result.outcomes)}"
                    if result.stopped:
                        message += f" · Tests stopped: {result.stopped}"
                except BUILD_ERRORS as error:
                    message += f" · Tests could not finish: {error}"
        self.app.call_from_thread(self._finished, message)

    def _approved(self, scope: jobs.BuildScope, identifier: str) -> None:
        self._build_job = (scope, identifier)
        self.app.post_message(JobRecorded())
        self._enable_buttons()

    def _finished(self, message: str) -> None:
        self.building = False
        self._status(message)
        self._enable_buttons()

    def on_job_closed(self, result: builds.RuntimeBuildPlan | Literal["recipes"] | None) -> None:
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
            family.value = result.family
            self._reload_releases()
            release = self.query_one("#runtime-release", Select)
            try:
                release.value = result.variant
            except InvalidSelectValueError:
                release.clear()
            self._invalidate()
            self._status("Choose a build action for this installation. No build has started.")


class RuntimeJobsScreen(ModalScreen[builds.RuntimeBuildPlan | Literal["recipes"] | None]):
    BINDINGS: ClassVar = [Binding("escape", "close", "Close")]
    CSS = """
    RuntimeJobsScreen { align: center middle; }
    #runtime-jobs-dialog { width: 96%; max-width: 108; height: 92%; max-height: 34;
        border: round $accent; padding: 0 1; }
    #runtime-job-scope { border: none; padding: 0; }
    #runtime-job-log, #runtime-job-review { height: 1fr; }
    #runtime-job-status { height: auto; max-height: 4; text-style: bold; }
    #runtime-job-review { margin-top: 1; }
    #runtime-job-provenance { border: none; padding: 0; }
    #runtime-job-actions { height: 1; }
    #runtime-job-actions Button { margin-right: 1; min-width: 0; }
    """

    def __init__(self, scope: jobs.BuildScope, selected: str) -> None:
        super().__init__()
        self.scope = scope
        self._selected = selected
        self._displayed_attempt: tuple[str, str] | None = None
        self._displayed_job: jobs.BuildJob | None = None
        self._retrying = False
        self.busy = False
        self._opening_preparation = False
        self._reading = False
        self._built: tuple[str, builds.RuntimeBuildPlan] | None = None
        self._candidate_attempt: CandidateTestAttempt | None = None
        self._showing_logs = False
        self._log: str | None = None

    def compose(self) -> ComposeResult:
        with Vertical(id="runtime-jobs-dialog"):
            title = f"Build job {self._selected[:8]}"
            with Collapsible(title=f"{title} · {self.scope.checkout.name}", id="runtime-job-scope"):
                yield Static(
                    f"Checkout: {self.scope.checkout}\nInstallation: {self.scope.prefix}",
                    id="runtime-job-scope-paths",
                    markup=False,
                )
            yield Static("Reading runtime jobs…", id="runtime-job-status", markup=False)
            with VerticalScroll(id="runtime-job-review"):
                yield Button(
                    "Test existing image…",
                    id="runtime-job-candidate-tests",
                    variant="primary",
                    compact=True,
                )
                yield Button("Check runtime…", id="runtime-job-device", compact=True)
                yield Button("Earlier trial recovery…", id="runtime-job-recovery", compact=True)
                trial = RuntimeTrialView(self.scope)
                trial.display = False
                yield trial
                with Collapsible(title="Build details", id="runtime-job-provenance"):
                    yield Static("", id="runtime-job-details", markup=False)
            yield RichLog(id="runtime-job-log", max_lines=100, min_width=8, wrap=True)
            with Horizontal(id="runtime-job-actions"):
                yield Button("Refresh", id="runtime-job-refresh", compact=True)
                yield Button("Build log", id="runtime-job-toggle-logs", compact=True)
                retry = Button("Retry build", id="runtime-job-retry", compact=True)
                retry.tooltip = "Reuse the saved approval without upstream lookup or tests."
                yield retry
                yield Button("Cancel job", id="runtime-job-cancel", variant="warning", compact=True)
                yield Button("Reconcile", id="runtime-job-reconcile", compact=True)
                yield Button("Close", id="runtime-job-close", compact=True)

    def on_mount(self) -> None:
        self._display(None, "Reading runtime jobs…", "", None)
        self._observe()
        self.set_interval(2, self._observe)

    def action_close(self) -> None:
        if not self.busy:
            self.dismiss()

    @on(Button.Pressed, "#runtime-job-recovery")
    def _open_trial_recovery(self) -> None:
        if self._built is not None:
            self.query_one("#runtime-job-recovery").display = False
            self.query_one(RuntimeTrialView).set_build(self._built[0])

    @on(Button.Pressed, "#runtime-job-candidate-tests")
    def _open_candidate_tests(self) -> None:
        attempt, built = self._candidate_attempt, self._built
        if (
            not self.busy
            and attempt is not None
            and built is not None
            and self._selected == attempt.identifier == built[0]
        ):
            self.app.push_screen(CandidateTestScreen(built[1], existing=attempt))

    @on(Button.Pressed, "#runtime-job-device")
    def _open_device_check(self) -> None:
        attempt = self._candidate_attempt
        if not self.busy and attempt is not None and self.app.screen is self:
            self.app.push_screen(
                CandidateDeviceCheckScreen(
                    self.scope, attempt.identifier, attempt.attempt, attempt.image_id
                )
            )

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
            and self._selected == request.identifier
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
            PreparationScreen(
                recipe, request.action.data_root, prefix=self.scope.prefix, for_verification=True
            ),
            lambda _: self._trial_closed(True),
        )

    def _trial_closed(self, attempted: bool | None) -> None:
        if attempted and self.is_mounted:
            self.query_one(RuntimeTrialView).refresh_check()

    @on(RuntimeTrialView.Recover)
    def _recover_verification(self, event: RuntimeTrialView.Recover) -> None:
        event.stop()
        current = self._selected
        if self.busy or self._built is None or current != event.identifier:
            return
        identifier, plan = self._built
        if identifier == current:
            self.dismiss(plan if event.target == "build" else "recipes")

    def on_button_pressed(self, event: Button.Pressed) -> None:
        action = event.button.id
        if action == "runtime-job-close":
            self.action_close()
        elif action == "runtime-job-toggle-logs" and self._built is not None:
            self._showing_logs = not self._showing_logs
            self._update_panels()
        elif not self.busy and not self._reading:
            if action == "runtime-job-refresh":
                self._observe()
            elif action == "runtime-job-retry":
                self._start_retry()
            elif action in {"runtime-job-cancel", "runtime-job-reconcile"}:
                self._inspect_selected(action)

    def _start_retry(self) -> None:
        job = self._displayed_job
        if self._retrying or job is None or job.state not in {"approved", "failed", "cancelled"}:
            return
        self._retrying = True
        self.query_one("#runtime-job-retry", Button).disabled = True
        self.query_one("#runtime-job-status", Static).update("Validating the saved approval…")
        app = self.app
        app.run_worker(partial(self._retry, app, job), thread=True, group=OWNED_JOB_GROUP)

    def _retry(self, app: App[object], expected: jobs.BuildJob) -> None:
        try:
            job = jobs.run_runtime_build(self.scope, self._selected, expected_job=expected)
        except BUILD_ERRORS as error:
            app.call_from_thread(
                self._retry_finished, app, f"Could not run the saved build: {error}"
            )
        else:
            app.call_from_thread(self._retry_finished, app, None, job.state)

    def _retry_finished(self, app: App[object], error: str | None, state: str = "") -> None:
        self._retrying = False
        attached = self in app.screen_stack
        if error:
            app.notify(error, title="Runtime build", severity="error")
        elif not attached:
            app.notify(f"Build {state}: {self._selected}", title="Runtime build")
        if attached:
            self._observe()

    def _observe(self) -> None:
        if not self.busy and not self._reading:
            self._inspect_selected("show")

    def _inspect_selected(self, action: str) -> None:
        identifier = self._selected
        attempt = self._displayed_attempt
        if action != "show" and (attempt is None or attempt[0] != identifier):
            return
        self._reading = True
        self.busy = action != "show"
        self._read_job(identifier, action, attempt[1] if attempt is not None else None)

    @work(thread=True)
    def _read_job(self, identifier: str, action: str, expected_attempt: str | None) -> None:
        tested_image = None
        try:
            if action == "runtime-job-cancel":
                if expected_attempt is None:
                    raise ValueError("No displayed build attempt to cancel")
                jobs.cancel_runtime_build(self.scope, identifier, expected_attempt=expected_attempt)
            elif action == "runtime-job-reconcile":
                if expected_attempt is None:
                    raise ValueError("No displayed build attempt to reconcile")
                jobs.reconcile_runtime_build(
                    self.scope, identifier, expected_attempt=expected_attempt
                )
            plan, job = jobs.read_runtime_build(self.scope, identifier)
            candidate = plan if job.state == "succeeded" and job.image_id is not None else None
            if candidate is not None and job.attempt is not None and job.image_id is not None:
                tested_image = CandidateTestAttempt(identifier, job.attempt, job.image_id)
            state = {"succeeded": "Image built", "approved": "Approved, waiting to start"}.get(
                job.state, job.state
            )
            status = f"Build: {state}"
            details = [f"Job: {identifier}"]
            if job.image_id is not None:
                details.append(f"Image: {job.image_id}")
            if job.attempt is not None:
                if job.state == "running":
                    status += f" · Attempt: {job.attempt[:8]}"
                details.append(f"Attempt: {job.attempt}")
                details.append(f"Log: {job.attempt_directory(self.scope) / 'build.log'}")
            if action == "runtime-job-cancel":
                status += "\nCancellation requested. Reconcile if the attempt was interrupted."
            log = self._load_log(job)
        except BUILD_ERRORS as error:
            status, log, running_attempt = f"Could not read build job: {error}", "", None
            details, candidate = [], None
            displayed_job = None
        else:
            displayed_job = job
            running_attempt = job.attempt if job.state == "running" else None
        self.app.call_from_thread(
            self._display,
            identifier,
            status,
            log,
            running_attempt,
            candidate,
            "\n".join(details),
            tested_image,
            displayed_job,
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
        running_attempt: str | None,
        candidate: builds.RuntimeBuildPlan | None = None,
        details: str = "",
        tested_image: CandidateTestAttempt | None = None,
        job: jobs.BuildJob | None = None,
    ) -> None:
        if self not in self.app.screen_stack:
            return
        if identifier is not None:
            self._reading = self.busy = False
        self.query_one("#runtime-job-status", Static).update(status)
        self.query_one("#runtime-job-details", Static).update(details)
        self.query_one("#runtime-job-provenance").display = bool(details)
        if log != self._log:
            self._log = log
            replace_log_tail(self.query_one("#runtime-job-log", RichLog), log)
        self._displayed_attempt = (
            (identifier, running_attempt) if identifier and running_attempt else None
        )
        for selector in ("#runtime-job-cancel", "#runtime-job-reconcile"):
            self.query_one(selector, Button).display = self._displayed_attempt is not None
        self._displayed_job = job
        retry = self.query_one("#runtime-job-retry", Button)
        retry.display = job is not None and job.state in {"approved", "failed", "cancelled"}
        retry.disabled = self._retrying
        retry.label = "Run approved build" if job and job.state == "approved" else "Retry build"
        previous = self._built[0] if self._built is not None else None
        self._built = (identifier, candidate) if identifier is not None and candidate else None
        self._candidate_attempt = tested_image
        self.query_one("#runtime-job-candidate-tests", Button).display = tested_image is not None
        self.query_one("#runtime-job-device", Button).display = tested_image is not None
        built = self._built[0] if self._built is not None else None
        if built != previous:
            self._showing_logs = False
            self.query_one("#runtime-job-review", VerticalScroll).scroll_home(animate=False)
            self.query_one(RuntimeTrialView).set_build(None)
            self.query_one("#runtime-job-recovery").display = built is not None
        self._update_panels()

    def _update_panels(self) -> None:
        has_trial = self._built is not None
        self.query_one("#runtime-job-log").display = not has_trial or self._showing_logs
        self.query_one("#runtime-job-review").display = has_trial and not self._showing_logs
        logs = self.query_one("#runtime-job-toggle-logs", Button)
        logs.display = has_trial
        logs.label = "Verification" if self._showing_logs else "Build log"
