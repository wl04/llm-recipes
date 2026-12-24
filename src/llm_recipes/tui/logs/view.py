"""Read the bounded tail of one launch without attaching to the service."""

from rich.text import Text
from textual.app import ComposeResult
from textual.containers import Vertical
from textual.widgets import RichLog, Static

from llm_recipes.application.contracts import Instances, Observations, Row
from llm_recipes.domain.contracts import Problem
from llm_recipes.tui.components.bar import ActionButton
from llm_recipes.tui.components.frame import ScreenHeading, WorkspaceStrip, frame_margin
from llm_recipes.tui.components.inventory import plain
from llm_recipes.tui.navigation.controls import ControlsOrigin
from llm_recipes.tui.navigation.registry import Action
from llm_recipes.tui.observations.inspection import Inspection, bindings
from llm_recipes.tui.observations.reads import Reads
from llm_recipes.tui.workspaces.instances.identity import Launch

LIMIT = 200
LINE_LENGTH = 1024


def tail(lines: tuple[str, ...]) -> str:
    return "\n".join(
        plain(line[:LINE_LENGTH]) + ("…" if len(line) > LINE_LENGTH else "")
        for line in lines[-LIMIT:]
    )


class Logs(Inspection[tuple[Row, str]]):
    BINDINGS = bindings("logs")
    AUTO_FOCUS = "#logs-back"
    DEFAULT_CSS = """
    Logs .reader { height: 1fr; padding: 2 0 1 0; align-horizontal: center; }
    Logs .tail { max-width: 94; max-height: 100%; padding: 1 2; background: $panel; }
    Logs .caption { color: $secondary; text-style: bold; margin-bottom: 1; }
    Logs RichLog { height: 1fr; color: $foreground; background: $panel; }
    Logs ScreenHeading .badge { color: $secondary; }
    Logs.-paused ScreenHeading .badge { color: $warning; }
    Logs.-unavailable ScreenHeading .badge { color: $error; }
    """

    def __init__(
        self,
        reads: Reads,
        observations: Observations,
        instances: Instances,
        launch: Launch,
        offline: bool,
    ) -> None:
        def read() -> tuple[Row, str]:
            _, row = launch.inspect(observations, "logs")
            return row, tail(instances.logs(launch.key, LIMIT))

        super().__init__("logs", reads, offline, read, self.show_tail)
        self.bar.add_class("-frame")
        self.heading = ScreenHeading()
        self.reader = Vertical(classes="reader")
        self.panel = Vertical(classes="tail")
        self.caption = Static(classes="caption")
        self.output = RichLog(min_width=1, wrap=True, markup=False, highlight=False)
        self.paused = False
        self.target: Row | None = None
        self.container = launch.key.container

    @property
    def controls_origin(self) -> ControlsOrigin:
        return ControlsOrigin(f"Logs · {self.container}", self.message, "Log tasks")

    def compose(self) -> ComposeResult:
        yield WorkspaceStrip("Instances")
        yield self.heading
        with self.reader, self.panel:
            yield self.caption
            yield self.body
            yield self.output
        yield self.bar

    def on_resize(self) -> None:
        width = self.app.size.width
        self.heading.align_below_strip(width)
        self.reader.styles.margin = (0, frame_margin(width))

    @property
    def polling(self) -> bool:
        return not self.paused and self.target is not None

    def reload(self, *, manual: bool = False) -> None:
        if manual or not self.paused:
            super().reload(manual=manual)

    def receive(self, result: tuple[Row, str] | Problem) -> None:
        if self.active and isinstance(result, Problem):
            self.target = None
            self.caption.update("Logs")
            self.paused = False
            self.output.clear()
            self.output.display = False
            self.body.display = True
            self.set_class(False, "-paused")
            self.set_class(True, "-unavailable")
            self.heading.show_target(f"Container {self.container[:12]}", "Unavailable")
            self.set_focus(self.bar.buttons[0], scroll_visible=False)
        super().receive(result)

    def show_tail(self, result: tuple[Row, str]) -> None:
        self.target, lines = result
        self.body.display = False
        self.output.display = True
        self.set_class(False, "-unavailable")
        self.panel.styles.height = max(11, lines.count("\n") + 5)
        scroll = self.output.scroll_y
        self.output.clear().write(lines or "No log output", scroll_end=not self.paused)
        if self.paused:
            self.output.scroll_to(y=scroll, animate=False)
        self.show_state()

    def show_state(self) -> None:
        if not self.target:
            return
        facts = dict(self.target.details)
        self.set_class(self.paused, "-paused")
        self.heading.show_target(
            self.target.label,
            "Paused" if self.paused else "Following",
            detail=f"{self.target.state}  ·  127.0.0.1:{facts.get('port', '?')}",
        )
        launch = f"Launch: {facts.get('profile', '?')} r{facts.get('profile_revision', '?')}"
        muted = self.app.get_theme_variable_defaults()["launcher-muted"]
        caption = Text(f"Logs  ·  last {LIMIT} lines")
        caption.append(f"  {plain(launch)}", f"not bold {muted}")
        self.caption.update(caption)
        self.present(
            "",
            "Back closes the reader only. The service keeps running."
            if self.target.state.casefold() == "ready"
            else "Back closes the reader only.",
            actions=("follow" if self.paused else "pause",),
        )
        self.reads.schedule(self.polling)

    def dispatch(self, item: Action) -> None:
        if not self.active or not item.availability(self.context):
            return
        if item.command not in ("pause", "follow"):
            super().dispatch(item)
            return

        focused = self.focused
        toggle_focused = isinstance(focused, ActionButton) and focused.item == item
        self.paused = item.command == "pause"
        if self.paused:
            self.reads.stop()
        self.show_state()
        if toggle_focused:
            counterpart = self.query_one("#logs-follow" if self.paused else "#logs-pause")
            if counterpart.display and not counterpart.disabled:
                self.set_focus(counterpart, scroll_visible=False)
        if not self.paused:
            self.reload()
