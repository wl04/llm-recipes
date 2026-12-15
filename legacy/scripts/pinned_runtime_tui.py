"""Review installed pinned preparation and inspect its prefix-scoped job history."""

import asyncio
import subprocess
from functools import partial
from pathlib import Path
from typing import ClassVar

from job_progress_tui import OWNED_JOB_GROUP, JobRecorded
from pinned_runtime_jobs import (
    PinnedJob,
    PinnedRuntimeReview,
    cancel_pinned_job,
    check_pinned_device,
    prepare_pinned_runtime,
    preview_pinned_runtime,
    read_pinned_job,
    read_pinned_log,
    reconcile_pinned_job,
)
from textual import on, work
from textual.app import App, ComposeResult
from textual.containers import Horizontal, Vertical, VerticalScroll
from textual.screen import ModalScreen
from textual.widgets import Button, Static

_PINNED_CSS = """
PinnedRuntimeReviewScreen, PinnedJobDetailsScreen { align: center middle; }
.pinned-panel { width: 96%; height: 92%; border: round $accent; padding: 0 1; }
.pinned-scroll { height: 1fr; }
.pinned-status { height: auto; max-height: 3; }
.pinned-actions { height: 1; }
.pinned-actions Button { min-width: 0; margin-right: 1; }
"""
_ERRORS = (OSError, ValueError, RuntimeError, subprocess.SubprocessError)


def _review_text(review: PinnedRuntimeReview) -> str:
    plan, decision = review.plan, review.decision
    return "\n".join(
        (
            f"Release: {review.runtime.locator}",
            f"Declared tag: {plan.image}",
            f"Image: {decision.status} · {decision.detail}",
            f"Image ID: {decision.image_id or 'not available'}",
            f"Installation: {review.prefix}",
            f"Installed stamp SHA-256: {review.installation.digest}",
            f"Descriptor: {review.runtime.descriptor_path}",
            f"Context: {plan.runtime / 'container'}",
            f"Build fingerprint: {plan.fingerprint}",
            f"Docker daemon: {review.daemon} ({review.engine.endpoint})",
            "",
            "Preparation uses no GPU and does not prepare models or change recipe selections. "
            "Docker may fetch pinned build dependencies when the tag is missing. "
            "Use only a tag managed exclusively by this launcher account.",
            "Check device runs a separate, offline GPU probe for the inspected image ID.",
        )
    )


def _job_text(job: PinnedJob) -> str:
    return "\n".join(
        (
            f"{job.state.replace('-', ' ').capitalize()} · {job.stage}",
            job.detail,
            *(
                ("Use Reconcile if preparation was interrupted; cancellation is only a request.",)
                if job.unresolved
                else ()
            ),
            f"Release: {job.locator}",
            f"Declared tag: {job.tag}",
            f"Reviewed: {job.reviewed} {job.reviewed_id or ''}".rstrip(),
            f"Result ID: {job.image_id or 'none recorded'}",
            f"Installation: {job.prefix}",
            f"Installed stamp SHA-256: {job.installation}",
            f"Build fingerprint: {job.fingerprint}",
            f"Docker daemon: {job.daemon} ({job.endpoint})",
            f"Job: {job.identifier} · {job.created_at}",
        )
    )


class PinnedRuntimeReviewScreen(ModalScreen[str | None]):
    BINDINGS: ClassVar = [("escape", "close", "Back")]
    CSS = _PINNED_CSS

    def __init__(self, prefix: Path, locator: str, *, check_only: bool = False) -> None:
        super().__init__()
        self._prefix = prefix
        self._locator = locator
        self._check_only = check_only
        self._review: PinnedRuntimeReview | None = None
        self._job_id: str | None = None
        self._preparing = False
        self._hidden = False
        self.busy = False

    def compose(self) -> ComposeResult:
        with Vertical(classes="pinned-panel"):
            yield Static("Check runtime device" if self._check_only else "Prepare pinned runtime")
            with VerticalScroll(classes="pinned-scroll", id="pinned-scroll"):
                yield Static("Loading review…", id="pinned-details", markup=False)
                yield Static("", id="pinned-log", markup=False)
            yield Static("", id="pinned-status", classes="pinned-status", markup=False)
            with Horizontal(classes="pinned-actions"):
                approve = Button("Prepare", id="pinned-approve", compact=True, disabled=True)
                approve.display = not self._check_only
                yield approve
                yield Button(
                    "Run check" if self._check_only else "Check device",
                    id="pinned-device",
                    compact=True,
                    disabled=True,
                )
                yield Button("Reload", id="pinned-reload", compact=True)
                yield Button("Back", id="pinned-back", compact=True)
            with Horizontal(classes="pinned-actions"):
                yield Button("Cancel job", id="pinned-cancel", compact=True, disabled=True)
                yield Button("View job", id="pinned-view-job", compact=True, disabled=True)

    def on_mount(self) -> None:
        self._request_review()
        self.set_interval(0.5, self._refresh_progress)

    def _status(self, text: str) -> None:
        self.query_one("#pinned-status", Static).update(text)

    def _actions(self) -> None:
        review = self._review
        status = review.decision.status if review is not None else None
        approve = self.query_one("#pinned-approve", Button)
        approve.label = {"missing": "Build image", "available": "Reuse image"}.get(
            status or "", "Prepare"
        )
        approve.disabled = self._check_only or self.busy or status not in {"missing", "available"}
        self.query_one("#pinned-device", Button).disabled = self.busy or status != "available"
        self.query_one("#pinned-reload", Button).disabled = self.busy
        self.query_one("#pinned-cancel", Button).disabled = not (self._preparing and self._job_id)
        view = self.query_one("#pinned-view-job", Button)
        view.disabled = not self._preparing and (self.busy or self._job_id is None)
        view.label = "Hide progress" if self._job_id is None and self._preparing else "View job"

    def _request_review(self) -> None:
        self._review = None
        self._job_id = None
        self._actions()
        self.query_one("#pinned-details", Static).update("Loading review…")
        self.query_one("#pinned-log", Static).update("")
        self._status("Inspecting the installed tag…")
        self._load()

    @work(exclusive=True, group="pinned-review")
    async def _load(self) -> None:
        try:
            review = await asyncio.to_thread(preview_pinned_runtime, self._prefix, self._locator)
        except _ERRORS as error:
            self._status(f"Inspection unavailable: {error}")
        else:
            self._review = review
            self.query_one("#pinned-details", Static).update(_review_text(review))
            self.query_one("#pinned-log", Static).update("")
            self.query_one("#pinned-scroll", VerticalScroll).scroll_home(animate=False)
            self._status("Review the installed inputs and choose an action.")
        self._actions()

    def action_close(self) -> None:
        if self.busy:
            self._status("Wait for this action to finish. Use Cancel job to request a build stop.")
        else:
            self.dismiss(None)

    @on(Button.Pressed)
    def _pressed(self, event: Button.Pressed) -> None:
        match event.button.id:
            case "pinned-back":
                self.action_close()
            case "pinned-reload" if not self.busy:
                self._request_review()
            case "pinned-view-job" if self._preparing or (not self.busy and self._job_id):
                self._hidden = True
                self.dismiss(self._job_id)
            case "pinned-cancel" if self._preparing and self._job_id is not None:
                self._cancel(self._job_id)
            case "pinned-approve" | "pinned-device" if not self.busy and self._review is not None:
                if self._check_only and event.button.id == "pinned-approve":
                    return
                review, self._review = self._review, None
                self.busy = True
                self._preparing = event.button.id == "pinned-approve"
                if self._preparing:
                    self._job_id = None
                self._actions()
                if self._preparing:
                    self._status("Starting the reviewed pinned preparation…")
                    self.app.run_worker(
                        partial(self._prepare, self.app, review),
                        thread=True,
                        group=OWNED_JOB_GROUP,
                    )
                else:
                    self._status("Running the explicit model-free device check…")
                    self._check_device(review)

    @work
    async def _cancel(self, identifier: str) -> None:
        try:
            await asyncio.to_thread(cancel_pinned_job, self._prefix, identifier)
        except _ERRORS as error:
            status = f"Cancellation request failed: {error}"
        else:
            status = "Cancellation requested; a request is not a confirmed stop."
        if not self._hidden and self._preparing and identifier == self._job_id:
            self._status(status)

    def _started(self, job: PinnedJob) -> None:
        self._job_id = job.identifier
        self.app.post_message(JobRecorded())
        if self._hidden:
            return
        self._actions()

    def _prepare(self, app: App[object], review: PinnedRuntimeReview) -> None:
        try:
            job = prepare_pinned_runtime(
                review, on_job=lambda record: app.call_from_thread(self._started, record)
            )
        except _ERRORS as error:
            app.call_from_thread(self._finished, f"Preparation did not complete: {error}")
        else:
            app.call_from_thread(self._finished, job.detail, job)

    @work
    async def _check_device(self, review: PinnedRuntimeReview) -> None:
        try:
            code = await asyncio.to_thread(check_pinned_device, review)
        except _ERRORS as error:
            self._finished(f"Device check did not complete: {error}")
        else:
            self._finished(
                "Device check passed." if code == 0 else f"Device check failed ({code})."
            )

    def _finished(self, status: str, job: PinnedJob | None = None) -> None:
        self.busy = self._preparing = False
        if self._hidden:
            self.app.notify(
                status,
                title="Pinned runtime",
                severity="error" if job is None else "information",
            )
            return
        self._status(status)
        self._actions()
        if job is not None:
            self.query_one("#pinned-details", Static).update(_job_text(job))
        self._refresh_progress()

    def _refresh_progress(self) -> None:
        if self._job_id is not None:
            self._read_progress(self._job_id)

    @work(exclusive=True, group="pinned-progress")
    async def _read_progress(self, identifier: str) -> None:
        try:
            job, log = await asyncio.to_thread(_read_job_details, self._prefix, identifier)
        except _ERRORS as error:
            if self._hidden:
                return
            self.query_one("#pinned-log", Static).update(f"Could not read progress: {error}")
            return
        if self._hidden:
            return
        if identifier == self._job_id and (self._preparing or self._review is None):
            self.query_one("#pinned-details", Static).update(_job_text(job))
            self.query_one("#pinned-log", Static).update(log)


def _read_job_details(prefix: Path, identifier: str) -> tuple[PinnedJob, str]:
    return read_pinned_job(prefix, identifier), read_pinned_log(prefix, identifier)


class PinnedJobDetailsScreen(ModalScreen[None]):
    BINDINGS: ClassVar = [("escape", "close", "Back")]
    CSS = _PINNED_CSS

    def __init__(self, prefix: Path, identifier: str) -> None:
        super().__init__()
        self._prefix = prefix
        self._identifier = identifier
        self._job: PinnedJob | None = None
        self.busy = False

    def compose(self) -> ComposeResult:
        with Vertical(classes="pinned-panel"):
            yield Static("Pinned runtime job")
            with VerticalScroll(classes="pinned-scroll"):
                yield Static("Reading job…", id="pinned-job-details", markup=False)
                yield Static("", id="pinned-job-log", markup=False)
            yield Static("", id="pinned-job-status", classes="pinned-status", markup=False)
            with Horizontal(classes="pinned-actions"):
                yield Button("Cancel job", id="pinned-job-cancel", compact=True, disabled=True)
                yield Button("Reconcile", id="pinned-job-reconcile", compact=True, disabled=True)
                yield Button("Back", id="pinned-job-back", compact=True)

    def on_mount(self) -> None:
        self._refresh()
        self.set_interval(0.75, self._refresh)

    def action_close(self) -> None:
        if not self.busy:
            self.dismiss(None)

    def _actions(self) -> None:
        disabled = self.busy or self._job is None or not self._job.unresolved
        for selector in ("#pinned-job-cancel", "#pinned-job-reconcile"):
            self.query_one(selector, Button).disabled = disabled

    def _refresh(self) -> None:
        if not self.busy:
            self._read_details()

    @work(exclusive=True, group="pinned-job-details")
    async def _read_details(self) -> None:
        try:
            job, log = await asyncio.to_thread(_read_job_details, self._prefix, self._identifier)
        except _ERRORS as error:
            text = f"Could not read job: {error}"
            self._job = None
            log = ""
        else:
            text = _job_text(job)
            self._job = job
        self.query_one("#pinned-job-details", Static).update(text)
        self.query_one("#pinned-job-log", Static).update(log)
        self._actions()

    @on(Button.Pressed)
    def _pressed(self, event: Button.Pressed) -> None:
        if event.button.id == "pinned-job-back":
            self.action_close()
        elif not self.busy and self._job is not None and self._job.unresolved:
            self.busy = True
            self._actions()
            self._act(cancel=event.button.id == "pinned-job-cancel")

    @work
    async def _act(self, *, cancel: bool) -> None:
        try:
            if cancel:
                await asyncio.to_thread(cancel_pinned_job, self._prefix, self._identifier)
                status = "Cancellation requested; use Reconcile to check for a confirmed stop."
            else:
                job = await asyncio.to_thread(reconcile_pinned_job, self._prefix, self._identifier)
                status = job.detail
        except _ERRORS as error:
            status = str(error)
        self.query_one("#pinned-job-status", Static).update(status)
        self.busy = False
        self._refresh()
