"""First-run selection before the launcher opens a store or binds any commands."""

import asyncio
from collections.abc import Callable
from importlib.resources import files
from pathlib import Path
from typing import ClassVar

from rich.text import Text
from textual.app import App, ComposeResult
from textual.binding import Binding, BindingType
from textual.containers import Vertical, VerticalScroll
from textual.widgets import Button, Input, Static

from llm_recipes.application.contracts import StorageLocation
from llm_recipes.domain.contracts import Problem, Reason

from .components.bar import ActionBar, ActionButton
from .navigation.dialogs import Dialog, ResizeGuard, Result, help_options, undersized
from .navigation.registry import STORAGE_ACTIONS, Context, lookup
from .observations.reads import Reads, explain


class StorageApp(App[None], inherit_bindings=False):
    """Only an explicit, successful initialization hands a path to the main application."""

    ENABLE_COMMAND_PALETTE = False
    CSS = (
        files("llm_recipes").joinpath("tui/styles/shell.tcss").read_text(encoding="utf-8")
        + """
        Screen { align: center middle; }
        #storage { height: 21; width: 96%; max-width: 90; padding: 1 2; }
        #storage Input { margin: 1 0; }
        #storage-summary { height: 2; }
    """
    )
    BINDINGS: ClassVar[list[BindingType]] = [
        Binding(item.binding, f"invoke('{item.id}')", item.label, show=False)
        for item in STORAGE_ACTIONS
    ]

    def __init__(
        self,
        proposed: Path,
        preview: Callable[[Path], StorageLocation],
        initialize: Callable[[StorageLocation], str],
    ) -> None:
        super().__init__()
        self.proposed = str(proposed)
        self.preview = preview
        self.initialize = initialize
        self.reads = Reads(self, None)
        self.selection: StorageLocation | None = None
        self.selected: Path | None = None
        self.saving = False
        self.summary = Static(id="storage-summary")
        self.details = Static()
        self.bar = ActionBar("storage")

    def compose(self) -> ComposeResult:
        with Vertical(id="storage", classes="dialog"):
            yield Static("Welcome to llm-recipes", classes="title")
            yield Static("Choose storage for models, runtimes, conversions and reports.")
            yield Static("Use a new or empty directory. Check that your drive is mounted.")
            self.field = Input(
                value=self.proposed, placeholder="Absolute path to an empty directory"
            )
            yield self.field
            yield self.summary
            with VerticalScroll():
                yield self.details
            yield Static("Initialize saves this path. The database and settings stay separate.")
            yield self.bar

    def on_unmount(self) -> None:
        self.reads.close()

    def on_resize(self) -> None:
        self.call_later(self.check_size)

    def check_size(self) -> None:
        if undersized(self.size):
            if not self.saving and not any(isinstance(s, ResizeGuard) for s in self.screen_stack):
                self.push_screen(ResizeGuard())
            return
        if isinstance(self.screen, Dialog) and self.screen.compact_quit:
            self.screen.dismiss()
        if isinstance(self.screen, ResizeGuard):
            self.screen.dismiss()

    def on_input_changed(self) -> None:
        self.check_location()

    def on_input_submitted(self) -> None:
        self.check_location()

    def check_location(self) -> None:
        if self.saving:
            return
        path = Path(self.field.value)
        self.selection = None
        self.summary.update("Checking location…")
        self.details.update(Text(str(path)))
        self.bar.present(Context("storage", "Checking location"), "Esc: Cancel")

        def present(result: StorageLocation | Problem) -> None:
            if Path(self.field.value) != path:
                return
            if isinstance(result, Problem):
                self.refused(result)
                return
            self.selection = result
            self.summary.update(
                Text(
                    f"Available space: {result.available / (1 << 30):,.1f} GiB    "
                    f"Filesystem: {result.filesystem or 'unknown'}"
                )
            )
            self.details.update(Text(f"Storage: {path}\nSpace measured at: {result.ancestor}"))
            self.bar.present(
                Context("storage"), "Ctrl+S: Initialize   F2: Edit   Ctrl+P: Help   Esc: Cancel"
            )

        self.reads.start(lambda: self.preview(path), present)

    def refused(self, error: Problem) -> None:
        self.selection = None
        self.summary.update("Location unavailable")
        self.details.update(Text(explain(error)))
        if error.reason == Reason.UNCERTAIN:
            self.field.disabled = True
            self.summary.update("Check the registered location before reopening")
            self.bar.present(
                Context("storage", explain(error), actions=("recovery",)),
                "Esc: Exit setup",
                "failed",
            )
            return
        self.bar.present(
            Context("storage", explain(error)), "Edit the path or press Enter to retry", "failed"
        )

    def on_button_pressed(self, event: Button.Pressed) -> None:
        if isinstance(event.button, ActionButton):
            self.action_invoke(event.button.item.id)

    def action_invoke(self, identifier: str) -> None:
        if self.saving or len(self.screen_stack) != 1 or undersized(self.size):
            return
        item = lookup(identifier)
        if item.availability(self.bar.context) is not True:
            return
        if item.command == "cancel":
            self.exit()
        elif item.command == "edit":
            self.field.focus()
        elif item.command == "reset":
            self.field.focus()
            if self.field.value == self.proposed:
                self.check_location()
            else:
                self.field.value = self.proposed
        elif item.destination == "quit":
            self.push_screen(Dialog("quit"))
        elif item.destination == "help":
            self.push_screen(Dialog("help", choices=help_options(self.bar.context)), self.restore)
        elif (
            item.destination == "profiles"
            and not self.bar.layout_result.blocked
            and self.selection
            and self.selection.path == Path(self.field.value)
        ):
            self.saving = True
            self.field.disabled = True
            self.bar.disabled = True
            self.bar.present(Context("storage"), "Initializing storage…")
            self.run_worker(self.save(self.selection), group="commands")

    def restore(self, result: Result | None) -> None:
        if result:
            self.action_invoke(result.action.id)

    async def save(self, selection: StorageLocation) -> None:
        try:
            await asyncio.to_thread(self.initialize, selection)
        except Problem as error:
            self.saving = False
            self.bar.disabled = False
            self.field.disabled = False
            self.field.focus()
            self.refused(error)
            self.check_size()
        else:
            self.selected = selection.path
            self.exit()
