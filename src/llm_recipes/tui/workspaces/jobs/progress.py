"""Mounted build summary from recorded job evidence."""

from rich.table import Table
from rich.text import Text
from textual.containers import Vertical, VerticalScroll
from textual.widgets import Static

from llm_recipes.application.contracts import Job, JobState
from llm_recipes.tui.components.frame import ScreenHeading, WorkspaceStrip, frame_margin
from llm_recipes.tui.components.inventory import plain
from llm_recipes.tui.reviews.presentation import build_daemon

_STAGES = {
    "register-packaged-bundle": ("Register package", "Registering the package"),
    "pull-base": ("Download base", "Downloading the pinned base"),
    "build-image": ("Build image", "Building the image"),
}


class BuildProgress(Vertical):
    """Keep live summaries and completion in the originating workspace."""

    DEFAULT_CSS = """
    BuildProgress { height: 1fr; }
    BuildProgress VerticalScroll { width: 100%; }
    BuildProgress .panels { height: auto; }
    BuildProgress .panel { height: auto; min-height: 7; padding: 1 2 0 2; background: $panel; }
    BuildProgress .caption { margin-bottom: 1; color: $secondary; text-style: bold; }
    BuildProgress .progress-notice { color: $warning; padding: 0 2; height: auto; }
    BuildProgress .session { margin-top: 1; min-height: 9; }
    BuildProgress.-side .panels { layout: horizontal; margin-right: 1; }
    BuildProgress.-side .panel { width: 1fr; min-height: 9; }
    BuildProgress.-side .session { margin: 0 0 0 3; }
    BuildProgress.-success .caption, BuildProgress.-success .badge { color: $success; }
    BuildProgress.-success .session { display: none; }
    """

    def __init__(self, workspace: str) -> None:
        self.heading = ScreenHeading()
        self.stage = Static(classes="caption")
        self.facts = Static()
        self.session = Static(classes="caption")
        self.steps = Static()
        self.panels = Vertical(
            Vertical(self.stage, self.facts, classes="panel"),
            Vertical(self.session, self.steps, classes="panel session"),
            classes="panels",
        )
        self.scroll = VerticalScroll(self.panels)
        self.notice = Static(classes="progress-notice")
        self.notice.display = False
        super().__init__(WorkspaceStrip(workspace), self.heading, self.scroll, self.notice)
        self.display = False

    def reflow(self, columns: int) -> None:
        margin = frame_margin(columns)
        success = self.has_class("-success")
        self.heading.styles.margin = (2 if columns >= 160 else 1, margin, 0, margin)
        inset = max(margin, (columns - 94) // 2) if success else margin
        self.scroll.styles.padding = (2 if success or columns >= 120 else 1, inset, 0, inset)
        self.set_class(columns >= 120 and not success, "-side")

    def show_job(self, job: Job, now: float, title: str, detail: str, *, local: bool) -> None:
        success = job.state == JobState.SUCCEEDED
        self.set_class(success, "-success")
        self.reflow(self.app.size.width)
        self.heading.show_target(title, "Succeeded" if success else "Running", detail=detail)
        self.session.update("This session" if local else "Build steps")
        stage = "Build in progress"
        note = ""
        steps = Table.grid(expand=True)
        steps.add_column(ratio=1)
        steps.add_column(justify="right")
        muted = self.app.get_theme_variable_defaults()["launcher-muted"]
        for index, step in enumerate(job.review.steps):
            name, activity = _STAGES.get(step.kind, (step.kind, step.kind))
            progress = job.progress[index] if index < len(job.progress) else None
            status, style = "No evidence", muted
            if progress:
                status = progress.state.capitalize()
                if progress.state == "running":
                    stage = activity
                    status = "Running…"
                    style = "bold " + self.app.get_theme_variable_defaults()["launcher-key"]
                    if step.kind == "pull-base" and progress.total is None:
                        note = "Transfer size unknown"
                    if progress.detail:
                        note = " · ".join(filter(None, (note, plain(progress.detail))))
                elif progress.state == "succeeded":
                    status, style = "Done", str(self.app.current_theme.success)
                elif progress.state == "unstarted":
                    status = "Pending"
            steps.add_row(Text(f"{index + 1}   {plain(name)}"), Text(plain(status), style))
        self.steps.update(steps)
        if success:
            stage = f"Build completed on {build_daemon(job.review)}"
            note = "No model was started or tested."
        self.stage.update(Text(plain(stage)))
        completed = sum(p.state == "succeeded" for p in job.progress)
        elapsed = ""
        end = job.ended_at if success else now
        if job.started_at is not None and end is not None and end >= job.started_at:
            minutes, seconds = divmod(int(end - job.started_at), 60)
            elapsed = f"{minutes:02}:{seconds:02} elapsed"
        facts = Table.grid(expand=True)
        facts.add_column(ratio=1)
        facts.add_column(justify="right")
        facts.add_row(f"{completed} of {len(job.review.steps)} steps complete", elapsed)
        if note:
            facts.add_row(Text(note, "" if success else muted))
        self.facts.update(facts)
        self.display = True
