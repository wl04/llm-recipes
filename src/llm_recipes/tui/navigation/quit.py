"""One exit decision, bound to the visible edits and the active store's unfinished jobs."""

from collections.abc import Callable
from dataclasses import dataclass

from rich.text import Text
from textual.app import ComposeResult
from textual.containers import Vertical
from textual.widgets import Static

from llm_recipes.application.contracts import JobState, Snapshot, Workspace
from llm_recipes.application.models.importing import IMPORT
from llm_recipes.domain.contracts import Problem
from llm_recipes.tui.components.frame import ScreenHeading, frame_margin
from llm_recipes.tui.components.inventory import plain
from llm_recipes.tui.navigation.dialogs import Dialog, ResizeGuard, confirmation_blocked, undersized
from llm_recipes.tui.navigation.registry import Action, Context
from llm_recipes.tui.observations.reads import Reads


def operation_label(operation: str, target: str) -> str:
    action = {"runtimes.build": "Build", IMPORT: "Import"}.get(operation, operation)
    return plain(f"{action} {target}")


@dataclass(frozen=True, slots=True)
class PendingJob:
    key: str
    operation: str
    state: str
    target: str

    @property
    def label(self) -> str:
        if self.operation == IMPORT and self.target:
            return f"Import {plain(self.target)}"
        return plain(self.operation)

    @property
    def identity_line(self) -> str:
        return plain(f"{self.label} · {self.key} · {self.state}")


@dataclass(frozen=True, slots=True)
class Effects:
    edits: tuple[str, ...]
    jobs: tuple[PendingJob, ...] | None

    def describe(self, store: str) -> str:
        return "\n".join((*self.edit_lines(), *self.work_lines(store)))

    def edit_lines(self) -> list[str]:
        if self.edits:
            lines = (plain(line) for edit in self.edits for line in edit.splitlines())
            return ["Edits will be lost", *lines]
        return ["No unsaved changes."]

    def work_lines(self, store: str) -> list[str]:
        if self.jobs is None:
            lines = ["Detached jobs may continue. Check Jobs after reopening."]
        elif self.jobs:
            job = self.jobs[0]
            lines = ["Quit will not cancel work"]
            lines.append(job.identity_line)
            if len(self.jobs) > 1:
                lines.append(f"And {len(self.jobs) - 1} other unfinished jobs.")
            lines.append(plain(f"Store: {store}"))
        else:
            lines = ["No unfinished jobs."]
        lines.append("Running services are not stopped.")
        return lines

    @property
    def running(self) -> bool:
        return bool(self.jobs and len(self.jobs) == 1 and self.jobs[0].state == JobState.RUNNING)

    @property
    def state(self) -> str:
        if self.edits:
            return "Unsaved"
        if self.jobs is None:
            return "Jobs unknown"
        if not self.jobs:
            return "No active jobs"
        if self.running:
            return "1 running job"
        return "1 unfinished job" if len(self.jobs) == 1 else f"{len(self.jobs)} unfinished jobs"


def unfinished(snapshot: Snapshot | Problem, store: str) -> tuple[PendingJob, ...] | None:
    if (
        isinstance(snapshot, Problem)
        or snapshot.scope != Workspace.JOBS
        or snapshot.store != store
        or not snapshot.fresh
        or snapshot.problem
        or snapshot.blockers
    ):
        return None
    active = {state for state in JobState if not state.terminal}
    return tuple(
        PendingJob(row.key, row.label, row.state, row.summary)
        for row in snapshot.rows
        if row.state in active
    )


@dataclass(frozen=True, slots=True)
class QuitBlocker:
    operation: str
    guidance: str


class QuitDialog(Dialog):
    AUTO_FOCUS = "ActionButton"

    def __init__(
        self,
        *,
        compact: bool,
        edits: Callable[[], tuple[str, ...]],
        reads: Reads,
        store: str = "",
        workspace: Workspace | None = None,
        jobs: Callable[[], Snapshot] | None = None,
        blocker: Callable[[], QuitBlocker | None] | None = None,
    ) -> None:
        super().__init__("quit", screen_id="compact-quit" if compact else "quit")
        self.compact = compact
        self.edits = edits
        self.reads = reads
        self.store = store
        self.workspace = workspace
        self.jobs = jobs
        self.blocker = blocker
        self.refusal: QuitBlocker | None = None
        self.prompt = Static("Close the launcher?", classes="title")
        self.body.add_class("quit-description")
        self.effects: Effects | None = None
        self.notice = ""
        self.description = ""
        self.panel = Vertical(classes="dialog")
        self.heading = ScreenHeading()
        self.cards = Vertical(id="quit-panels")
        self.primary = Static(id="quit-effects")
        self.work = Static(id="quit-work")

    def compose(self) -> ComposeResult:
        with self.panel:
            yield self.prompt
            yield self.body
            yield self.heading
            with self.cards:
                yield self.primary
                yield self.work
            yield self.bar

    def on_mount(self) -> None:
        self.review()

    def review(self, *, confirm: bool = False) -> None:
        # Restoring a covered refusal is not a new request to quit.
        if self.refusal:
            self.present_bar()
            return
        previous, self.effects = self.effects, None
        size = self.app.size
        self.set_focus(self.bar.buttons[0], scroll_visible=False)
        if self.blocker and (reason := self.blocker()):
            self.refuse(reason)
            return
        self.description = "Checking jobs…"
        self.notice = "Checking quit effects"
        self.present_bar()

        def apply(snapshot: Snapshot | Problem | None) -> None:
            if self.app.screen is not self:
                return
            if self.blocker and (reason := self.blocker()):
                self.refuse(reason)
                return
            jobs = unfinished(snapshot, self.store) if snapshot else None
            self.effects = Effects(self.edits(), jobs)
            self.description = self.effects.describe(self.store)
            if undersized(self.app.size):
                if self.effects.edits:
                    self.notice = "Back keeps your edits."
                elif jobs:
                    self.notice = "Check Jobs after reopening."
                else:
                    self.notice = "Back returns to the resize guard."
            elif jobs and self.effects.edits:
                noun = "the job" if len(jobs) == 1 else "the jobs"
                self.notice = f"Stay to review the edits. Quitting will not cancel {noun}."
            elif jobs:
                self.notice = f"Reopen Jobs in {plain(self.store)} to check progress."
            elif self.effects.edits:
                self.notice = "Stay to review the edits. Quit discards them."
            else:
                origin = self.workspace.value.title() if self.workspace else "the launcher"
                self.notice = f"Stay to return to {origin}."
            changed = self.effects != previous or size != self.app.size
            if confirm and changed:
                self.notice = "Effects changed. Review again."
            self.present_bar()
            if confirm and not changed and self.fits() and not self.bar.layout_result.blocked:
                self.app.exit()

        if self.jobs and self.store:
            self.reads.start(self.jobs, apply)
        else:
            apply(None)

    def refuse(self, reason: QuitBlocker) -> None:
        self.effects = None
        self.refusal = reason
        self.prompt.update("Quit unavailable")
        self.description = f"{reason.operation}\n{reason.guidance}"
        self.notice = "Go Back, then request Quit again."
        self.present_bar()

    def fits(self) -> bool:
        size = self.app.size
        if confirmation_blocked(size):
            return False
        if undersized(size):
            width, height = self.panel.content_size
            if not width:
                return False
            lines = Text(self.description).wrap(self.app.console, width)
            return len(lines) <= height - 4  # Fixed compact title and action bar.

        primary, work = self.sections()
        wide = work is not None and size.width >= 120
        available = size.width - 2 * frame_margin(size.width)
        width = (available - 4) // 2 if wide else min(94, available)
        heights = [
            max(7, 2 + len(section.wrap(self.app.console, width - 4)))
            for section in (primary, work)
            if section is not None
        ]
        needed = max(heights) if wide else sum(heights) + len(heights) - 1
        return needed <= size.height - self.panel_top - 2

    @property
    def panel_top(self) -> int:
        return 6 if self.app.size.width >= 160 else 5

    def sections(self) -> tuple[Text, Text | None]:
        effects = self.effects
        title = "Close the launcher?"
        theme = self.app.current_theme

        def section(heading: str, *lines: str | Text, warning: bool = False) -> Text:
            text = Text(heading)
            text.stylize(f"bold {theme.warning if warning else theme.secondary}")
            for line in lines:
                text.append("\n\n")
                text.append(line)
            return text

        if self.refusal:
            return section(self.refusal.operation, self.refusal.guidance, warning=True), None
        if effects is None:
            return section(title, self.description), None
        edits = effects.edit_lines()
        if effects.jobs is None:
            work = effects.work_lines(self.store)
            if effects.edits:
                return section(edits[0], *edits[1:], *work, warning=True), None
            return section(title, *edits, *work), None
        if not effects.jobs:
            if effects.edits:
                return section(edits[0], *edits[1:], warning=True), None
            return section(title, *edits, "Running services are not stopped by Quit."), None

        job = effects.jobs[0]
        key, store = plain(job.key), plain(self.store)
        label = job.label
        if not effects.running:
            label += f"  ·  {plain(job.state)}"
        if len(effects.jobs) > 1:
            label += f"  ·  +{len(effects.jobs) - 1} other unfinished"
        if effects.edits:
            job_line = job.identity_line if effects.running else f"{label}  ·  {key}"
            progress = f"Reopen Jobs in {store} for progress."
            return (
                section(edits[0], *edits[1:], warning=True),
                section("Quit will not cancel work", job_line, progress),
            )

        heading = "Quit will not cancel work"
        muted = self.app.get_theme_variable_defaults()["launcher-muted"]
        identity = Text.assemble((f"{'Job':<14}", muted), f"{key}  ·  {store}")
        operation = Text.assemble((f"{'Operation':<14}", muted), label)
        return section(heading, identity, operation, *edits), None

    def present_frame(self, fits: bool, fallback: str) -> None:
        effects = self.effects
        state = effects.state if effects else self.notice
        if self.refusal:
            self.heading.show_target("Quit unavailable", "Back only")
        else:
            self.heading.show_target("Quit launcher?", state)
        self.set_class(bool(effects and effects.edits), "-unsaved")
        primary, work = self.sections() if fits else (Text(fallback), None)
        width = self.app.size.width
        margin = frame_margin(width)
        wide = work is not None and width >= 120
        self.heading.styles.margin = (self.panel_top - 3, margin, 2, margin)
        self.cards.styles.margin = (0, margin + int(wide), 0, margin)
        self.cards.set_class(wide, "-wide")
        self.cards.set_class(bool(effects and effects.jobs and not effects.edits), "-jobs")
        self.primary.update(primary)
        self.work.display = work is not None
        if work is not None:
            self.work.update(work)

    def present_bar(self) -> None:
        fits = self.fits()
        notice = self.notice if fits else "Resize to quit safely"
        fallback = notice
        if not fits and self.refusal:
            # Only a Back-only refusal may abbreviate a target, never a confirmation.
            operation = Text(self.refusal.operation)
            operation.truncate(38, overflow="ellipsis")
            fallback = f"{operation.plain}\n{self.refusal.guidance}"
            notice = "Resize for full details."
        framed = not undersized(self.app.size)
        self.set_class(framed, "-framed")
        self.bar.set_class(framed, "-frame")
        if framed:
            self.present_frame(fits, fallback)
        else:
            text = Text(self.description if fits else fallback)
            text.stylize("bold", 0, len(text.plain.split("\n", 1)[0]))
            self.body.update(text)
        effects = self.effects
        warning = not fits or effects is None or effects.jobs is None or bool(effects.edits)
        self.bar.present(
            Context(
                "quit",
                quit_blocked=not fits or effects is None,
                quit_stay=fits and effects is not None and not undersized(self.app.size),
                quit_discard=bool(effects and effects.edits),
            ),
            notice,
            "warning" if warning else "normal",
        )

    def dispatch(self, item: Action) -> None:
        if self.app.screen is not self or item.availability(self.bar.context) is not True:
            return
        if item.command == "back":
            if self.jobs and self.store:
                self.reads.stop()
            self.dismiss()
            if not self.compact and undersized(self.app.size):
                self.app.push_screen(ResizeGuard())
        elif item.command == "exit" and self.effects and self.fits():
            self.review(confirm=True)
