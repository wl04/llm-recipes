"""Dashboard-owned worker lifecycle for jobs whose progress screen can close."""

from rich.text import Text
from textual.app import App
from textual.message import Message
from textual.widgets import RichLog
from textual.worker import WorkerState

OWNED_JOB_GROUP = "dashboard-owned-job"


class JobRecorded(Message):
    """A backend published a job that Jobs can reopen."""


def owned_jobs_active[Result](app: App[Result]) -> bool:
    return any(
        worker.group == OWNED_JOB_GROUP
        and worker.state in {WorkerState.PENDING, WorkerState.RUNNING}
        for worker in app.workers
    )


def replace_log_tail(widget: RichLog, log: str) -> None:
    """Follow appended output only if the reader was at the end."""
    following = widget.is_vertical_scroll_end
    y = widget.scroll_y
    widget.clear()
    if log:
        widget.write(Text(log), scroll_end=following)
        if not following:
            widget.scroll_to(y=y, animate=False, immediate=True)
