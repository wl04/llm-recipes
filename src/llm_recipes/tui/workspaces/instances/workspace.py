"""Actions available from the Instances root and their identity-bound handoffs."""

from llm_recipes.application.contracts import Instances, Observations, Workspace
from llm_recipes.domain.contracts import Problem, Reason
from llm_recipes.tui.components.inventory import InventoryTable
from llm_recipes.tui.connections.view import Connect
from llm_recipes.tui.logs.view import Logs
from llm_recipes.tui.navigation.dialogs import Dialog
from llm_recipes.tui.observations.reads import Reads
from llm_recipes.tui.workspaces.instances.endpoints import Endpoints
from llm_recipes.tui.workspaces.instances.identity import Launch, identity
from llm_recipes.tui.workspaces.instances.review import bound_review
from llm_recipes.tui.workspaces.jobs.commands import JobCommands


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
        snapshot, row = table.snapshot, table.selected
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
        if self.instances:
            available.extend(action for action in ("logs", "connect") if action in row.actions)
        if self.commands and "stop" in row.actions and not dict(row.details).get("leases"):
            available.append("stop")
        return tuple(available)

    def dialog(self, action: str, table: InventoryTable) -> Dialog | None:
        snapshot, row = table.snapshot, table.selected
        if action not in self.actions(table):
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
        if action == "stop" and self.commands:

            def recheck() -> None:
                _, current = launch.inspect(self.observations, "stop")
                if current.revision != row.revision or dict(current.details).get("leases"):
                    raise Problem(Reason.CHANGED, "Instance changed. Return and refresh.")

            return bound_review(
                self.reads, self.commands, snapshot, row, "instances.stop", recheck=recheck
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
