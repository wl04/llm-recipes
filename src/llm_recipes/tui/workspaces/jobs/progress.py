"""Compact job progress and outcomes from recorded evidence."""

from rich.table import Table
from rich.text import Text
from textual.containers import Vertical, VerticalScroll
from textual.widgets import Static

from llm_recipes.application.contracts import Job, JobState
from llm_recipes.tui.components.frame import ScreenHeading, WorkspaceStrip, frame_margin, roomy_rows
from llm_recipes.tui.components.inventory import plain
from llm_recipes.tui.reviews.presentation import build_daemon, preparation_step, size
from llm_recipes.tui.workspaces.jobs.launch import StartProgress
from llm_recipes.tui.workspaces.jobs.presentation import STATUS, elapsed_clock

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
    BuildProgress .progress-notice { color: $warning; padding: 0 2; height: auto; }
    BuildProgress.-success .session, BuildProgress.-start .session { display: none; }
    BuildProgress.-warning .caption, BuildProgress.-warning .badge { color: $warning; }
    """

    def __init__(self, workspace: str) -> None:
        self.heading = ScreenHeading()
        self.stage = Static(classes="caption")
        self.facts = Static()
        self.identity = Static()
        self.session = Static(classes="caption")
        self.steps = Static()
        self.panels = Vertical(
            Vertical(self.stage, self.facts, self.identity, classes="panel"),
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
        single = self.has_class("-success") or self.has_class("-start")
        self.heading.align_below_strip(columns)
        inset = max(margin, (columns - 94) // 2) if single else margin
        self.scroll.styles.padding = (2 if single or columns >= 120 else 1, inset, 0, inset)
        self.set_class(columns >= 120 and not single, "-side")
        gap = int(roomy_rows(self.app.size))
        padding = (gap, 0, gap, 0)
        for widget in (self.steps, self.facts):
            grid = widget.content
            if isinstance(grid, Table) and grid.padding != padding:
                grid.padding = padding
                widget.update(grid)

    def show_start(self, progress: StartProgress, *, local: bool) -> None:
        job = progress.job
        facts = dict(job.review.facts)
        name = plain(facts.get("profile_name", job.review.target))
        revision = plain(facts.get("profile_revision", "?"))
        self.set_class(True, "-start")
        self.set_class(progress.state == "Ready", "-success")
        self.set_class(progress.state not in {"Ready", "Queued", "Running", "Starting"}, "-warning")
        self.heading.show_target(f"{name}  ·  r{revision}", progress.state)
        self.stage.update(Text(progress.stage))
        rows = Table.grid(expand=True, padding=(0, 1))
        rows.add_column(ratio=1)
        rows.add_column(justify="right")
        for label, value in progress.rows:
            style = self.app.current_theme.success if value in {"Done", "Confirmed"} else ""
            rows.add_row(Text(label), Text(value, style or ""))
        self.facts.update(rows)
        self.identity.display = local and not job.state.terminal
        if self.identity.display:
            self.identity.update(Text("Keep the launcher open. Quit is unavailable."))
        self.reflow(self.app.size.width)
        self.display = True

    def show_job(self, job: Job, now: float, title: str, detail: str, *, local: bool) -> None:
        build = job.review.operation == "runtimes.build"
        success = job.state == JobState.SUCCEEDED
        self.set_class(success, "-success")
        label, _, guidance = STATUS[job.state].partition(" / ")
        self.heading.show_target(title, label, detail=detail)
        self.session.update(
            "This session" if local else "Build steps" if build else "Preparation steps"
        )
        stage = (
            "Build in progress" if build and job.state == JobState.RUNNING else STATUS[job.state]
        )
        note = ""
        steps = Table.grid(expand=True)
        steps.add_column(ratio=1)
        steps.add_column(justify="right")
        muted = self.app.get_theme_variable_defaults()["launcher-muted"]
        for index, step in enumerate(job.review.steps):
            if build:
                name, activity = _STAGES.get(step.kind, (step.kind, step.kind))
            else:
                name = preparation_step(step)
                activity = f"Running: {name}"
            progress = job.progress[index] if index < len(job.progress) else None
            status, style = "No evidence", muted
            if progress:
                status = progress.state.capitalize()
                if progress.state == "running":
                    stage = activity
                    status = "Running…"
                    style = "bold " + self.app.get_theme_variable_defaults()["launcher-key"]
                    if step.kind in ("pull-base", "pull-image", "download"):
                        note = (
                            "Transfer size unknown"
                            if progress.total is None
                            else f"Transfer: {size(progress.completed)} / {size(progress.total)}"
                        )
                    if progress.detail:
                        note = " · ".join(filter(None, (note, plain(progress.detail))))
                elif progress.state == "succeeded":
                    status, style = "Done", str(self.app.current_theme.success)
                elif progress.state == "unstarted":
                    status = "Pending"
                    if job.state == JobState.BLOCKED and not note:
                        note = plain(progress.detail)
                elif (
                    not build and progress.state in ("failed", "uncertain", "blocked") and not note
                ):
                    note = plain(progress.detail)
            steps.add_row(Text(f"{index + 1}   {plain(name)}"), Text(plain(status), style))
        self.steps.update(steps)
        if success:
            stage = (
                f"Build completed on {build_daemon(job.review)}"
                if build
                else "Preparation complete"
            )
            note = (
                "No model was started or tested." if build else "No persistent service was started."
            )
        elif not build and job.state == JobState.RUNNING and not note:
            note = guidance.capitalize()
        self.stage.update(Text(plain(stage)))
        completed = sum(p.state == "succeeded" for p in job.progress[: len(job.review.steps)])
        clock = elapsed_clock(job.state, job.started_at, job.ended_at, now)
        elapsed = f"{clock} elapsed" if clock else ""
        facts = Table.grid(expand=True)
        facts.add_column(ratio=1)
        facts.add_column(justify="right")
        facts.add_row(f"{completed} of {len(job.review.steps)} steps complete", elapsed)
        if note:
            facts.add_row(Text(note, "" if success else muted))
        if local and job.state == JobState.CANCELLING:
            facts.add_row(
                Text("Keep the launcher open.", muted), Text("Quit is unavailable.", muted)
            )
            facts.add_row(Text("Back hides progress.", muted))
        self.identity.display = not build
        if not build:
            self.identity.update(Text(plain(f"Job: {job.id}"), muted))
        self.facts.update(facts)
        self.reflow(self.app.size.width)
        self.display = True
