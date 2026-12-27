"""Inspect one observed launch without following a replacement."""

from typing import TYPE_CHECKING, ClassVar

from rich.text import Text
from textual.app import ComposeResult
from textual.binding import BindingType
from textual.containers import VerticalScroll
from textual.widgets import Static

from llm_recipes.application.contracts import Row, Snapshot
from llm_recipes.domain.contracts import Problem
from llm_recipes.tui.components.bar import ActionButton
from llm_recipes.tui.components.frame import ScreenHeading, WorkspaceStrip, frame_margin, roomy_rows
from llm_recipes.tui.components.inventory import plain
from llm_recipes.tui.navigation.controls import ControlsOrigin
from llm_recipes.tui.navigation.dialogs import Result
from llm_recipes.tui.navigation.registry import Action
from llm_recipes.tui.observations.inspection import Inspection, bindings
from llm_recipes.tui.workspaces.instances.evidence import container_state, inference_verification
from llm_recipes.tui.workspaces.instances.identity import Launch, busy, guidance

if TYPE_CHECKING:
    from llm_recipes.tui.workspaces.instances.workspace import InstanceWorkspace


class InstanceDetails(Inspection[tuple[Snapshot, Row]]):
    BINDINGS: ClassVar[list[BindingType]] = bindings("instance")
    DEFAULT_CSS = """
    InstanceDetails VerticalScroll { height: 1fr; }
    InstanceDetails VerticalScroll Static {
        height: auto; min-height: 8; padding: 1 2; background: $panel;
    }
    InstanceDetails .settings { margin-top: 1; }
    InstanceDetails .-side { layout: horizontal; }
    InstanceDetails .-side Static { width: 1fr; min-height: 11; }
    InstanceDetails .-side .settings { margin: 0 0 0 3; }
    InstanceDetails .-ready .badge { color: $success; }
    """

    def __init__(self, workspace: InstanceWorkspace, launch: Launch, offline: bool) -> None:
        super().__init__(
            "instance",
            workspace.reads,
            offline,
            lambda: launch.inspect(workspace.observations),
            self.show_launch,
        )
        self.workspace = workspace
        self.bar.add_class("-frame")
        self.initial_read = True
        self.current: tuple[Snapshot, Row] | None = None
        self.showing_identity = False
        self.heading = ScreenHeading()
        self.settings = Static(classes="settings")
        self.panels = VerticalScroll(self.body, self.settings)

    def compose(self) -> ComposeResult:
        yield WorkspaceStrip("Instances")
        yield self.heading
        yield self.panels
        yield self.bar

    def on_resize(self) -> None:
        size = self.app.size
        self.heading.align_below_strip(size.width)
        self.panels.styles.margin = (
            2 if roomy_rows(size) else 1,
            frame_margin(size.width),
            1,
            frame_margin(size.width),
        )
        self.panels.set_class(roomy_rows(size), "-side")
        super().on_resize()

    @property
    def polling(self) -> bool:
        return self.current is not None

    @property
    def controls_origin(self) -> ControlsOrigin:
        if self.current:
            _, row = self.current
            return ControlsOrigin(row.label, row.state, "Instance tasks")
        return super().controls_origin

    def receive(self, result: tuple[Snapshot, Row] | Problem) -> None:
        if self.active and isinstance(result, Problem):
            self.current = None
            self.settings.display = False
            self.heading.remove_class("-ready")
            self.heading.show_target("Instance", "Unavailable")
        super().receive(result)
        if self.active and self.initial_read:
            self.initial_read = False
            logs = self.query_one("#instance-logs", ActionButton)
            if self.focused is self.panels and logs.display and not logs.disabled:
                self.set_focus(logs, scroll_visible=False)

    def show_launch(self, result: tuple[Snapshot, Row]) -> None:
        self.current = result
        snapshot, row = result
        facts = dict(row.details)
        self.heading.show_target(row.label, row.state)
        ready = "connect" in row.actions
        self.heading.set_class(ready, "-ready")
        self.settings.display = not self.showing_identity
        caption = f"bold {self.app.current_theme.secondary}"
        muted = self.app.get_theme_variable_defaults()["launcher-muted"]
        connection = Text().append("Connection\n\n", caption).append(plain(row.summary))
        connection.append("  ·  Container: ", muted).append(container_state(row))
        model = plain(facts.get("served_id", "unknown"))
        if ready:
            connection.append("\nAdvertised API model ID: ", muted).append(model)
        else:
            identity = "not advertised" if row.state == "Model mismatch" else "unconfirmed"
            connection.append("\nConfigured model ID: ", muted).append(f"{model} ({identity})")
        connection.append("\nInference verification: ", muted).append(inference_verification(row))
        connection.append("\nProfile: ", muted).append(
            f"{plain(facts.get('profile', '?'))} r{plain(facts.get('profile_revision', '?'))}"
        )
        settings = Text().append("Settings at launch\n\n", caption)
        if facts.get("context"):
            settings.append("Context: ", muted).append(f"{plain(facts['context'])} tokens\n")
        for field, label in (
            ("vision", "Vision"),
            ("mtp", "MTP drafting"),
            ("compat_bf16", "BF16 compatibility"),
        ):
            if field in facts:
                settings.append(f"{label}: ", muted).append("On\n" if facts[field] else "Off\n")
        if "cache_bits" in facts:
            settings.append("Cache: ", muted).append(f"{plain(facts['cache_bits'])} bits\n")
        if "draft" in facts:
            draft = "On" if facts["draft"] else "Off"
            if facts["draft"] and "draft_bits" in facts:
                draft = f"{plain(facts['draft_bits'])} bits"
            settings.append("Draft: ", muted).append(f"{draft}\n")
        settings.append("Daemon: ", muted).append(plain(facts.get("daemon")))
        self.settings.update(settings)
        actions = (*self.workspace.available(snapshot, row), "identity")
        if self.showing_identity:
            actions = (*actions, "showing_identity")
            connection = Text().append("Launch identity\n", caption)
            for field in ("endpoint", "daemon", "container", "image", "service"):
                if field in facts:
                    connection.append(f"\n{field.title()}\n", muted).append(plain(facts[field]))
        self.present(
            connection,
            guidance(row),
            "warning" if busy(row) else "normal",
            actions=actions,
        )
        self.reads.schedule(True)

    def dispatch(self, item: Action) -> None:
        if not self.active or not item.availability(self.context):
            return
        if item.context != "form" or not self.current:
            super().dispatch(item)
            return
        if item.id == "instance.identity":
            self.showing_identity = not self.showing_identity
            self.show_launch(self.current)
            self.panels.scroll_home(animate=False)
            return
        dialog = self.workspace.open_action(item.id.removeprefix("instance."), *self.current)
        if dialog:
            self.reads.stop()
            if isinstance(self.focused, ActionButton):
                self.return_focus = self.focused
            self.app.push_screen(dialog, self.return_to_launch)

    def return_to_launch(self, _: Result | None) -> None:
        if self.active:
            self.current = None
            self.settings.display = False
            self.heading.remove_class("-ready")
            self.heading.show_target("Instance", "Checking")
            self.present("Checking the original instance…", "Refreshing")
            self.reload()
