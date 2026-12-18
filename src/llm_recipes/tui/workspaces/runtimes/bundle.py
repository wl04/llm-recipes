"""Review a staged bundle without installing an image or changing profile pins."""

from functools import partial
from pathlib import Path
from typing import override

from textual.app import ComposeResult
from textual.containers import Vertical, VerticalScroll
from textual.widgets import Button, Input, Static

from llm_recipes.application.contracts import Snapshot
from llm_recipes.application.runtimes.bundles import check_sha256
from llm_recipes.application.runtimes.workspace import RuntimeWorkspace
from llm_recipes.domain.contracts import Problem
from llm_recipes.tui.components.inventory import Target, plain
from llm_recipes.tui.navigation.registry import Action, lookup
from llm_recipes.tui.observations.inspection import Inspection, bindings
from llm_recipes.tui.observations.reads import Reads
from llm_recipes.tui.reviews.view import ReviewScreen
from llm_recipes.tui.workspaces.instances.review import open_review
from llm_recipes.tui.workspaces.jobs.commands import JobCommands


class RegisterBundle(Inspection[str]):
    BINDINGS = bindings("bundle")
    AUTO_FOCUS = "#bundle-path"

    def __init__(
        self, reads: Reads, commands: JobCommands, workspace: RuntimeWorkspace, snapshot: Snapshot
    ) -> None:
        super().__init__("bundle", reads, snapshot.offline, self.issue, self.show_issue)
        self.commands = commands
        self.workspace = workspace
        self.snapshot = snapshot
        self.path = Input(placeholder="/path/to/staged/bundle", id="bundle-path")
        self.digest = Input(placeholder="64 lowercase hexadecimal digits", id="bundle-sha256")
        self.discard = Button("Discard edits", id="bundle-discard", compact=True)
        self.discard.display = False

    def compose(self) -> ComposeResult:
        with Vertical(classes="dialog"):
            yield Static("Import trusted runtime bundle (advanced)", classes="title")
            with VerticalScroll():
                yield Static(
                    "Register verified inputs only. To build an image afterwards, "
                    "choose a version in Runtimes. Profile pins stay unchanged.\n"
                )
                yield Static("Staged bundle directory / absolute path")
                yield self.path
                yield Static("Manifest SHA-256 / obtain from a separate trusted source")
                yield self.digest
                yield self.body
                yield self.discard
            yield self.bar

    def issue(self) -> str:
        if self.snapshot.problem or not self.snapshot.fresh or not self.snapshot.store:
            return "Store unavailable. Return and refresh."
        if not self.path.value.isprintable() or not Path(self.path.value).is_absolute():
            return "Enter an absolute path to a staged bundle."
        try:
            check_sha256(self.digest.value)
        except Problem:
            return "Enter the trusted SHA-256 (64 lowercase hexadecimal digits)."
        return ""

    def show_issue(self, issue: str) -> None:
        self.discard.display = False
        self.present(
            issue,
            "Complete both fields" if issue else "Ctrl+S: Review bundle / no image build",
            actions=() if issue else ("register",),
        )

    @override
    def reload(self, *, manual: bool = False) -> None:
        # Validate the local draft only. The review worker inspects the directory.
        if self.active:
            self.show_issue(self.issue())

    def on_input_changed(self) -> None:
        self.reload()

    def on_input_submitted(self) -> None:
        if self.focused is self.path:
            self.set_focus(self.digest)
        else:
            self.dispatch(lookup("bundle.register"))

    def on_button_pressed(self, event: Button.Pressed) -> None:
        if self.active and event.button is self.discard and self.discard.display:
            self.dismiss()
        super().on_button_pressed(event)

    @property
    @override
    def exit_warning(self) -> str:
        if self.path.value or self.digest.value:
            return "Unsaved bundle edits will be lost."
        return ""

    def dispatch(self, item: Action) -> None:
        if not self.active or not item.availability(self.context):
            return
        if item.command == "back" and self.exit_warning:
            self.discard.display = True
            self.present("Keep editing or discard unsaved input.", "Confirm discard", "warning")
            self.set_focus(self.path)
        elif item.context != "form":
            super().dispatch(item)
        elif not self.issue() and not self.bar.layout_result.blocked:
            source, digest = Path(self.path.value), self.digest.value
            open_review(
                self,
                ReviewScreen(
                    self.reads,
                    self.commands,
                    Target(self.snapshot.store, digest, digest),
                    self.offline,
                    partial(
                        self.workspace.register,
                        source,
                        digest,
                        self.commands.operations,
                        self.snapshot,
                    ),
                    operation="runtimes.install",
                    guard=partial(self.workspace.guard_register, source, digest),
                    subject=f"{plain(source)}\nTrusted SHA-256:\n{digest}\nNo image build.",
                ),
            )
