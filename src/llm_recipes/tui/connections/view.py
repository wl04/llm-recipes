"""Inspect a live loopback API. Client changes require a separate review."""

from dataclasses import dataclass
from functools import partial

from rich.text import Text
from textual.app import ComposeResult
from textual.containers import Vertical, VerticalScroll
from textual.widgets import Static

from llm_recipes.application.contracts import Connection, Instances, Observations, Row, Snapshot
from llm_recipes.application.instances.examples import examples as chat_examples
from llm_recipes.domain.contracts import Problem, Reason
from llm_recipes.tui.components.bar import ActionButton
from llm_recipes.tui.components.frame import ScreenHeading, WorkspaceStrip, frame_margin, roomy_rows
from llm_recipes.tui.components.inventory import plain
from llm_recipes.tui.navigation.registry import Action
from llm_recipes.tui.observations.inspection import Inspection, bindings
from llm_recipes.tui.observations.reads import Reads
from llm_recipes.tui.workspaces.instances.identity import Launch
from llm_recipes.tui.workspaces.instances.review import bound_review, open_review
from llm_recipes.tui.workspaces.jobs.commands import JobCommands


@dataclass(frozen=True, slots=True)
class Access:
    snapshot: Snapshot
    row: Row
    descriptor: Connection


def examples(connection: Connection) -> str:
    capabilities = dict(connection.capabilities)
    lines = [
        plain(
            f"Context: {connection.context} / Output limit: {connection.output_limit or 'unknown'}"
        ),
        " / ".join(
            plain(f"{name}: {capabilities.get(name, 'unknown')}")
            for name in ("streaming", "images", "tools", "reasoning")
        ),
        "Select text to copy. Check the live identity before reuse.",
    ]
    for name, fallback in chat_examples(connection):
        example = capabilities.get(name, fallback)
        if isinstance(example, str):
            lines.append(f"\n{name}:")
            lines.extend(plain(line) for line in example.split("\n"))
    return "\n".join(lines)


def _access(
    observations: Observations, instances: Instances, launch: Launch, original: Row
) -> Access:
    expected = dict(original.details)
    snapshot, row = launch.inspect(observations, "connect")
    facts = dict(row.details)
    port = facts.get("port")
    if (
        type(port) is not int
        or not 0 < port <= 65535
        or port != expected.get("port")
        or facts.get("service") != expected.get("service")
        or facts.get("served_id") != expected.get("served_id")
        or facts.get("profile") != expected.get("profile")
        or facts.get("profile_revision") != expected.get("profile_revision")
        or facts.get("image") != expected.get("image")
    ):
        raise Problem(Reason.CHANGED, "Service changed. Return and refresh.")
    descriptor = instances.describe_connection(launch.key)
    if (
        descriptor.instance != launch.key
        or descriptor.url != f"http://127.0.0.1:{port}/v1"
        or not descriptor.served_id
        or descriptor.served_id != facts.get("served_id")
    ):
        raise Problem(Reason.CHANGED, "Endpoint or API model changed. Return and refresh.")
    return Access(snapshot, row, descriptor)


class Connect(Inspection[Access]):
    BINDINGS = bindings("connect")
    AUTO_FOCUS = "#connect-back"
    DEFAULT_CSS = """
    Connect .connection { height: 1fr; padding: 2 0 1 0; align-horizontal: center; }
    Connect .values {
        height: auto; min-height: 9; max-width: 94; padding: 1 2; background: $panel;
    }
    Connect .caption { color: $secondary; text-style: bold; margin-bottom: 1; }
    Connect ScreenHeading .badge { color: $success; }
    Connect.-unavailable ScreenHeading .badge { color: $error; }
    """

    def __init__(
        self,
        reads: Reads,
        observations: Observations,
        instances: Instances,
        commands: JobCommands | None,
        launch: Launch,
        original: Row,
        offline: bool,
    ) -> None:
        read = partial(_access, observations, instances, launch, original)
        super().__init__("connect", reads, offline, read, self.show_access)
        self.bar.add_class("-frame")
        self.heading = ScreenHeading()
        self.content = VerticalScroll(classes="connection")
        self.endpoint = Static()
        self.body = Static(id="connection-values", markup=False)
        self.showing_examples = False
        self.target = original.label
        self.commands = commands
        self.access: Access | None = None

    def compose(self) -> ComposeResult:
        yield WorkspaceStrip("Instances")
        yield self.heading
        with self.content, Vertical(classes="values"):
            yield Static("OpenAI-compatible connection", classes="caption")
            yield self.endpoint
            yield self.body
        yield self.bar

    def on_resize(self) -> None:
        width = self.app.size.width
        self.heading.align_below_strip(width)
        self.content.styles.margin = (0, frame_margin(width))
        if self.access:
            self.show_endpoint(self.access.descriptor)

    def show_endpoint(self, connection: Connection) -> None:
        muted = self.app.get_theme_variable_defaults()["launcher-muted"]
        gap = "\n\n" if roomy_rows(self.app.size) else "\n"
        values = Text(overflow="fold")
        values.append("Base URL       ", muted).append(plain(connection.url))
        values.append(gap).append("Model ID       ", muted).append(plain(connection.served_id))
        if not self.showing_examples:
            values.append(gap).append("Use the host port, not the container port.")
        self.endpoint.update(values)

    @property
    def polling(self) -> bool:
        return self.access is not None

    def receive(self, result: Access | Problem) -> None:
        if self.active and isinstance(result, Problem):
            self.access = None
            self.showing_examples = False
            self.endpoint.update("")
            self.endpoint.display = False
            self.set_class(True, "-unavailable")
            self.heading.show_target(self.target, "Unavailable")
            self.content.scroll_home(animate=False)
            if not self.return_focus:
                self.set_focus(self.bar.buttons[0], scroll_visible=False)
        super().receive(result)

    def show_access(self, access: Access) -> None:
        previous, self.access = self.access, access
        self.offline = access.snapshot.offline
        if (
            not previous
            or access.descriptor != previous.descriptor
            or access.row.actions != previous.row.actions
            or access.row.details != previous.row.details
            or access.snapshot.offline != previous.snapshot.offline
        ):
            self.show_connection(access)
        self.reads.schedule(True)

    def show_connection(self, access: Access) -> None:
        self.set_class(False, "-unavailable")
        self.heading.show_target(self.target, access.row.state.title())
        self.endpoint.display = True
        self.show_endpoint(access.descriptor)
        actions = ["examples"]
        if self.commands is not None and "pi" in access.row.actions:
            actions.append("pi")
        if self.showing_examples:
            actions.append("showing_examples")
            text = examples(access.descriptor)
        elif dict(access.row.details).get("pi_managed") is True:
            text = "Pi managed: a launcher binding reserves this endpoint."
        else:
            text = "Pi unmanaged: use discovery at the URL above and select the Model ID."
        self.present(
            text, "Read only. No client configuration has changed.", actions=tuple(actions)
        )

    def dispatch(self, item: Action) -> None:
        if not self.active or not item.availability(self.context):
            return
        if item.id == "connect.examples" and self.access:
            self.showing_examples = not self.showing_examples
            self.show_connection(self.access)
            self.content.scroll_home(animate=False)
            self.set_focus(
                self.content if self.showing_examples else self.bar.buttons[0], scroll_visible=False
            )
            return
        if item.id != "connect.pi":
            super().dispatch(item)
            return
        access = self.access
        if not access or not self.commands:
            return

        def recheck() -> None:
            current = self.query_result()
            if (
                current.row.revision != access.row.revision
                or "pi" not in current.row.actions
                or current.descriptor != access.descriptor
            ):
                raise Problem(Reason.CHANGED, "Connection changed. Inspect before configuring Pi.")

        review = bound_review(
            self.reads,
            self.commands,
            access.snapshot,
            access.row,
            "clients.pi",
            recheck=recheck,
        )
        if isinstance(self.focused, ActionButton):
            self.return_focus = self.focused
        self.access = None
        self.showing_examples = False
        self.endpoint.update("")
        self.endpoint.display = False
        self.heading.show_target(self.target, "Checking")
        self.content.scroll_home(animate=False)
        self.present("Checking the original connection…", "Refreshing")
        open_review(self, review)
