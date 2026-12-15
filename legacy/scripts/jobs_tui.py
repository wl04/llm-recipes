"""Dashboard history and reviewed cleanup for build and preparation jobs."""

from collections.abc import Callable
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Literal

import runtime_candidate_tests as candidate
from build_scratch import require_finished_scratch_cleanup
from candidate_tests_tui import CandidateTestScreen
from job_archive import ArchivedJob, read_job_archive
from job_archive_tui import JobArchiveScreen
from job_cleanup import CleanupSelection, pending_job_cleanup
from job_cleanup import JobKey as JobKey
from job_cleanup_tui import JobCleanupScreen
from pinned_runtime_jobs import list_pinned_jobs
from pinned_runtime_tui import PinnedJobDetailsScreen
from preparation_recovery import iter_jobs
from preparation_tui import PreparationJobsScreen
from rich.text import Text
from runtime_build_jobs import BuildJob, BuildScope, list_runtime_builds, read_runtime_build
from runtime_build_plan import RuntimeBuildPlan
from runtime_build_tui import RuntimeJobsScreen
from runtime_candidate_tests import CandidateTestAttempt
from textual import on, work
from textual.app import ComposeResult
from textual.containers import Horizontal, Vertical
from textual.widgets import Button, Checkbox, DataTable, Static

_JOB_LABELS = {
    "build": "Build",
    "candidate-tests": "Tests",
    "pinned-runtime": "Pinned",
    "preparation": "Preparation",
}


@dataclass(frozen=True)
class JobsScope:
    """Resolved installation prefix and, for standalone builds, source checkout."""

    prefix: Path
    checkout: Path | None = None


@dataclass(frozen=True)
class JobRow:
    key: JobKey
    label: str
    state: str
    created_at: str | None
    stage: str = "—"
    cleanup_pending: bool = False
    attempt: str | None = None
    has_tests: bool = False
    test_action: str | None = None

    @property
    def kind(self) -> str:
        return "Build & test" if self.has_tests else _JOB_LABELS[self.key.kind]

    @property
    def tests_key(self) -> JobKey | None:
        return replace(self.key, kind="candidate-tests") if self.has_tests else None

    @property
    def archive_key(self) -> ArchivedJob:
        # A build-only archive must not hide tests later approved for that build.
        return (self.tests_key or self.key).archive_key

    @property
    def next_step(self) -> str:
        if self.cleanup_pending:
            return "Resume cleanup"
        if self.test_action:
            return self.test_action
        if self.state == "needs-recovery":
            return "Reconcile"
        if self.state == "approved":
            return "Run approved build"
        if self.state in {"failed", "cancelled", "blocked"}:
            if self.key.kind == "build":
                return "Retry build"
            if self.key.kind == "preparation":
                return "Review retry"
            return "Inspect failure" if self.state == "failed" else "Review details"
        if self.state in {"pending", "running"}:
            return "View progress"
        return "Review result"

    def matches(self, key: JobKey) -> bool:
        return key == self.key or key == self.tests_key

    @property
    def cleanup_selection(self) -> CleanupSelection:
        return CleanupSelection(self.key, self.attempt)

    @property
    def is_finished(self) -> bool:
        return self.state in {
            "built",
            "cancelled",
            "completed",
            "failed",
            "stopped",
            "succeeded",
            "reused",
        }


def _build_row(scope: BuildScope, label: str, job: BuildJob) -> JobRow:
    needs_cleanup = False
    if job.attempt is not None and job.state in {"succeeded", "failed", "cancelled"}:
        try:
            require_finished_scratch_cleanup(job.attempt_directory(scope))
        except OSError, ValueError, RuntimeError:
            needs_cleanup = True
    build = JobRow(
        JobKey("build", scope.prefix, scope.checkout, job.identifier),
        label,
        "needs-recovery" if needs_cleanup else job.state,
        job.created_at,
        "Scratch cleanup" if needs_cleanup else "Docker build" if job.attempt else "Approval",
        cleanup_pending=needs_cleanup,
        attempt=job.attempt,
    )
    try:
        batch = candidate.read_candidate_tests(scope, job.identifier)
    except FileNotFoundError:
        return build
    except OSError, ValueError, RuntimeError:
        return replace(
            build,
            has_tests=True,
            state="needs-recovery",
            stage=f"{build.stage} · Unreadable candidate batch",
            test_action="Inspect tests",
        )
    return _with_tests(scope, build, batch)


def _with_tests(scope: BuildScope, build: JobRow, batch: candidate.CandidateTestBatch) -> JobRow:
    passed = sum(item.status == "passed" for item in batch.outcomes)
    progress = f"{passed}/{len(batch.outcomes)} passed"
    row = replace(build, has_tests=True, stage=f"{build.stage} · {progress}")
    if build.cleanup_pending:
        return row
    try:
        active = bool(batch.pending) and candidate.candidate_tests_active(
            scope, build.key.identifier
        )
        recovery = candidate.candidate_recovery_pending(batch)
    except OSError, ValueError, RuntimeError:
        return replace(
            row,
            state="needs-recovery",
            stage=f"Recovery unavailable · {progress}",
            test_action="Inspect tests",
        )
    if active:
        stage = batch.progress[-1] if batch.progress else "Tests"
        return replace(
            row, state="running", stage=f"{stage} · {progress}", test_action="View tests"
        )
    if recovery:
        return replace(
            row, state="needs-recovery", stage=f"Tests · {progress}", test_action="Reconcile tests"
        )
    if build.state in {"failed", "cancelled"}:
        return replace(row, state="blocked", stage=f"Build {build.state} · {progress}")
    if build.state != "succeeded":
        return row
    if batch.pending:
        return replace(
            row, state="approved", stage=f"Built · {progress}", test_action="Continue tests"
        )
    failed = any(item.status == "failed" for item in batch.outcomes)
    return replace(
        row,
        state="completed" if passed == len(batch.outcomes) else "failed",
        stage=f"Built · {progress}",
        test_action="Review failed tests" if failed else "Review test results",
    )


@dataclass(frozen=True)
class JobsObservation:
    rows: tuple[JobRow, ...]
    warnings: tuple[str, ...]
    archive: frozenset[ArchivedJob] | None = frozenset()
    cleanup_pending: bool = False


def observe_jobs(scope: JobsScope) -> JobsObservation:
    """Read the job stores independently, with no recipe discovery or execution checks."""
    rows: list[JobRow] = []
    warnings: list[str] = []

    def warn(message: str) -> None:
        if message not in warnings:
            warnings.append(message)

    if scope.checkout is not None:
        try:
            build_scope = BuildScope(scope.checkout, scope.prefix)
            records = list_runtime_builds(
                build_scope,
                on_unreadable=lambda: warn("Some build jobs could not be read."),
            )
            for label, job in sorted(records, key=lambda item: (item[0], item[1].identifier)):
                rows.append(_build_row(build_scope, label, job))
        except OSError, ValueError:
            warn("Build history could not be read.")

    try:
        preparation = iter_jobs(
            scope.prefix, on_unreadable=lambda: warn("Some preparation jobs could not be read.")
        )
        rows.extend(
            JobRow(
                JobKey("preparation", scope.prefix, None, job.identifier),
                job.selection.recipe,
                job.state,
                job.created_at,
                next(
                    (step.name for step in job.stages if step.state != "completed"),
                    job.stages[-1].name if job.stages else "—",
                ),
            )
            for _, job in sorted(preparation, key=lambda item: item[1].created_at, reverse=True)
        )
    except OSError, ValueError:
        warn("Preparation history could not be read.")

    try:
        pinned = list_pinned_jobs(
            scope.prefix, on_unreadable=lambda: warn("Some pinned runtime jobs could not be read.")
        )
        rows.extend(
            JobRow(
                JobKey("pinned-runtime", scope.prefix, None, job.identifier),
                job.locator,
                job.state,
                job.created_at,
                job.stage,
            )
            for job in pinned
        )
    except OSError, ValueError:
        warn("Pinned runtime history could not be read.")

    rows.sort(key=lambda row: _state_group(row.state))
    try:
        cleanup_pending = pending_job_cleanup(scope.prefix) is not None
    except OSError, ValueError, RuntimeError:
        warn("Approved job cleanup could not be read. Cleanup is blocked.")
        cleanup_pending = True
    try:
        archive = read_job_archive(scope.prefix)
    except OSError, ValueError, RuntimeError:
        warn("Job archive could not be read. Showing all jobs.")
        return JobsObservation(tuple(rows), tuple(warnings), None, cleanup_pending)
    return JobsObservation(tuple(rows), tuple(warnings), archive, cleanup_pending)


def _state_group(state: str) -> int:
    if state == "running":
        return 0
    if state in {"approved", "pending", "needs-recovery", "blocked"}:
        return 1
    return 2


BuildJobResult = RuntimeBuildPlan | Literal["recipes"] | None


class JobsView(Vertical):
    """List scoped jobs and open the owning backend's details for the selected row."""

    DEFAULT_CSS = """
    JobsView { height: 1fr; }
    JobsView #jobs-history-scope { height: 1; text-wrap: nowrap; text-overflow: ellipsis; }
    JobsView #jobs-history-status { height: auto; }
    JobsView #jobs-history { height: 1fr; }
    JobsView #jobs-history-summary { height: auto; }
    JobsView Horizontal { height: 1; }
    JobsView Horizontal Button { margin-right: 1; min-width: 0; padding: 0; }
    JobsView #jobs-history-open, JobsView #jobs-history-other { width: 15; }
    JobsView #jobs-history-cleanup { width: 17; }
    """

    def __init__(
        self,
        scope: JobsScope,
        *,
        on_build_closed: Callable[[BuildJobResult], None] | None = None,
    ) -> None:
        super().__init__()
        self._scope = scope
        self._on_build_closed = on_build_closed
        self._revision = 0
        self._rows: tuple[JobRow, ...] = ()
        self._preferred: JobKey | None = None
        self._details: JobKey | None = None
        self._observation = JobsObservation((), ())
        self._reading = False
        self._checked: set[CleanupSelection] = set()

    def compose(self) -> ComposeResult:
        yield Static("", id="jobs-history-scope", markup=False)
        yield Static("Reading job history…", id="jobs-history-status", markup=False)
        yield DataTable[Text](id="jobs-history", cursor_type="row")
        yield Static("", id="jobs-history-summary", markup=False)
        with Horizontal(id="jobs-history-actions"):
            yield Button(
                "Details", id="jobs-history-open", variant="primary", compact=True, disabled=True
            )
            yield Button("Tests", id="jobs-history-other", compact=True, disabled=True)
            yield Button("Refresh", id="jobs-history-refresh", compact=True)
            yield Button(
                "Check finished", id="jobs-history-check-finished", compact=True, disabled=True
            )
        with Horizontal(id="jobs-history-retention"):
            yield Button("Check row", id="jobs-history-check", compact=True, disabled=True)
            yield Button("Clean up…", id="jobs-history-cleanup", compact=True, disabled=True)
            yield Button("Archive…", id="jobs-history-archive", compact=True, disabled=True)
            yield Checkbox("Show archived", id="jobs-history-archived", compact=True)

    def on_mount(self) -> None:
        self.query_one("#jobs-history-other", Button).display = False
        table = self.query_one(DataTable)
        for label, width in (
            ("✓", 1),
            ("Kind", 12),
            ("Target", 18),
            ("State", 14),
            ("Stage", 24),
            ("Job", 8),
            ("Created", 19),
        ):
            table.add_column(label, width=width)
        self._request_history()

    @property
    def selected_job(self) -> JobKey | None:
        row = self._selected_row()
        return self._primary_key(row) if row else None

    def _primary_key(self, row: JobRow) -> JobKey:
        if self._details is not None and row.matches(self._details):
            return self._details
        if row.test_action and row.tests_key is not None:
            return row.tests_key
        return row.key

    def set_scope(self, scope: JobsScope) -> None:
        """Replace the resolved history scope and invalidate in-flight observations."""
        if scope == self._scope:
            return
        self._scope = scope
        self._checked.clear()
        if self.is_mounted:
            self._preferred = self.selected_job or self._preferred
            self._observation = JobsObservation((), ())
            self._replace_rows(())
            self.refresh_jobs()

    def select_job(self, key: JobKey) -> None:
        """Select the exact reviewed job, even if its row has not loaded yet."""
        build = key.kind in {"build", "candidate-tests"}
        checkout = self._scope.checkout if build else None
        if key.prefix != self._scope.prefix or key.checkout != checkout or (build and not checkout):
            raise ValueError("Job belongs to another history scope")
        self._preferred = key
        self.refresh_jobs()

    def refresh_jobs(self) -> None:
        """Refresh history without moving a selection that is still present."""
        if self.is_mounted:
            self._request_history()

    def _request_history(self) -> None:
        self._revision += 1
        self._reading = True
        self.query_one("#jobs-history-status", Static).update("Reading job history…")
        self.query_one("#jobs-history-archive", Button).disabled = True
        self._update_cleanup()
        scope_label = self.query_one("#jobs-history-scope", Static)
        prefix, checkout = self._scope.prefix, self._scope.checkout
        checkout_name = checkout.name if checkout else "not set"
        scope_label.update(f"Installation: {prefix.name or prefix} · Checkout: {checkout_name}")
        scope_label.tooltip = f"Installation: {prefix}\nCheckout: {checkout or 'not set'}"
        self._read_history(self._scope, self._revision)

    @work(thread=True, group="jobs-history")
    def _read_history(self, scope: JobsScope, revision: int) -> None:
        observation = observe_jobs(scope)
        self.app.call_from_thread(self._history_read, revision, observation)

    def _history_read(self, revision: int, observation: JobsObservation) -> None:
        if not self.is_mounted or revision != self._revision:
            return
        selected = self._preferred or self.selected_job
        if self._preferred is not None:
            self._details = self._preferred
            archive = observation.archive
            if archive is not None and any(
                row.matches(self._preferred) and row.is_finished and row.archive_key in archive
                for row in observation.rows
            ):
                self.query_one("#jobs-history-archived", Checkbox).value = True
        self._preferred = None
        self._reading = False
        self._observation = observation
        self._render_observation(selected)

    def _render_observation(self, selected: JobKey | None) -> None:
        observation = self._observation
        archive = observation.archive
        show_archived = self.query_one("#jobs-history-archived", Checkbox).value
        rows = tuple(
            row
            for row in observation.rows
            if archive is None
            or show_archived
            or not row.is_finished
            or row.archive_key not in archive
        )
        self._replace_rows(rows, selected)
        self.query_one("#jobs-history-archive", Button).disabled = archive is None or not any(
            row.is_finished for row in observation.rows
        )
        notes = list(observation.warnings)
        if observation.cleanup_pending:
            notes.append("Open Clean up… to review the pending group.")
        if not observation.rows and not notes:
            notes.append("No jobs found in this scope.")
        elif len(self._rows) < len(observation.rows):
            notes.append("Archived jobs are hidden.")
        if self._scope.checkout is None:
            notes.append("Set a source checkout to see build jobs.")
        self.query_one("#jobs-history-status", Static).update("\n".join(notes))

    def _replace_rows(self, rows: tuple[JobRow, ...], selected: JobKey | None = None) -> None:
        table = self.query_one(DataTable).clear()
        self._checked.intersection_update(row.cleanup_selection for row in rows)
        selected_row = 0
        for index, row in enumerate(rows):
            table.add_row(
                Text("✓" if row.cleanup_selection in self._checked else ""),
                Text(row.kind),
                Text(row.label),
                Text(row.state),
                Text(row.stage),
                Text(row.key.identifier[:8]),
                Text(row.created_at[:19] if row.created_at is not None else "time unknown"),
            )
            if selected is not None and row.matches(selected):
                selected_row = index
        self._rows = rows
        if rows:
            table.move_cursor(row=selected_row)
        self._update_summary()
        self._update_cleanup()

    @on(DataTable.RowHighlighted, "#jobs-history")
    def _update_summary(self) -> None:
        row = self._selected_row()
        primary = self.query_one("#jobs-history-open", Button)
        other = self.query_one("#jobs-history-other", Button)
        primary.disabled = row is None
        other.display = row is not None and row.has_tests
        other.disabled = not other.display
        primary.label = "Details"
        summary = self.query_one("#jobs-history-summary", Static)
        if row is None:
            summary.update("")
            return
        if row.has_tests:
            tests_first = self._primary_key(row).kind == "candidate-tests"
            primary.label = "Test details" if tests_first else "Build details"
            other.label = "Build details" if tests_first else "Test details"
        summary.update(
            f"{row.label} · {row.state} · {row.stage}\n"
            f"Next: {row.next_step} · {row.key.identifier[:8]} · "
            f"{row.created_at[:19] if row.created_at else 'time unknown'}"
        )

    @on(Button.Pressed, "#jobs-history-refresh")
    def _refresh_pressed(self) -> None:
        self.refresh_jobs()

    @on(Checkbox.Changed, "#jobs-history-archived")
    def _show_archived(self) -> None:
        if not self._reading:
            self._render_observation(self.selected_job)

    @on(Button.Pressed, "#jobs-history-archive")
    def _review_archive(self) -> None:
        archive = self._observation.archive
        if archive is None or self._reading or self.app.screen is not self.screen:
            return
        choices = tuple(
            (
                f"{row.kind}: {row.label} · {row.state} · {row.key.identifier[:8]}",
                row.archive_key,
            )
            for row in self._observation.rows
            if row.is_finished
        )
        if not choices:
            return
        scope = self._scope

        def finished_jobs() -> frozenset[ArchivedJob]:
            return frozenset(row.archive_key for row in observe_jobs(scope).rows if row.is_finished)

        self.app.push_screen(
            JobArchiveScreen(scope.prefix, choices, archive, finished_jobs),
            lambda saved: self.refresh_jobs() if saved else None,
        )

    def _selected_row(self) -> JobRow | None:
        if not self._rows:
            return None
        row = self.query_one(DataTable).cursor_row
        return self._rows[row] if 0 <= row < len(self._rows) else None

    def _update_cleanup(self) -> None:
        selectable = not self._reading and bool(self._rows)
        self.query_one("#jobs-history-check", Button).disabled = not selectable
        self.query_one("#jobs-history-check-finished", Button).disabled = not selectable or not any(
            row.is_finished for row in self._rows
        )
        button = self.query_one("#jobs-history-cleanup", Button)
        button.label = f"Clean up… ({len(self._checked)})" if self._checked else "Clean up…"
        button.disabled = self._reading or not (selectable or self._observation.cleanup_pending)

    @on(Button.Pressed, "#jobs-history-check")
    def _check_row(self) -> None:
        if not self._reading and (row := self._selected_row()) is not None:
            self._checked.symmetric_difference_update({row.cleanup_selection})
            self._replace_rows(self._rows, row.key)

    @on(Button.Pressed, "#jobs-history-check-finished")
    def _check_finished(self) -> None:
        if not self._reading:
            self._checked = {row.cleanup_selection for row in self._rows if row.is_finished}
            self._replace_rows(self._rows, self.selected_job)

    @on(Button.Pressed, "#jobs-history-cleanup")
    def _review_cleanup(self) -> None:
        if self._reading or self.app.screen is not self.screen:
            return
        selections = tuple(
            row.cleanup_selection for row in self._rows if row.cleanup_selection in self._checked
        )
        if not selections and (row := self._selected_row()) is not None:
            selections = (row.cleanup_selection,)
        self.app.push_screen(
            JobCleanupScreen(self._scope.prefix, selections),
            lambda changed: self.refresh_jobs() if changed else None,
        )

    @on(Button.Pressed, "#jobs-history-open")
    def _open_pressed(self) -> None:
        if self.app.screen is self.screen and (key := self.selected_job) is not None:
            self._open(key)

    @on(Button.Pressed, "#jobs-history-other")
    def _other_pressed(self) -> None:
        row = self._selected_row()
        if self.app.screen is self.screen and row is not None and row.tests_key is not None:
            self._open(row.tests_key if self._primary_key(row) == row.key else row.key)

    @on(DataTable.RowSelected, "#jobs-history")
    def _row_selected(self, event: DataTable.RowSelected) -> None:
        table = self.query_one(DataTable)
        if self._rows and event.row_key in table.rows and self.app.screen is self.screen:
            self._open(self._primary_key(self._rows[table.get_row_index(event.row_key)]))

    def _open(self, key: JobKey) -> None:
        if key.kind == "preparation":
            self.app.push_screen(
                PreparationJobsScreen(prefix=key.prefix, selected=key.identifier),
                lambda _: self.refresh_jobs(),
            )
        elif key.kind == "pinned-runtime":
            self.app.push_screen(
                PinnedJobDetailsScreen(key.prefix, key.identifier), lambda _: self.refresh_jobs()
            )
        elif key.checkout is not None:
            try:
                scope = BuildScope(key.checkout, key.prefix)
            except (OSError, ValueError) as error:
                self.notify(f"Could not open build job: {error}", severity="error")
                return
            if key.kind == "candidate-tests":
                self._open_candidate(scope, key.identifier)
                return
            self.app.push_screen(
                RuntimeJobsScreen(scope, selected=key.identifier), self._build_closed
            )

    def _open_candidate(self, scope: BuildScope, identifier: str) -> None:
        try:
            plan, job = read_runtime_build(scope, identifier)
        except (OSError, ValueError, RuntimeError) as error:
            self.notify(f"Could not open candidate job: {error}", severity="error")
            return
        attempt = (
            CandidateTestAttempt(identifier, job.attempt, job.image_id)
            if job.state == "succeeded" and job.attempt is not None and job.image_id is not None
            else None
        )
        self.app.push_screen(
            CandidateTestScreen(plan, existing=attempt, identifier=identifier),
            lambda _: self.refresh_jobs(),
        )

    def _build_closed(self, result: BuildJobResult) -> None:
        self.refresh_jobs()
        if self._on_build_closed is not None:
            self._on_build_closed(result)
