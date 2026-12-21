"""Read the bounded tail of one launch without attaching to the service."""

from textual.app import ComposeResult
from textual.containers import Vertical
from textual.widgets import RichLog, Static

from llm_recipes.application.contracts import Instances, Observations
from llm_recipes.domain.contracts import Problem
from llm_recipes.tui.components.inventory import plain
from llm_recipes.tui.navigation.controls import ControlsOrigin
from llm_recipes.tui.navigation.registry import Action
from llm_recipes.tui.observations.inspection import Inspection, bindings
from llm_recipes.tui.observations.reads import Reads
from llm_recipes.tui.workspaces.instances.identity import Launch, launch_summary

LIMIT = 200
LINE_LENGTH = 1024


def tail(lines: tuple[str, ...]) -> str:
    return "\n".join(
        plain(line[:LINE_LENGTH]) + ("…" if len(line) > LINE_LENGTH else "")
        for line in lines[-LIMIT:]
    )


class Logs(Inspection[tuple[str, str]]):
    BINDINGS = bindings("logs")

    def __init__(
        self,
        reads: Reads,
        observations: Observations,
        instances: Instances,
        launch: Launch,
        offline: bool,
    ) -> None:
        def read() -> tuple[str, str]:
            snapshot, row = launch.inspect(observations, "logs")
            return launch_summary(snapshot, row), tail(instances.logs(launch.key, LIMIT))

        super().__init__("logs", reads, offline, read, self.show_tail)
        self.output = RichLog(
            max_lines=LIMIT, min_width=1, wrap=True, markup=False, highlight=False
        )
        self.paused = False
        self.heading = ""
        self.container = launch.key.container

    @property
    def controls_origin(self) -> ControlsOrigin:
        return ControlsOrigin(f"Logs · {self.container}", self.message, "Log tasks")

    def compose(self) -> ComposeResult:
        with Vertical(classes="dialog"):
            yield Static("Logs", classes="title")
            yield self.body
            yield self.output
            yield self.bar

    @property
    def polling(self) -> bool:
        return not self.paused and bool(self.heading)

    def reload(self, *, manual: bool = False) -> None:
        if manual or not self.paused:
            super().reload(manual=manual)

    def receive(self, result: tuple[str, str] | Problem) -> None:
        if self.active and isinstance(result, Problem):
            self.heading = ""
            self.paused = False
            self.output.clear()
        super().receive(result)

    def show_tail(self, result: tuple[str, str]) -> None:
        self.heading, lines = result
        self.output.clear().write(lines or "No log output", scroll_end=True)
        self.show_state()

    def show_state(self) -> None:
        if self.paused:
            self.present(self.heading, "Paused / Follow to resume", actions=("follow",))
        else:
            self.present(self.heading, f"Following / last {LIMIT} lines", actions=("pause",))
        self.reads.schedule(self.polling)

    def dispatch(self, item: Action) -> None:
        if not self.active or not item.availability(self.context):
            return
        if item.command == "pause":
            self.reads.stop()
            self.paused = True
            self.show_state()
        elif item.command == "follow":
            self.paused = False
            self.show_state()
            self.reload()
        else:
            super().dispatch(item)
