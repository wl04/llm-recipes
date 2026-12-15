"""A new file is exclusive; replacement requires a separate file-bound decision."""

import asyncio
from pathlib import Path
from typing import override

from rich.text import Text
from textual.app import ComposeResult
from textual.containers import Vertical, VerticalScroll
from textual.widgets import Input, Static

from llm_recipes.application.contracts import Row, Snapshot
from llm_recipes.application.profiles.workspace import ProfileWorkspace
from llm_recipes.domain.contracts import Problem, Reason
from llm_recipes.tui.components.inventory import plain
from llm_recipes.tui.navigation.registry import Action
from llm_recipes.tui.observations.inspection import Inspection, bindings
from llm_recipes.tui.observations.reads import Reads, explain


class Export(Inspection[str | None]):
    BINDINGS = bindings("export")
    AUTO_FOCUS = "Input"

    def __init__(
        self, reads: Reads, service: ProfileWorkspace, snapshot: Snapshot, row: Row
    ) -> None:
        super().__init__("export", reads, snapshot.offline, self.inspect_file, self.checked)
        self.service = service
        self.row = row
        self.field = Input(placeholder="Absolute path to a portable profile file")
        self.path = Path()
        self.proof: str | None = None
        self.outcome: Problem | bool | None = None

    def compose(self) -> ComposeResult:
        with Vertical(classes="dialog"):
            yield Static("Export portable profile", classes="title")
            with VerticalScroll():
                yield Static(Text(plain(f"{self.row.label} / revision {self.row.revision}")))
                yield self.field
                yield self.body
            yield self.bar

    @override
    def reload(self, *, manual: bool = False) -> None:
        if not self.active or self.pending:
            return
        self.reads.stop()
        self.proof = None
        if self.outcome is True:
            self.dismiss()
            return
        if isinstance(self.outcome, Problem):
            uncertain = self.outcome.reason == Reason.UNCERTAIN
            self.present(
                explain(self.outcome),
                "Inspect the destination" if uncertain else "Export refused",
                "failed",
                actions=() if uncertain else ("confirm",),
            )
            self.field.disabled = uncertain
            return
        self.present(
            "Write settings and requirements, without credentials, paths or local IDs.",
            "Ctrl+S: export / existing files require separate confirmation",
            actions=("confirm",) if self.field.value.strip() else (),
        )

    def on_input_changed(self) -> None:
        if self.active and not self.pending and not self.field.disabled:
            self.outcome = None
            self.reload()

    def inspect_file(self) -> str | None:
        path = self.path
        if not path.is_absolute() or not str(path).isprintable():
            raise Problem(Reason.INVALID, "Enter an absolute output path")
        return self.service.destination(path)

    def dispatch(self, item: Action) -> None:
        if not self.active or self.pending or not item.availability(self.context):
            return
        if item.context != "form":
            super().dispatch(item)
            return
        if self.bar.layout_result.blocked:
            return
        if item.command == "confirm":
            self.path = Path(self.field.value)
            self.outcome = None
            self.present("Checking export destination…", "Inspecting…")
            self.reads.start(self.inspect_file, self.receive)
        elif item.command == "replace" and self.proof and self.path == Path(self.field.value):
            self.submit(self.proof)

    def receive(self, result: str | Problem | None) -> None:
        if self.active and isinstance(result, Problem):
            self.outcome = result
            self.reload()
        else:
            super().receive(result)

    def checked(self, proof: str | None) -> None:
        if self.path != Path(self.field.value):
            self.reload()
        elif proof is None:
            self.submit(None)
        else:
            self.proof = proof
            self.present(
                f"Replace this existing portable profile?\n{plain(self.path)}\n"
                "This removes the previous contents of the selected file.",
                "Review the path / Back keeps the existing file",
                "warning",
                actions=("replace",),
            )
            self.set_focus(self.bar.buttons[0])

    def submit(self, proof: str | None) -> None:
        self.pending = True
        self.proof = None
        self.field.disabled = True
        self.present("Writing portable profile…", "Exporting…")
        self.app.run_worker(self.publish(self.path, proof), group="profiles")

    async def publish(self, path: Path, proof: str | None) -> None:
        try:
            revision = int(self.row.revision)
            if proof is None:
                await asyncio.to_thread(self.service.export, self.row.key, revision, path)
            else:
                await asyncio.to_thread(
                    self.service.replace_export, self.row.key, revision, path, proof
                )
            self.outcome = True
        except Problem as error:
            self.outcome = error
        self.pending = False
        self.reload()
