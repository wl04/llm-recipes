"""Show the registered file graph and verify the chosen model only on request."""

from collections.abc import Callable
from dataclasses import replace
from functools import partial

from textual.app import ComposeResult
from textual.containers import Vertical, VerticalScroll
from textual.widgets import Static

from llm_recipes.application.catalog import Kind
from llm_recipes.application.contracts import Row, Snapshot, Workspace
from llm_recipes.application.models.registration import Models
from llm_recipes.application.models.workspace import (
    ImportedVariant,
    RegisteredVariant,
    Registration,
    registration,
)
from llm_recipes.domain.contracts import Problem, Reason
from llm_recipes.tui.components.inventory import Target, plain
from llm_recipes.tui.components.picker import ResourcePicker
from llm_recipes.tui.navigation.dialogs import Dialog
from llm_recipes.tui.navigation.registry import Action
from llm_recipes.tui.observations.inspection import Inspection, bindings
from llm_recipes.tui.observations.reads import Reads, explain
from llm_recipes.tui.workspaces.jobs.commands import JobCommands
from llm_recipes.tui.workspaces.models.discover import Discover


def _row(variant: RegisteredVariant) -> Row:
    record = variant.record
    quantization = ", ".join(variant.quantization) or "unknown quantization"
    size = sum(file.size for file in variant.files)
    ownership = ", ".join(sorted({file.ownership for file in variant.files}))
    summary = (
        f"{variant.format} / {variant.architecture or 'unknown'} / {quantization} / "
        f"{size} B / {ownership}"
    )
    if variant.preparer:
        summary = f"Reported preparer: {variant.preparer} / {summary}"
    return Row(record.id, record.fingerprint, variant.name, "Registered", summary)


def _details(variant: RegisteredVariant, links: dict[str, str]) -> list[str]:
    key = variant.record.id
    profiles = []
    derived = []
    for consumer in variant.consumers:
        if consumer.kind == Kind.PROFILE:
            roles = [role for role, target in consumer.inputs if target == key]
            profiles.append(f"{consumer.label} ({', '.join(roles)})")
        elif consumer.kind == Kind.CONVERSION:
            derived.append(f"{consumer.label} ({consumer.id})")
    lines = [
        f"Variant: {key}",
        "Profiles: " + (", ".join(profiles) or "none"),
        "Derived assets: " + (", ".join(derived) or "none"),
        f"Files and shards: {len(variant.files)}",
    ]
    for file in variant.files:
        lines.extend(
            (
                f"{file.name} / {file.ownership} / {file.size} B",
                file.path,
                f"SHA-256: {file.sha256 or 'Not computed'}",
            )
        )
        if link := links.get(file.name):
            lines.append(f"External link target: {link}")
    return lines


class Artifacts(Inspection[Registration]):
    BINDINGS = bindings("artifacts")

    def __init__(
        self,
        reads: Reads,
        commands: JobCommands,
        models: Models,
        snapshot: Snapshot,
        row: Row | ImportedVariant,
        editor: Callable[[str], Dialog] | None = None,
        *,
        receipt_check: Callable[[], None] | None = None,
    ) -> None:
        super().__init__(
            "artifacts",
            reads,
            snapshot.offline,
            self.inspect,
            self.show_model,
        )
        self.commands = commands
        self.models = models
        self.snapshot = snapshot
        self.row = row
        self.editor = editor
        self.receipt_check = receipt_check
        self.model: Registration | None = None
        self.selected: Target | None = None
        if isinstance(row, ImportedVariant):
            self.selected = Target(row.store, row.variant.id, row.variant.fingerprint)
        self.viewport = VerticalScroll(self.body)

    def inspect(self, *, verify: bool = False) -> Registration:
        if self.receipt_check:
            self.receipt_check()
        row = self.row
        if isinstance(row, Row):
            if self.receipt_check is None:
                return registration(self.models, row.key, verify=verify)
            changed = "Model changed. Go Back to the receipt, then reopen Inspect Models."
            current = self.models.catalog.get(row.key)
            if (current.fingerprint, current.label) != (row.revision, row.label):
                raise Problem(Reason.CHANGED, changed)
            model = registration(self.models, row.key, verify=verify)
            if self.models.catalog.get(row.key) != current:
                raise Problem(Reason.CHANGED, changed)
            self.receipt_check()
            return model
        if row.store != self.models.store or self.models.catalog.get(row.model.id) != row.model:
            raise Problem(
                Reason.CHANGED, "Imported model changed. Refresh the import.", row.model.id
            )
        return registration(self.models, row.model.id, verify=verify)

    def compose(self) -> ComposeResult:
        with Vertical(classes="dialog"):
            yield Static("Model variants and files", classes="title")
            yield self.viewport
            yield self.bar

    def reload(self, *, manual: bool = False, preserve_focus: bool = False) -> None:
        if not self.active:
            return
        if (
            self.snapshot.store != self.models.store
            or not self.snapshot.fresh
            or self.snapshot.problem
            or (
                isinstance(self.row, Row)
                and (self.snapshot.scope != Workspace.MODELS or self.row not in self.snapshot.rows)
            )
        ):
            self.present("Return to Models and refresh.", "Registration unavailable", "failed")
            return
        if not preserve_focus:
            self.present("Reading registration…", "Inspecting…")
        super().reload(manual=manual)

    def show_model(self, model: Registration) -> None:
        self.model = model
        count = len(model.variants)
        if count == 1 and self.selected is None:
            record = model.variants[0].record
            self.selected = Target(self.models.store, record.id, record.fingerprint)
        unit = "variant" if count == 1 else "variants"
        label = self.row.label if isinstance(self.row, Row) else self.row.model.label
        lines = [f"{label} / {count} {unit} / complete at registration"]
        local_import = not model.pins
        message, tone = "Not verified / Verify files to check the current bytes", "normal"
        if model.failure:
            message, tone = "Verification failed", "failed"
            lines.append(explain(model.failure))
        elif model.verified:
            message, tone = "Verified / file identity matches this registration", "success"
        if self.editor:
            lines.append("New profile compares all choices for a runtime and GPU.")
        actions = ["select", "check"]
        if self.editor and not local_import:
            actions.append("repair")
        others = []
        selected = False
        for variant in model.variants:
            row = _row(variant)
            summary = f"{row.label} / {row.summary}"
            if self.selected == Target(self.models.store, row.key, row.revision):
                selected = True
                if self.editor:
                    actions.append("new")
                lines.append(f"Selected: {summary}")
                lines.extend(_details(variant, dict(model.import_links)))
            else:
                others.append(summary)
        if self.selected and not selected:
            message, tone = "Selection unavailable / choose another variant", "warning"
        lines.extend(others)
        lines.extend(
            (
                f"Source: {model.source}",
                f"Source revision: {model.proof}",
                *(f"{pin.name}: {pin.url}" for pin in model.pins),
            )
        )
        if self.editor:
            lines.append(
                "For replacement local files, open Import model from Models."
                if local_import
                else "Repair reviews a new download using the recorded pins."
            )
        else:
            lines.insert(
                0, "A matching name is not proof. This inspection cannot confirm the import."
            )
            message, tone = f"Unconfirmed / {message}", "warning"
        lines.append("Verifying files does not change files or profiles.")
        self.present("\n".join(map(plain, lines)), message, tone, actions=tuple(actions))

    def choose(self, target: Target | None) -> None:
        if target and self.model:
            self.selected = target
            self.viewport.scroll_to(y=0, animate=False)
            self.show_model(self.model)

    def dispatch(self, item: Action) -> None:
        if item.context != "form":
            super().dispatch(item)
            return
        if not self.active or not item.availability(self.context) or not self.model:
            return
        self.reads.stop()
        if item.id == "artifacts.select":
            rows = tuple(_row(v) for v in self.model.variants)
            picker = ResourcePicker(replace(self.snapshot, rows=rows), self.selected)
            self.app.push_screen(picker, self.choose)
        elif item.id == "artifacts.new" and self.editor and self.selected:
            self.app.push_screen(
                self.editor(self.selected.key), lambda _: self.reload(preserve_focus=True)
            )
        elif item.id == "artifacts.check":
            self.present("Checking files…", "Verifying this model…")
            query = partial(self.inspect, verify=True)
            self.reads.start(query, self.receive, manual=True)
        elif item.id == "artifacts.repair" and self.editor:
            discover = Discover(self.reads, self.commands, self.models, self.snapshot)
            discover.path.value = self.model.source
            self.app.push_screen(discover, self.restore)
