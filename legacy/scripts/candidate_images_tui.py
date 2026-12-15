"""Choose a recorded candidate without performing live inspection on navigation."""

import asyncio
from typing import ClassVar

from candidate_admission import require_candidate_admission
from candidate_tests_tui import CandidateTestScreen
from runtime_build_jobs import BuildScope, list_runtime_builds, read_successful_runtime_build
from runtime_candidate_tests import CandidateTestAttempt
from textual import on, work
from textual.app import ComposeResult
from textual.binding import Binding
from textual.containers import Horizontal, Vertical
from textual.screen import ModalScreen
from textual.widgets import Button, DataTable, Static


class CandidateImagesScreen(ModalScreen[None]):
    BINDINGS: ClassVar = [Binding("escape", "back", "Back")]
    AUTO_FOCUS = "#candidate-images"
    CSS = """
    CandidateImagesScreen { align: center middle; }
    #images-panel { width: 96%; max-width: 100; height: 90%; border: round $accent; }
    #candidate-images { height: 1fr; }
    #images-panel Horizontal { height: 1; }
    """

    def __init__(self, scope: BuildScope, family: str) -> None:
        super().__init__()
        self._scope = scope
        self._family = family
        self._attempts: list[CandidateTestAttempt] = []

    def compose(self) -> ComposeResult:
        with Vertical(id="images-panel"):
            yield Static(f"Test existing image · {self._family}", markup=False)
            yield DataTable[str](id="candidate-images", cursor_type="row")
            yield Static("Reading build history…", id="images-status", markup=False)
            with Horizontal():
                yield Button("Back", id="images-back", compact=True)
                yield Button("Choose recipes…", id="images-choose", compact=True, disabled=True)

    def _candidates(self) -> tuple[list[tuple[str, CandidateTestAttempt]], bool]:
        skipped = False

        def unreadable() -> None:
            nonlocal skipped
            skipped = True

        items = []
        for label, job in list_runtime_builds(self._scope, on_unreadable=unreadable):
            family, _, release = label.partition("/")
            if family != self._family or job.state != "succeeded":
                continue
            if not job.attempt or not job.image_id:
                continue
            try:
                require_candidate_admission(self._scope, job)
            except OSError, ValueError:
                skipped = True
                continue
            attempt = CandidateTestAttempt(job.identifier, job.attempt, job.image_id)
            items.append((job.created_at or "", release, attempt))
        items.sort(key=lambda item: item[0], reverse=True)
        return [(release, attempt) for _, release, attempt in items], skipped

    @work
    async def on_mount(self) -> None:
        table = self.query_one(DataTable)
        table.add_columns("Image ID", "Build", "Release")
        status = self.query_one("#images-status", Static)
        try:
            candidates, skipped = await asyncio.to_thread(self._candidates)
        except (OSError, ValueError, RuntimeError) as error:
            status.update(f"Cannot read builds: {error}")
            return
        for release, attempt in candidates:
            self._attempts.append(attempt)
            table.add_row(attempt.image_id[7:19], attempt.identifier[:8], release)
        message = "The image is checked again before use." if candidates else "No eligible builds."
        if skipped:
            message += " Unreadable or discarded builds omitted."
        status.update(message)
        self.query_one("#images-choose", Button).disabled = not candidates

    @on(Button.Pressed, "#images-back")
    def action_back(self) -> None:
        self.dismiss()

    @on(Button.Pressed, "#images-choose")
    @on(DataTable.RowSelected, "#candidate-images")
    @work(exclusive=True)
    async def _choose(self) -> None:
        if not self._attempts:
            return
        attempt = self._attempts[self.query_one(DataTable).cursor_row]
        try:
            plan, job = await asyncio.to_thread(
                read_successful_runtime_build, self._scope, attempt.identifier
            )
            if (plan.family, job.attempt, job.image_id) != (
                self._family,
                attempt.attempt,
                attempt.image_id,
            ):
                raise ValueError("Build attempt changed; reopen the image list.")
        except (OSError, ValueError, RuntimeError) as error:
            self.query_one("#images-status", Static).update(str(error))
            return
        if self.app.screen is self:
            self.app.push_screen(CandidateTestScreen(plan, existing=attempt))
