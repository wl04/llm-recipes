"""Review a reversible change to the visibility of finished jobs."""

import asyncio
from collections.abc import Callable
from pathlib import Path
from typing import ClassVar

from job_archive import ArchivedJob, save_job_archive
from textual import on, work
from textual.app import ComposeResult
from textual.containers import Horizontal, Vertical
from textual.screen import ModalScreen
from textual.widgets import Button, SelectionList, Static


class JobArchiveScreen(ModalScreen[bool]):
    BINDINGS: ClassVar = [("escape", "back", "Back")]
    CSS = """
    JobArchiveScreen { align: center middle; }
    #job-archive-frame { width: 96%; height: 90%; border: round $accent; padding: 0 1; }
    #job-archive-choices { height: 1fr; }
    #job-archive-status { height: auto; }
    #job-archive-actions { height: 1; }
    #job-archive-actions Button { min-width: 0; margin-right: 1; }
    """

    def __init__(
        self,
        prefix: Path,
        choices: tuple[tuple[str, ArchivedJob], ...],
        archive: frozenset[ArchivedJob],
        finished_jobs: Callable[[], frozenset[ArchivedJob]],
    ) -> None:
        super().__init__()
        self._prefix = prefix
        self._choices = choices
        self._archive = archive
        self._finished_jobs = finished_jobs
        self._saving = False

    def compose(self) -> ComposeResult:
        with Vertical(id="job-archive-frame"):
            yield Static("Archive finished jobs")
            yield Static("Checked jobs are hidden from normal history. No files are deleted.")
            yield SelectionList[ArchivedJob](
                *((label, key, key in self._archive) for label, key in self._choices),
                id="job-archive-choices",
            )
            yield Static("", id="job-archive-status", markup=False)
            with Horizontal(id="job-archive-actions"):
                yield Button("Select all finished", id="job-archive-all", compact=True)
                yield Button("Save archive", id="job-archive-save", compact=True, variant="primary")
                yield Button("Back", id="job-archive-back", compact=True)

    def action_back(self) -> None:
        if not self._saving:
            self.dismiss(False)

    @on(Button.Pressed, "#job-archive-back")
    def _back(self) -> None:
        self.action_back()

    @on(Button.Pressed, "#job-archive-all")
    def _select_finished(self) -> None:
        if not self._saving:
            self.query_one(SelectionList).select_all()

    @on(Button.Pressed, "#job-archive-save")
    def _confirm(self) -> None:
        if self._saving:
            return
        self._saving = True
        picker = self.query_one(SelectionList)
        picker.disabled = True
        reviewed = {job for _, job in self._choices}
        updated = (self._archive - reviewed) | set(picker.selected)
        self._save(updated)

    def _save_reviewed(self, archive: frozenset[ArchivedJob]) -> None:
        changed = archive ^ self._archive
        if changed and not changed <= self._finished_jobs():
            raise ValueError("The reviewed jobs changed. Reopen the archive review.")
        if changed:
            save_job_archive(self._prefix, archive, expected=self._archive)

    @work
    async def _save(self, archive: frozenset[ArchivedJob]) -> None:
        try:
            await asyncio.to_thread(self._save_reviewed, archive)
        except (OSError, ValueError, RuntimeError) as error:
            self._saving = False
            self.query_one(SelectionList).disabled = False
            self.query_one("#job-archive-status", Static).update(str(error))
        else:
            self.dismiss(True)
