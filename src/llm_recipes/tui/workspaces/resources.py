"""Route fresh catalog selections to the shared workspace forms."""

from dataclasses import dataclass

from llm_recipes.application.contracts import Snapshot, Workspace
from llm_recipes.application.models.workspace import ImportedVariant
from llm_recipes.application.profiles.workspace import ProfileWorkspace
from llm_recipes.application.removal import Inventory
from llm_recipes.application.runtimes.workspace import RuntimeWorkspace
from llm_recipes.tui.components.inventory import InventoryTable, Target
from llm_recipes.tui.navigation.dialogs import Dialog
from llm_recipes.tui.navigation.registry import WORKSPACE_ACTIONS, Action
from llm_recipes.tui.observations.reads import Reads
from llm_recipes.tui.workspaces.benchmark import Benchmark
from llm_recipes.tui.workspaces.jobs.commands import JobCommands
from llm_recipes.tui.workspaces.jobs.detail import JobDetail
from llm_recipes.tui.workspaces.manage import Manage
from llm_recipes.tui.workspaces.models import Artifacts, Discover
from llm_recipes.tui.workspaces.models.import_model import ImportModel
from llm_recipes.tui.workspaces.models.rename import RenameModel
from llm_recipes.tui.workspaces.profiles.documents import Duplicate, ImportProfile, Remove
from llm_recipes.tui.workspaces.profiles.editor import Editor
from llm_recipes.tui.workspaces.profiles.export import Export
from llm_recipes.tui.workspaces.profiles.launch import start
from llm_recipes.tui.workspaces.results import Results
from llm_recipes.tui.workspaces.runtimes import RegisterBundle, Versions
from llm_recipes.tui.workspaces.runtimes.picker import ReleasePicker, build_picker


@dataclass(frozen=True, slots=True)
class Resources:
    reads: Reads
    commands: JobCommands
    profiles: ProfileWorkspace
    runtimes: RuntimeWorkspace
    cleanup: Inventory | None = None

    def matches_store(self, store: str) -> bool:
        return store == self.profiles.materials.models.store == self.runtimes.materials.models.store

    def actions(self, table: InventoryTable, *, starting: bool = False) -> tuple[str, ...]:
        snapshot = table.snapshot
        if (
            table.loading
            or not snapshot
            or snapshot.problem
            or not snapshot.fresh
            or snapshot.scope != table.scope
            or not self.matches_store(snapshot.store)
        ):
            return ()
        service = self.commands.performance
        return tuple(
            action.id.removeprefix("shell.")
            for action in WORKSPACE_ACTIONS
            if table.scope in action.scopes
            # Only the Jobs browser knows which recovery commands are actionable.
            and not action.command.startswith("job_")
            and (action.id != "shell.packaged" or starting)
            and not (
                action.id == "shell.import_gguf"
                and table.scope == Workspace.PROFILES
                and (not starting or snapshot.rows)
            )
            and (
                action.destination not in ("benchmark", "results")
                or (service and service.store == snapshot.store)
            )
            and (
                action.destination != "manage"
                or (self.cleanup and self.cleanup.store == snapshot.store)
            )
            and (not action.requires_row or table.selected)
            and (
                action.id not in ("shell.start", "shell.preparation")
                or (table.selected and action.id.removeprefix("shell.") in table.selected.actions)
            )
        )

    def release_picker(self, snapshot: Snapshot, current: str) -> ReleasePicker:
        return build_picker(
            self.reads,
            self.commands,
            self.runtimes,
            snapshot,
            selected=Target(snapshot.store, current, "") if current else None,
            for_profile=True,
        )

    def editor(
        self, snapshot: Snapshot, variant: str = "", *, target: Target | None = None
    ) -> Editor:
        return Editor(
            self.reads,
            self.profiles,
            snapshot,
            target=target,
            variant=variant,
            register=lambda action: self.register(snapshot, action, for_profile=True),
            pick_release=lambda current: self.release_picker(snapshot, current),
        )

    def register(self, snapshot: Snapshot, action: str, *, for_profile: bool = False) -> Dialog:
        if action == "install":
            return RegisterBundle(self.reads, self.commands, self.runtimes, snapshot)
        if action == "import_gguf":
            materials = self.profiles.materials

            def details(imported: ImportedVariant) -> Dialog:
                return Artifacts(
                    self.reads,
                    self.commands,
                    materials.models,
                    snapshot,
                    imported,
                    lambda variant: self.editor(snapshot, variant),
                )

            return ImportModel(
                self.reads,
                self.commands,
                materials.models,
                snapshot,
                available_bytes=materials.imports.available_bytes if materials.imports else None,
                model_details=details,
                for_profile=for_profile,
            )
        return Discover(self.reads, self.commands, self.profiles.materials.models, snapshot)

    def dialog(
        self, item: Action, table: InventoryTable, *, starting: bool = False
    ) -> Dialog | ReleasePicker | None:
        snapshot, row = table.snapshot, table.selected
        key = item.id.removeprefix("shell.")
        if snapshot is None or key not in self.actions(table, starting=starting):
            return None

        service = self.commands.performance
        if key == "benchmark" and row and service:
            return Benchmark(self.reads, self.commands, service, snapshot, row)
        if key == "results" and service:
            return Results(self.reads, service, snapshot.offline)
        if key == "manage" and self.cleanup:
            return Manage(self.reads, self.commands, self.cleanup, snapshot)

        def editor(variant: str = "") -> Dialog:
            return self.editor(snapshot, variant, target=table.target if key == "edit" else None)

        documents = {"import": ImportProfile, "duplicate": Duplicate, "remove": Remove}
        if key in documents:
            return documents[key](
                self.reads,
                self.profiles,
                snapshot,
                key,
                row if item.requires_row else None,
                lambda action: self.register(snapshot, action, for_profile=True),
                lambda current: self.release_picker(snapshot, current),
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
        if key == "versions" and row:
            return build_picker(self.reads, self.commands, self.runtimes, snapshot, family=row.key)
        if item.destination == "versions" and row:
            return Versions(self.reads, self.commands, self.runtimes, snapshot, row)
        if item.destination == "rename" and row:
            return RenameModel(self.reads, self.profiles.materials.models, snapshot, row)
        if item.destination == "artifacts" and row:
            return Artifacts(
                self.reads, self.commands, self.profiles.materials.models, snapshot, row, editor
            )
        if item.destination in ("discover", "bundle", "import_gguf"):
            return self.register(snapshot, key)
        return None
