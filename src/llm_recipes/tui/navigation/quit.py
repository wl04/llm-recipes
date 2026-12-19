"""One exit decision, bound to the visible edits and the active store's unfinished jobs."""

from collections.abc import Callable
from dataclasses import dataclass

from rich.text import Text
from textual.app import ComposeResult
from textual.containers import Vertical
from textual.widgets import Static

from llm_recipes.application.contracts import JobState, Snapshot, Workspace
from llm_recipes.domain.contracts import Problem
from llm_recipes.tui.components.inventory import plain
from llm_recipes.tui.navigation.dialogs import Dialog, ResizeGuard, confirmation_blocked, undersized
from llm_recipes.tui.navigation.registry import Action, Context
from llm_recipes.tui.observations.reads import Reads


@dataclass(frozen=True, slots=True)
class Effects:
    edits: tuple[str, ...]
    jobs: tuple[tuple[str, str, str], ...] | None

    def describe(self, store: str) -> str:
        lines = ["Edits will be lost", *map(plain, self.edits)]
        if not self.edits:
            lines = ["No unsaved changes."]
        if self.jobs is None:
            lines.append("Detached jobs may continue. Check Jobs after reopening.")
        elif self.jobs:
            lines.append("Detached jobs continue. Check Jobs after reopening.")
            key, label, state = self.jobs[0]
            lines.append(plain(f"{label} · {key} · {state}"))
            if len(self.jobs) > 1:
                lines.append(f"And {len(self.jobs) - 1} other unfinished jobs.")
            lines.append(plain(f"Store: {store}"))
        else:
            lines.append("No unfinished jobs.")
        lines.append("Running services are not stopped.")
        return "\n".join(lines)


def unfinished(snapshot: Snapshot | Problem, store: str) -> tuple[tuple[str, str, str], ...] | None:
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
    return tuple((row.key, row.label, row.state) for row in snapshot.rows if row.state in active)


class QuitDialog(Dialog):
    AUTO_FOCUS = "ActionButton"

    def __init__(
        self,
        *,
        compact: bool,
        edits: Callable[[], tuple[str, ...]],
        reads: Reads,
        store: str = "",
        jobs: Callable[[], Snapshot] | None = None,
        blocker: Callable[[], str] | None = None,
    ) -> None:
        super().__init__("quit", screen_id="compact-quit" if compact else "quit")
        self.compact = compact
        self.edits = edits
        self.reads = reads
        self.store = store
        self.jobs = jobs
        self.blocker = blocker
        self.effects: Effects | None = None
        self.notice = ""
        self.description = ""
        self.panel = Vertical(classes="dialog")

    def compose(self) -> ComposeResult:
        with self.panel:
            yield Static("Close the launcher?", classes="title")
            yield self.body
            yield self.bar

    def on_mount(self) -> None:
        self.review()

    def review(self, *, confirm: bool = False) -> None:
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
            self.notice = "Quit does not save changes or cancel work."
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

    def refuse(self, reason: str) -> None:
        self.effects = None
        self.description = reason
        self.notice = "Using this session"
        self.present_bar()

    def fits(self) -> bool:
        width, height = self.panel.content_size
        if not width or confirmation_blocked(self.app.size):
            return False
        lines = Text(self.description).wrap(self.app.console, width)
        return len(lines) <= height - 4  # Fixed title and action bar.

    def present_bar(self) -> None:
        fits = self.fits()
        notice = self.notice if fits else "Resize to quit safely"
        text = Text(self.description if fits else notice)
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
