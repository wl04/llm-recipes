"""Local profile commands with revision-bound targets and explicit confirmation."""

import asyncio
from collections.abc import Callable
from pathlib import Path
from typing import override

from rich.text import Text
from textual.app import ComposeResult
from textual.containers import Vertical, VerticalScroll
from textual.widgets import Input, Static

from llm_recipes.application.contracts import Row, Snapshot
from llm_recipes.application.profiles.portable import Imported
from llm_recipes.application.profiles.workspace import ProfileWorkspace
from llm_recipes.domain.contracts import Problem, Reason
from llm_recipes.tui.components.inventory import plain
from llm_recipes.tui.components.picker import ResourcePicker
from llm_recipes.tui.navigation.dialogs import Dialog, Result
from llm_recipes.tui.navigation.registry import Action, lookup
from llm_recipes.tui.observations.inspection import Inspection, bindings
from llm_recipes.tui.observations.reads import Reads, explain

from .editor import Editor


class Document(Inspection[Imported]):
    AUTO_FOCUS = "Input, ActionButton"

    def __init__(
        self,
        reads: Reads,
        service: ProfileWorkspace,
        snapshot: Snapshot,
        action: str,
        row: Row | None,
        registration: Callable[[str], Dialog],
        pick_release: Callable[[str], ResourcePicker] | None = None,
    ) -> None:
        view = "portable" if action == "import" else action
        super().__init__(view, reads, snapshot.offline, self.load, self.open_draft)
        self.service = service
        self.snapshot = snapshot
        self.operation = action
        self.registration = registration
        self.pick_release = pick_release
        self.row = row
        self.field = Input(placeholder="Absolute path" if action == "import" else "New name")
        self.field.display = action != "remove"
        self.field.max_length = 128 if action == "duplicate" else 0
        self.result: Result | Problem | None = None

    @property
    @override
    def exit_warning(self) -> str:
        if not self.field.value:
            return ""
        if self.operation == "import":
            return "The portable profile path will be lost."
        if self.operation == "duplicate":
            return "The new profile name will be lost."
        return ""

    def compose(self) -> ComposeResult:
        with Vertical(classes="dialog"):
            yield Static(Text(lookup(f"shell.{self.operation}").label.rstrip("…")), classes="title")
            with VerticalScroll():
                if self.row:
                    row = self.row
                    yield Static(Text(plain(f"{row.label} / revision {row.revision} / {row.key}")))
                yield self.field
                yield self.body
            yield self.bar

    @override
    def reload(self, *, manual: bool = False) -> None:
        if not self.active:
            return
        if self.result:
            self.complete()
        elif not self.pending:
            self.prompt()

    def prompt(self, error: Problem | None = None) -> None:
        message = {
            "duplicate": "Create a new profile using the same references. No files are copied.",
            "remove": "Remove only this profile? All shared resources and files stay in place.",
            "import": "Open an editable draft. No downloads, saves or launches.",
        }[self.operation]
        if error:
            message = explain(error) + "\n" + message
        actions = ("open",) if self.operation == "import" else ("confirm",)
        self.present(
            message,
            "Not completed" if error else "Esc: Back / Ctrl+S: confirm",
            "failed" if error else "normal",
            actions=actions if self.operation == "remove" or self.field.value.strip() else (),
        )

    def on_input_changed(self) -> None:
        if self.active and not self.pending:
            self.reads.stop()
            self.prompt()

    def load(self) -> Imported:
        path = Path(self.field.value)
        if not path.is_absolute():
            raise Problem(Reason.INVALID, "Enter an absolute portable profile path")
        return self.service.load(path)

    def receive(self, result: Imported | Problem) -> None:
        if self.active and isinstance(result, Problem):
            self.prompt(result)
        else:
            super().receive(result)

    def open_draft(self, imported: Imported) -> None:
        editor = Editor(
            self.reads,
            self.service,
            self.snapshot,
            imported=imported,
            register=self.registration,
            pick_release=self.pick_release,
        )

        def finished(result: Result | None) -> None:
            self.dismiss(result)

        self.app.push_screen(editor, finished)

    def dispatch(self, item: Action) -> None:
        if self.pending or not self.active or not item.availability(self.context):
            return
        if item.context != "form":
            super().dispatch(item)
            return
        if self.bar.layout_result.blocked:
            return
        if item.destination == "editor":
            self.present("Checking requirements and local matches…", "Reading profile…")
            self.reads.start(self.load, self.receive)
        elif self.row:
            self.pending = True
            self.field.disabled = True
            self.present("Checking the selected revision…", "Saving…")
            self.app.run_worker(
                self.commit_change(item, self.row, self.field.value), group="profiles"
            )

    async def commit_change(self, item: Action, row: Row, value: str) -> None:
        profiles = self.service.profiles
        try:
            if not row.revision.isascii() or not row.revision.isdecimal():
                raise Problem(Reason.CHANGED, "Refresh the selected profile")
            revision = int(row.revision)
            if self.operation == "duplicate":
                copy = await asyncio.to_thread(profiles.duplicate, row.key, revision, value)
                self.result = Result(item, copy.id)
            elif self.operation == "remove":
                await asyncio.to_thread(profiles.remove, row.key, revision)
                self.result = Result(item)
            else:
                raise Problem(Reason.INVALID, "Unknown profile operation")
        except Problem as error:
            self.result = error
        if self.active:
            self.complete()

    def complete(self) -> None:
        self.pending = False
        if isinstance(self.result, Problem):
            self.field.disabled = False
            self.prompt(self.result)
            self.result = None
        elif self.result:
            self.dismiss(self.result)


class ImportProfile(Document):
    BINDINGS = bindings("portable")


class Duplicate(Document):
    BINDINGS = bindings("duplicate")


class Remove(Document):
    BINDINGS = bindings("remove")
