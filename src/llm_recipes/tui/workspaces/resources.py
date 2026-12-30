"""Route fresh catalog selections to the shared workspace forms."""

from collections.abc import Callable
from dataclasses import dataclass

from rich.text import Text
from textual.app import ComposeResult
from textual.widgets import DataTable, Input

from llm_recipes.application.contracts import Receipt, Snapshot, Workspace
from llm_recipes.application.models.workspace import ImportedVariant
from llm_recipes.application.profiles.workspace import ProfileWorkspace
from llm_recipes.application.removal import Inventory
from llm_recipes.application.runtimes.workspace import RuntimeWorkspace
from llm_recipes.domain.contracts import Problem, Reason
from llm_recipes.tui.components.frame import WorkspaceFrame, WorkspaceStrip
from llm_recipes.tui.components.inventory import InventoryTable, Target, plain
from llm_recipes.tui.navigation.dialogs import Dialog, Result
from llm_recipes.tui.navigation.registry import WORKSPACE_ACTIONS, Action, lookup
from llm_recipes.tui.observations.inspection import Inspection, bindings
from llm_recipes.tui.observations.inventory import Selection
from llm_recipes.tui.observations.reads import Reads, explain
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
from llm_recipes.tui.workspaces.runtimes.build import BuildState, RuntimeBuild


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
            and not action.id.startswith("shell.job_")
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

    def open_receipt_models(
        self, receipt: Receipt, offline: bool, restore: Callable[[Problem | None], None]
    ) -> None:
        if not receipt.history_cleared or not self.matches_store(receipt.store):
            return
        app = self.reads.app
        caller = app.screen
        inspection = ReceiptModels(self, receipt, offline)

        def back_error(error: Problem | None) -> None:
            if app.screen is caller:
                restore(error)

        def back(_: Result | None) -> None:
            if app.screen is caller:
                self.reads.start(inspection.check_receipt, back_error)

        app.push_screen(inspection, back)

    def release_picker(self, snapshot: Snapshot, current: str) -> RuntimeBuild:
        selected = Target(snapshot.store, current, "") if current else None
        return RuntimeBuild(
            self.reads,
            self.commands,
            self.runtimes,
            snapshot,
            BuildState(selection=selected),
            for_profile=True,
        )

    def editor(
        self,
        snapshot: Snapshot,
        variant: str = "",
        *,
        target: Target | None = None,
        focus_blocker: bool = False,
    ) -> Editor:
        return Editor(
            self.reads,
            self.profiles,
            snapshot,
            target=target,
            focus_blocker=focus_blocker,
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
                inspect_models=self.open_receipt_models,
                for_profile=for_profile,
            )
        return Discover(self.reads, self.commands, self.profiles.materials.models, snapshot)

    def dialog(
        self,
        item: Action,
        table: InventoryTable,
        *,
        starting: bool = False,
        focus_blocker: bool = False,
    ) -> Dialog | None:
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
            return self.editor(
                snapshot,
                variant,
                target=table.target if key == "edit" else None,
                focus_blocker=focus_blocker and key == "edit",
            )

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
            return start(self.reads, self.commands, snapshot, row, self.profiles)
        if item.destination == "editor":
            return editor()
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


class ReceiptModels(Inspection[Snapshot]):
    """Inspect the Models inventory without leaving or changing the cleared receipt."""

    BINDINGS = bindings("receipt_models")
    AUTO_FOCUS = "InventoryTable"
    DEFAULT_CSS = "ReceiptModels { background: $background; }"

    def __init__(self, resources: Resources, receipt: Receipt, offline: bool) -> None:
        self.resources = resources
        self.receipt = receipt
        self.table = InventoryTable(Workspace.MODELS)
        self.frame = WorkspaceFrame(Workspace.MODELS, self.table, Input())
        super().__init__(
            "receipt_models", resources.reads, offline, self.read_models, self.show_models
        )
        self.bar.add_class("-frame")

    def compose(self) -> ComposeResult:
        yield WorkspaceStrip("Models")
        yield self.frame
        yield self.bar

    def check_receipt(self) -> None:
        if self.resources.commands.receipt_job(self.receipt) != self.receipt:
            raise Problem(Reason.CHANGED, "Original cleared receipt changed")

    def read_models(self) -> Snapshot:
        self.check_receipt()
        observations = self.resources.commands.observations
        if observations is None:
            raise Problem(Reason.UNAVAILABLE, "Models inventory unavailable")
        snapshot = Selection(Workspace.MODELS, None, None, "").read(observations)
        if snapshot.problem or not snapshot.fresh:
            raise Problem(snapshot.problem or Reason.UNAVAILABLE, "Models inventory unavailable")
        if snapshot.store != self.receipt.store:
            raise Problem(Reason.CHANGED, "Models inventory is not in the original store")
        self.check_receipt()
        return snapshot

    def reload(self, *, manual: bool = False) -> None:
        if self.active:
            self.table.loading = True
            self.frame.heading.show_target("Inspect Models", "Unconfirmed")
            self.present_selection()
            super().reload(manual=manual)

    def receive(self, result: Snapshot | Problem) -> None:
        if self.active and isinstance(result, Problem):
            self.table.observe(Selection.capture(self.table).failure(result))
            self.frame.heading.show_target("Inspect Models", "Unavailable")
            self.frame.show_selection("")
            self.frame.body.update(Text(explain(result)))
            self.present(
                "", "Inspection unavailable / Back returns to the original receipt", "warning"
            )
        else:
            super().receive(result)

    def show_models(self, snapshot: Snapshot) -> None:
        self.table.observe(snapshot)
        self.present_selection()

    def present_selection(self) -> None:
        row = self.table.selected
        self.frame.show_selection(row.label if row else "")
        self.frame.body.update(
            Text(
                "A matching name is not proof.\n"
                + plain(f"No evidence ties a model to Job {self.receipt.job_id}.\n")
                + "Back returns to the original receipt. The outcome remains unknown."
            )
        )
        self.present(
            "",
            "Unconfirmed / Read-only inventory",
            "warning",
            actions=("inspect",) if row and not self.table.loading else (),
        )

    def on_data_table_row_highlighted(self, event: DataTable.RowHighlighted) -> None:
        if event.data_table is self.table and self.active and self.table.selected:
            self.present_selection()

    def on_inventory_table_activated(self, event: InventoryTable.Activated) -> None:
        event.stop()
        if event.table is self.table and event.target == self.table.target:
            self.dispatch(lookup("receipt_models.inspect"))

    def dispatch(self, item: Action) -> None:
        if item.id != "receipt_models.inspect":
            super().dispatch(item)
            return
        snapshot, row = self.table.snapshot, self.table.selected
        if not (self.active and item.availability(self.context) and snapshot and row):
            return
        self.app.push_screen(
            Artifacts(
                self.reads,
                self.resources.commands,
                self.resources.profiles.materials.models,
                snapshot,
                row,
                receipt_check=self.check_receipt,
            )
        )
