"""Actions available from the Instances root and their identity-bound handoffs."""

from llm_recipes.application.contracts import Instances, Observations, Row, Snapshot, Workspace
from llm_recipes.domain.contracts import Problem, Reason
from llm_recipes.tui.components.inventory import InventoryTable
from llm_recipes.tui.connections.view import Connect
from llm_recipes.tui.logs.view import Logs
from llm_recipes.tui.navigation.dialogs import Dialog
from llm_recipes.tui.observations.reads import Reads
from llm_recipes.tui.workspaces.benchmark import Benchmark
from llm_recipes.tui.workspaces.instances.details import InstanceDetails
from llm_recipes.tui.workspaces.instances.endpoints import Endpoints
from llm_recipes.tui.workspaces.instances.identity import Launch, busy, identity
from llm_recipes.tui.workspaces.instances.review import bound_review
from llm_recipes.tui.workspaces.jobs.commands import JobCommands
from llm_recipes.tui.workspaces.results import Monitor


class InstanceWorkspace:
    def __init__(
        self,
        reads: Reads,
        observations: Observations,
        instances: Instances | None,
        commands: JobCommands | None,
    ) -> None:
        self.reads = reads
        self.observations = observations
        self.instances = instances
        self.commands = commands

    def actions(self, table: InventoryTable) -> tuple[str, ...]:
        return self.available(table.snapshot, table.selected, loading=table.loading)

    def available(
        self, snapshot: Snapshot | None, row: Row | None, *, loading: bool = False
    ) -> tuple[str, ...]:
        available = ["endpoints"] if self.commands else []
        if (
            not snapshot
            or snapshot.scope != Workspace.INSTANCES
            or not snapshot.store
            or not snapshot.fresh
            or snapshot.problem
            or not row
            or not row.revision
            or not identity(row)
        ):
            return tuple(available)
        available.append("instance_details")
        if self.instances:
            available.extend(action for action in ("logs", "connect") if action in row.actions)
        if self.commands and "stop" in row.actions and not busy(row):
            available.append("stop")
        performance = self.commands.performance if self.commands else None
        if performance and snapshot.store == performance.store and not loading:
            if "logs" in row.actions:
                available.append("monitor")
            if "stop" in available and "connect" in row.actions:
                available.extend(("verify", "benchmark"))
        return tuple(available)

    def dialog(self, action: str, table: InventoryTable) -> Dialog | None:
        return self.open_action(action, table.snapshot, table.selected, loading=table.loading)

    def open_action(
        self, action: str, snapshot: Snapshot | None, row: Row | None, *, loading: bool = False
    ) -> Dialog | None:
        if action not in self.available(snapshot, row, loading=loading):
            return None
        if action == "endpoints" and self.commands:
            return Endpoints(
                self.reads,
                self.observations,
                self.commands,
                snapshot.store if snapshot else "",
                bool(snapshot and snapshot.offline),
            )
        if not snapshot or not row or not (key := identity(row)):
            return None
        launch = Launch(snapshot.store, key)
        if action == "instance_details":
            return InstanceDetails(self, launch, snapshot.offline)
        if self.commands and (service := self.commands.performance):
            if action == "benchmark":
                return Benchmark(self.reads, self.commands, service, snapshot, row)
            if action == "monitor":
                return Monitor(self.reads, service, snapshot, row)
        if action in ("stop", "verify") and self.commands:

            def recheck() -> None:
                _, current = launch.inspect(self.observations, "stop")
                if (
                    current.revision != row.revision
                    or busy(current)
                    or (action == "verify" and "connect" not in current.actions)
                ):
                    raise Problem(Reason.CHANGED, "Instance changed. Return and refresh.")

            return bound_review(
                self.reads, self.commands, snapshot, row, f"instances.{action}", recheck=recheck
            )
        if not self.instances:
            return None
        if action == "logs":
            return Logs(self.reads, self.observations, self.instances, launch, snapshot.offline)
        if action == "connect":
            return Connect(
                self.reads,
                self.observations,
                self.instances,
                self.commands,
                launch,
                row,
                snapshot.offline,
            )
        return None
