"""Rename the selected model without inspecting its files."""

import asyncio
from typing import override

from textual.app import ComposeResult
from textual.containers import Vertical, VerticalScroll
from textual.widgets import Input, Static

from llm_recipes.application.contracts import Row, Snapshot
from llm_recipes.application.models.naming import reported_text
from llm_recipes.application.models.registration import Models
from llm_recipes.domain.contracts import Problem
from llm_recipes.tui.navigation.dialogs import Result
from llm_recipes.tui.navigation.registry import Action, lookup
from llm_recipes.tui.observations.inspection import Inspection, bindings
from llm_recipes.tui.observations.reads import Reads, explain


class RenameModel(Inspection[None]):
    BINDINGS = bindings("rename")
    AUTO_FOCUS = "Input"

    def __init__(self, reads: Reads, models: Models, snapshot: Snapshot, row: Row) -> None:
        super().__init__("rename", reads, snapshot.offline, lambda: None, lambda _: None)
        self.models = models
        self.row = row
        self.field = Input(value=row.label, placeholder="Display name")
        self.result: Result | Problem | None = None

    def compose(self) -> ComposeResult:
        with Vertical(classes="dialog"):
            yield Static("Rename model", classes="title")
            with VerticalScroll():
                yield Static("Display name")
                yield self.field
                yield self.body
            yield self.bar

    @override
    def reload(self, *, manual: bool = False) -> None:
        if not self.active or self.pending:
            return
        if isinstance(self.result, Result):
            self.dismiss(self.result)
            return
        text = "Rename changes only the display name. Files and profiles stay in place."
        error = self.result
        if error:
            text = explain(error) + "\n" + text
        self.present(
            text,
            "Rename not saved" if error else "Enter a display name",
            "failed" if error else "normal",
            actions=("confirm",) if reported_text(self.field.value) else (),
        )

    def on_input_changed(self) -> None:
        self.reload()

    def on_input_submitted(self) -> None:
        self.dispatch(lookup("rename.confirm"))

    def dispatch(self, item: Action) -> None:
        if self.pending:
            return
        if item.id != "rename.confirm":
            super().dispatch(item)
            return
        if not self.active or not item.availability(self.context) or self.bar.layout_result.blocked:
            return
        self.pending = True
        self.field.disabled = True
        self.present("Checking the selected model…", "Saving…")
        self.app.run_worker(self.save(item, self.field.value), group="model-rename")

    async def save(self, item: Action, value: str) -> None:
        try:
            await asyncio.to_thread(
                self.models.rename, self.row.key, value, expected=self.row.revision
            )
        except Problem as error:
            self.result = error
        else:
            self.result = Result(item, self.row.key)
        self.pending = False
        self.field.disabled = False
        self.reload()
