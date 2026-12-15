"""Inspect a live loopback API. Client changes require a separate review."""

from dataclasses import dataclass

from textual.widgets import Static

from llm_recipes.application.contracts import Connection, Instances, Observations, Row, Snapshot
from llm_recipes.application.instances.examples import examples as chat_examples
from llm_recipes.domain.contracts import Problem, Reason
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


def examples(connection: Connection, *, managed: bool) -> str:
    capabilities = dict(connection.capabilities)
    lines = [
        plain(f"URL: {connection.url}"),
        plain(f"API model ID: {connection.served_id}"),
        plain(
            f"Context: {connection.context} / Output limit: {connection.output_limit or 'unknown'}"
        ),
        " / ".join(
            plain(f"{name}: {capabilities.get(name, 'unknown')}")
            for name in ("streaming", "images", "tools", "reasoning")
        ),
        "Select text to copy. Check the live identity before reuse.",
    ]
    if not managed:
        lines.append("Pi unmanaged: use discovery at the URL above and select the API model ID.")
    for name, fallback in chat_examples(connection):
        example = capabilities.get(name, fallback)
        if isinstance(example, str):
            lines.append(f"\n{name}:")
            lines.extend(plain(line) for line in example.split("\n"))
    return "\n".join(lines)


class Connect(Inspection[Access]):
    BINDINGS = bindings("connect")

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
        expected = dict(original.details)

        def read() -> Access:
            snapshot, row = launch.inspect(observations, "connect")
            facts = dict(row.details)
            port = facts.get("port")
            if (
                row.revision != original.revision
                or type(port) is not int
                or not 0 < port <= 65535
                or port != expected.get("port")
                or facts.get("served_id") != expected.get("served_id")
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

        super().__init__("connect", reads, offline, read, self.show_access)
        self.body = Static(id="connection-values", markup=False)
        self.commands = commands
        self.access: Access | None = None

    @property
    def polling(self) -> bool:
        return self.access is not None

    def receive(self, result: Access | Problem) -> None:
        if self.active and isinstance(result, Problem):
            self.access = None
        super().receive(result)

    def show_access(self, access: Access) -> None:
        previous, self.access = self.access, access
        self.offline = access.snapshot.offline
        if (
            not previous
            or access.descriptor != previous.descriptor
            or access.row.actions != previous.row.actions
            or access.snapshot.offline != previous.snapshot.offline
        ):
            managed = self.commands is not None and "pi" in access.row.actions
            self.present(
                examples(access.descriptor, managed=managed),
                "Live endpoint / no client changes",
                actions=("pi",) if managed else (),
            )
        self.reads.schedule(True)

    def dispatch(self, item: Action) -> None:
        if not self.active or not item.availability(self.context):
            return
        if item.id != "connect.pi":
            super().dispatch(item)
            return
        access = self.access
        if not access or not self.commands:
            return

        def recheck() -> None:
            current = self.query_result()
            if "pi" not in current.row.actions or current.descriptor != access.descriptor:
                raise Problem(Reason.CHANGED, "Connection changed. Inspect before configuring Pi.")

        review = bound_review(
            self.reads,
            self.commands,
            access.snapshot,
            access.row,
            "clients.pi",
            recheck=recheck,
        )
        open_review(self, review)
