"""Inspect a pinned download manifest without fetching its files."""

import asyncio
from functools import partial
from pathlib import Path

from textual.app import ComposeResult
from textual.containers import Vertical, VerticalScroll
from textual.widgets import Input, Static

from llm_recipes.application.contracts import Request, Snapshot
from llm_recipes.application.models.registration import Models
from llm_recipes.application.models.sources import PinnedFile
from llm_recipes.domain.contracts import Problem, Reason
from llm_recipes.tui.components.inventory import Target
from llm_recipes.tui.navigation.registry import Action, lookup
from llm_recipes.tui.observations.inspection import Inspection, bindings
from llm_recipes.tui.observations.reads import Reads, explain
from llm_recipes.tui.reviews.view import ReviewScreen
from llm_recipes.tui.workspaces.instances.review import open_review
from llm_recipes.tui.workspaces.jobs.commands import JobCommands
from llm_recipes.tui.workspaces.models.selection import Selection, inventory


def _inspect(models: Models, path: Path) -> tuple[PinnedFile, ...]:
    if not str(path).isprintable() or not path.is_absolute():
        raise Problem(Reason.INVALID, "Enter an absolute local path")
    return models.manifest(path)


class Discover(Inspection[tuple[PinnedFile, ...]]):
    BINDINGS = bindings("discover")
    AUTO_FOCUS = "Input"
    DEFAULT_CSS = """
    Discover .discovery {
        width: 100%; max-width: 120; height: 100%; padding: 0 1; background: $panel;
    }
    Discover VerticalScroll { height: 1fr; }
    """

    def __init__(
        self, reads: Reads, commands: JobCommands, models: Models, snapshot: Snapshot
    ) -> None:
        self.source = ""
        self.models = models
        super().__init__("discover", reads, snapshot.offline, self.query_source(), self.show_source)
        self.commands = commands
        self.snapshot = snapshot
        self.path = Input(placeholder="Absolute path", id="discovery-path")
        self.discovery: tuple[PinnedFile, ...] = ()
        self.viewport = VerticalScroll(self.body)

    def compose(self) -> ComposeResult:
        with Vertical(classes="discovery"):
            yield Static("Download model", classes="title")
            yield Static("Local manifest for public HTTPS files / Enter: inspect metadata only")
            yield self.path
            yield self.viewport
            yield self.bar

    def on_input_changed(self, event: Input.Changed) -> None:
        if self.active and event.input is self.path and self.path.value != self.source:
            self.reads.stop()
            self.source = ""
            self.reset_source()
            self.instructions()

    def on_input_submitted(self) -> None:
        if self.path.has_focus:
            self.dispatch(lookup("discover.scan"))

    def reset_source(self) -> None:
        self.discovery = ()
        self.viewport.scroll_to(y=0, animate=False)

    def instructions(self) -> None:
        self.present(
            "Choose a trusted JSON manifest with size and SHA-256 for each file.\n"
            "Public HTTPS only. No credentials or gated sources. Inspection never downloads.\n"
            "Runtime and GPU fit may be unknown until acquisition.",
            "Enter a path and inspect it",
            actions=("scan",),
        )

    def query_source(self) -> partial[tuple[PinnedFile, ...]]:
        return partial(_inspect, self.models, Path(self.source))

    def reload(self, *, manual: bool = False) -> None:
        if self.pending or not self.active:
            return
        if self.models.store != self.snapshot.store:
            self.present("Store changed. Return and refresh.", "Inspection unavailable", "failed")
            return
        if not self.source or self.source != self.path.value:
            self.instructions()
            return
        self.query_result = self.query_source()
        self.present("Inspecting source…", "No work submitted")
        super().reload(manual=manual)

    def receive(self, result: tuple[PinnedFile, ...] | Problem) -> None:
        if not self.active or self.source != self.path.value:
            return
        if isinstance(result, Problem):
            self.reset_source()
            self.present(
                explain(result), "Check the source and inspect again", "failed", actions=("scan",)
            )
            return
        self.show_source(result)

    def show_source(self, result: tuple[PinnedFile, ...]) -> None:
        first = not self.discovery
        self.discovery = result
        total = sum(file.size for file in result)
        actions: tuple[str, ...] = ("scan", "download")
        if len(result) == 1 and result[0].name.endswith(".gguf"):
            actions += ("pin",)
        self.present(
            f"{len(result)} pinned files / up to {total} B in managed storage\n"
            "Public HTTPS only. Reuse preserves ownership. Fit unknown until acquisition.\n"
            + inventory(result),
            "Metadata only / review the entire manifest before download",
            actions=actions,
        )
        if first:
            self.set_focus(self.viewport)

    async def save_pin(self, path: Path, files: tuple[PinnedFile, ...]) -> None:
        try:
            key = await asyncio.to_thread(self.models.pin_projector, path, expected=files)
        except Problem as error:
            self.reset_source()
            self.present(explain(error), "Inspect the manifest again", "failed", actions=("scan",))
        else:
            self.present(
                f"Projector pin saved: {key}\nNo download. Select it with F7 in Profiles.\n"
                + inventory(files),
                "Metadata only / Prepare reviews any download",
                actions=("scan", "download"),
            )
        finally:
            self.pending = False
            self.path.disabled = False

    def dispatch(self, item: Action) -> None:
        if self.pending:
            return
        if item.context != "form":
            super().dispatch(item)
            return
        if not self.active or not item.availability(self.context):
            return
        if item.id == "discover.scan":
            self.source = self.path.value
            self.reload(manual=True)
            return
        result = self.discovery
        if not result or self.source != self.path.value:
            return
        if item.id == "discover.pin":
            self.reads.stop()
            self.pending = True
            self.path.disabled = True
            self.present("Saving projector metadata…", "No download")
            self.app.run_worker(self.save_pin(Path(self.source), result), group="projector-pin")
            return
        request = Request("models.acquire", str(Path(self.source)))
        selection = Selection(request, result)
        review = ReviewScreen(
            self.reads,
            self.commands,
            Target(self.snapshot.store, request.target, self.snapshot.revision),
            self.offline,
            lambda: self.commands.operations.preview(request, self.snapshot),
            operation=request.operation,
            subject=selection.subject,
            guard=selection.guard,
        )
        open_review(self, review)
