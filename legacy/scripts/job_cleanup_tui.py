"""Review checked jobs and confirm only the eligible actions shown."""

import asyncio
from pathlib import Path
from subprocess import SubprocessError
from typing import ClassVar

from job_cleanup import (
    ApprovedCleanup,
    CleanupChoice,
    CleanupReview,
    CleanupSelection,
    apply_job_cleanup,
    pending_job_cleanup,
    resume_job_cleanup,
    review_job_cleanup,
    skip_pending_job_cleanup,
)
from textual import on, work
from textual.app import ComposeResult
from textual.containers import Horizontal, Vertical, VerticalScroll
from textual.screen import ModalScreen
from textual.widgets import Button, Static

_CHOICES: dict[str, CleanupChoice] = {
    "job-cleanup-leftovers": "leftovers",
    "job-cleanup-history": "history",
    "job-cleanup-candidate": "candidate",
}
_ERRORS = (OSError, ValueError, RuntimeError, SubprocessError)


class JobCleanupScreen(ModalScreen[bool]):
    BINDINGS: ClassVar = [("escape", "close", "Back")]
    CSS = """
    JobCleanupScreen { align: center middle; }
    #job-cleanup-frame { width: 96%; height: 90%; border: round $accent; padding: 0 1; }
    #job-cleanup-preview { height: 1fr; }
    JobCleanupScreen Horizontal { height: 1; }
    JobCleanupScreen Button { min-width: 0; margin-right: 1; }
    #job-cleanup-skip { display: none; }
    """

    def __init__(self, prefix: Path, selections: tuple[CleanupSelection, ...]) -> None:
        super().__init__()
        self._prefix = prefix
        self._selections = selections
        self._review: CleanupReview | None = None
        self._pending: ApprovedCleanup | None = None
        self._revision = 0
        self.busy = False
        self._changed = False

    def compose(self) -> ComposeResult:
        with Vertical(id="job-cleanup-frame"):
            yield Static("Clean up jobs")
            with Horizontal(id="job-cleanup-choices"):
                yield Button("Leftovers", id="job-cleanup-leftovers", compact=True)
                yield Button("Clear history", id="job-cleanup-history", compact=True)
                yield Button("Discard unused candidate", id="job-cleanup-candidate", compact=True)
            with VerticalScroll(id="job-cleanup-preview"):
                yield Static("Reading cleanup scope…", id="job-cleanup-details", markup=False)
                yield Static("", id="job-cleanup-status", markup=False)
            yield Button("Skip all untouched pending targets", id="job-cleanup-skip", compact=True)
            with Horizontal():
                yield Button(
                    "Confirm cleanup", id="job-cleanup-confirm", compact=True, disabled=True
                )
                yield Button("Back", id="job-cleanup-back", compact=True)

    def on_mount(self) -> None:
        self._request_review("leftovers")

    def _request_review(self, choice: CleanupChoice) -> None:
        self._revision += 1
        self._review = None
        self._pending = None
        self.query_one("#job-cleanup-confirm", Button).disabled = True
        self.query_one("#job-cleanup-details", Static).update("Reading cleanup scope…")
        self._status("")
        self._read_review(choice, self._revision)

    @work
    async def _read_review(self, choice: CleanupChoice, revision: int) -> None:
        try:
            pending = await asyncio.to_thread(pending_job_cleanup, self._prefix)
            review = (
                await asyncio.to_thread(review_job_cleanup, self._prefix, self._selections, choice)
                if pending is None
                else None
            )
        except _ERRORS as error:
            if revision == self._revision:
                self._status(f"Cleanup blocked: {error}")
            return
        if revision != self._revision:
            return
        self._pending, self._review = pending, review
        confirm = self.query_one("#job-cleanup-confirm", Button)
        if pending is not None:
            lines = [f"Resume only the approved {pending.choice} group ({pending.identifier}):"]
            for target in pending.targets:
                image = f" — {target.candidate_image}" if target.candidate_image is not None else ""
                lines.append(f"{_label(target.selection)} — {target.state}{image}")
            if any(target.state == "pending" for target in pending.targets):
                self.query_one("#job-cleanup-skip", Button).display = True
                lines.append(
                    "Skip keeps all pending targets in this group without deleting anything. "
                    "If cleanup has started for a pending target, resume instead."
                )
            confirm.label = "Resume cleanup"
            confirm.disabled = False
            self.query_one("#job-cleanup-choices", Horizontal).display = False
        else:
            assert review is not None
            lines = [
                f"Installation: {review.prefix}",
                f"Logical bytes selected: {review.bytes:,}. Actual disk savings: unknown.",
            ]
            if review.unknown_docker_bytes:
                lines.append("Docker layer savings: unknown")
            for item in review.items:
                state = "Eligible" if item.proof is not None else "Keep"
                lines.append(f"{_label(item.selection)}\n{state}: {item.detail}")
            if review.approvable:
                lines.append("Cleanup rechecks exact identities, writer leases, and mounts.")
            confirm.label = "Confirm cleanup"
            confirm.disabled = not review.approvable
        if not confirm.disabled:
            shown_choice = pending.choice if pending is not None else choice
            if shown_choice == "candidate":
                confirm.label = "Confirm exclusive disposal"
                lines.append(
                    "Review covers this installation, the owning Git registry and the receipted "
                    "Docker daemon. By confirming, you confirm that no outside or manual image "
                    "ID references exist and that no outside writer can change Docker tags, "
                    "containers or candidate references during disposal."
                )
            else:
                lines.append("Stop outside writers to the reviewed paths and quarantine.")
        self.query_one("#job-cleanup-details", Static).update("\n\n".join(lines))

    def action_close(self) -> None:
        if self.busy:
            self._status("Cleanup is running. Wait for the recorded result before closing.")
        else:
            self.dismiss(self._changed)

    @on(Button.Pressed)
    def _button_pressed(self, event: Button.Pressed) -> None:
        identifier = event.button.id or ""
        if identifier == "job-cleanup-back":
            self.action_close()
        elif identifier in _CHOICES and not self.busy:
            self._request_review(_CHOICES[identifier])
        elif identifier in {"job-cleanup-confirm", "job-cleanup-skip"} and not self.busy:
            self.busy = True
            self.query_one("#job-cleanup-confirm", Button).disabled = True
            self.query_one("#job-cleanup-skip", Button).disabled = True
            skip = identifier == "job-cleanup-skip"
            self._status("Checking pending targets…" if skip else "Rechecking approved actions…")
            self._apply(self._review, self._pending, skip=skip)

    def _status(self, text: str) -> None:
        self.query_one("#job-cleanup-status", Static).update(text)

    @work
    async def _apply(
        self, review: CleanupReview | None, pending: ApprovedCleanup | None, *, skip: bool
    ) -> None:
        self._changed = True
        try:
            if skip:
                if pending is None:
                    raise ValueError("Review the pending group before skipping")
                skipped = await asyncio.to_thread(skip_pending_job_cleanup, pending)
                remaining = any(t.state in {"deleting", "detached"} for t in pending.targets)
                self.query_one("#job-cleanup-details", Static).update(
                    "Reopen Cleanup to resume interrupted deletions." if remaining else ""
                )
                self._status("\n".join(f"Skipped: {_label(item)}" for item in skipped))
                return
            if pending is not None:
                blockers = await asyncio.to_thread(
                    resume_job_cleanup,
                    pending.prefix,
                    expected_group=pending.identifier,
                    confirm_exclusive=pending.choice == "candidate",
                )
            elif review is not None:
                blockers = await asyncio.to_thread(
                    apply_job_cleanup, review, confirm_exclusive=review.choice == "candidate"
                )
            else:
                raise ValueError("Review the cleanup group before confirming")
        except _ERRORS as error:
            self._status(f"Cleanup blocked: {error}")
        else:
            if blockers:
                self._status(
                    "Approved group remains pending. Reopen Cleanup to resume.\n"
                    + "\n".join(blockers)
                )
            else:
                self._status("The reviewed cleanup completed. Protected artifacts were kept.")
        finally:
            self.busy = False
            self.query_one("#job-cleanup-choices", Horizontal).display = False


def _label(selection: CleanupSelection) -> str:
    key = selection.key
    attempt = f" · {selection.attempt}" if selection.attempt else ""
    checkout = f" · {key.checkout}" if key.checkout else ""
    return f"{key.kind} {key.identifier}{attempt}{checkout}"
