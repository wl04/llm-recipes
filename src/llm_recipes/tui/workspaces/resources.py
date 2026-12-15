"""Route fresh catalog selections to the shared workspace forms."""

from dataclasses import dataclass

from llm_recipes.application.contracts import Snapshot
from llm_recipes.application.profiles.workspace import ProfileWorkspace
from llm_recipes.application.runtimes.workspace import RuntimeWorkspace
from llm_recipes.tui.components.inventory import InventoryTable, Target
from llm_recipes.tui.navigation.dialogs import Dialog
from llm_recipes.tui.navigation.registry import WORKSPACE_ACTIONS, Action
from llm_recipes.tui.observations.reads import Reads
from llm_recipes.tui.workspaces.jobs.commands import JobCommands
from llm_recipes.tui.workspaces.jobs.detail import JobDetail
from llm_recipes.tui.workspaces.models import Artifacts, Discover
from llm_recipes.tui.workspaces.profiles.documents import Duplicate, ImportProfile, Remove
from llm_recipes.tui.workspaces.profiles.editor import Editor
from llm_recipes.tui.workspaces.profiles.export import Export
from llm_recipes.tui.workspaces.profiles.launch import start
from llm_recipes.tui.workspaces.runtimes import RegisterBundle, Versions


@dataclass(frozen=True, slots=True)
class Resources:
    reads: Reads
    commands: JobCommands
    profiles: ProfileWorkspace
    runtimes: RuntimeWorkspace

    def actions(self, table: InventoryTable) -> tuple[str, ...]:
        snapshot = table.snapshot
        if (
            table.loading
            or not snapshot
            or snapshot.problem
            or not snapshot.fresh
            or snapshot.scope != table.scope
            or snapshot.store != self.profiles.materials.models.store
            or snapshot.store != self.runtimes.materials.models.store
        ):
            return ()
        return tuple(
            action.id.removeprefix("shell.")
            for action in WORKSPACE_ACTIONS
            if table.scope in action.scopes
            and action.destination not in ("benchmark", "monitor", "results", "manage")
            and action.id != "shell.verify"
            and (not action.requires_row or table.selected)
            and (
                action.id not in ("shell.start", "shell.preparation")
                or (table.selected and action.id.removeprefix("shell.") in table.selected.actions)
            )
        )

    def register(self, snapshot: Snapshot, action: str) -> Dialog:
        if action == "install":
            return RegisterBundle(self.reads, self.commands, self.runtimes, snapshot)
        return Discover(
            self.reads,
            self.commands,
            self.profiles.materials.models,
            snapshot,
            remote=action == "acquire",
        )

    def dialog(self, item: Action, table: InventoryTable) -> Dialog | None:
        snapshot, row = table.snapshot, table.selected
        key = item.id.removeprefix("shell.")
        if snapshot is None or key not in self.actions(table):
            return None

        def editor(variant: str = "") -> Dialog:
            return Editor(
                self.reads,
                self.profiles,
                snapshot,
                target=table.target if key == "edit" else None,
                variant=variant,
                register=lambda action: self.register(snapshot, action),
            )

        documents = {"import": ImportProfile, "duplicate": Duplicate, "remove": Remove}
        if key in documents:
            return documents[key](
                self.reads,
                self.profiles,
                snapshot,
                key,
                row if item.requires_row else None,
                lambda action: self.register(snapshot, action),
            )
        if key == "export" and row:
            return Export(self.reads, self.profiles, snapshot, row)
        if key == "preparation" and row:
            job = dict(row.details).get("preparation_job")
            if isinstance(job, str) and job:
                target = Target(snapshot.store, job, "")
                return JobDetail(self.reads, self.commands, target, snapshot.offline)
        if key == "start" and row and "start" in row.actions:
            return start(self.reads, self.commands, snapshot, row)
        if item.destination == "editor":
            return editor()
        if item.destination == "versions" and row:
            return Versions(self.reads, self.commands, self.runtimes, snapshot, row)
        if item.destination == "artifacts" and row:
            return Artifacts(
                self.reads, self.commands, self.profiles.materials.models, snapshot, row, editor
            )
        if item.destination in ("discover", "bundle"):
            return self.register(snapshot, key)
        return None
