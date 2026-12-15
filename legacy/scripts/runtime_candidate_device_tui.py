"""Approve an offline device check separately from candidate builds and recipe tests."""

import asyncio
from subprocess import SubprocessError
from typing import ClassVar

import runtime_candidate_device as device
from runtime_build_jobs import BuildScope
from textual import on, work
from textual.app import ComposeResult
from textual.containers import Horizontal, Vertical, VerticalScroll
from textual.screen import ModalScreen
from textual.widgets import Button, Static

_ERRORS = (OSError, ValueError, RuntimeError, SubprocessError)


class CandidateDeviceCheckScreen(ModalScreen[None]):
    BINDINGS: ClassVar = [("escape", "close", "Back")]
    CSS = """
    CandidateDeviceCheckScreen { align: center middle; }
    #candidate-device-panel { width: 96%; height: 90%; border: round $accent; padding: 0 1; }
    #candidate-device-body { height: 1fr; }
    #candidate-device-status { height: auto; }
    #candidate-device-actions { height: 1; }
    #candidate-device-actions Button { margin-right: 1; min-width: 0; }
    """

    def __init__(self, scope: BuildScope, identifier: str, attempt: str, image_id: str) -> None:
        super().__init__()
        self._scope = scope
        self._identifier = identifier
        self._attempt = attempt
        self._image_id = image_id
        self._review: device.CandidateDeviceReview | None = None
        self.busy = False

    def compose(self) -> ComposeResult:
        with Vertical(id="candidate-device-panel"):
            yield Static("Check candidate runtime")
            with VerticalScroll(id="candidate-device-body"):
                yield Static("Inspecting image…", id="candidate-device-review", markup=False)
            yield Static("", id="candidate-device-status", markup=False)
            with Horizontal(id="candidate-device-actions"):
                yield Button("Run check", id="candidate-device-run", compact=True, disabled=True)
                yield Button("Back", id="candidate-device-close", compact=True)

    def on_mount(self) -> None:
        self._load()

    def _status(self, message: str) -> None:
        self.query_one("#candidate-device-status", Static).update(message)

    @work
    async def _load(self) -> None:
        content = self.query_one("#candidate-device-review", Static)
        try:
            review = await asyncio.to_thread(
                device.review_candidate_device_check, self._scope, self._identifier, self._attempt
            )
            if review.image_id != self._image_id:
                raise ValueError("The displayed image changed. Reopen the build job.")
        except _ERRORS as error:
            content.update(f"Cannot review the device check: {error}")
        else:
            self._review = review
            content.update(
                f"Runtime: {review.family}/{review.release}\n"
                f"Image: {review.image_id}\n"
                f"Docker daemon: {review.daemon}\n"
                "Run one offline GPU probe. No model data, recipe test, adoption, or service."
            )
            self.query_one("#candidate-device-run", Button).disabled = False

    @on(Button.Pressed, "#candidate-device-close")
    def action_close(self) -> None:
        if self.busy:
            self._status("Wait for the device check and its cleanup to finish.")
        else:
            self.dismiss()

    @on(Button.Pressed, "#candidate-device-run")
    def _approve(self) -> None:
        if self._review is None or self.busy:
            return
        review, self._review = self._review, None
        self.busy = True
        self.query_one("#candidate-device-run", Button).disabled = True
        self._status("Running the reviewed device check…")
        self._run(review)

    @work
    async def _run(self, review: device.CandidateDeviceReview) -> None:
        try:
            code = await asyncio.to_thread(device.run_candidate_device_check, review)
        except _ERRORS as error:
            self._status(f"Device check did not complete: {error}")
        else:
            self._status("Device check passed." if code == 0 else f"Device check failed ({code}).")
        finally:
            self.busy = False
