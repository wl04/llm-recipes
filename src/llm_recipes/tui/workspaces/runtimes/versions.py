"""Inspect one family and hand an explicit runtime selection to shared review."""

from dataclasses import replace
from functools import partial

from rich.text import Text
from textual.app import ComposeResult
from textual.containers import Vertical, VerticalScroll
from textual.widgets import Static

from llm_recipes.application.contracts import Row, Snapshot, Workspace
from llm_recipes.application.runtimes.workspace import (
    Comparison,
    Family,
    Release,
    RuntimeWorkspace,
    Selection,
)
from llm_recipes.domain.contracts import Problem, Reason
from llm_recipes.tui.components.inventory import Target, plain
from llm_recipes.tui.components.picker import ResourcePicker
from llm_recipes.tui.navigation.registry import Action, lookup
from llm_recipes.tui.observations.inspection import Inspection, bindings
from llm_recipes.tui.observations.reads import Reads, explain
from llm_recipes.tui.reviews.view import ReviewScreen
from llm_recipes.tui.workspaces.instances.review import open_review
from llm_recipes.tui.workspaces.jobs.commands import JobCommands

from .controls import RuntimeChoices
from .presentation import comparison_text, identity, overview, row, subject


class Versions(Inspection[Family]):
    BINDINGS = bindings("versions")

    def __init__(
        self,
        reads: Reads,
        commands: JobCommands,
        workspace: RuntimeWorkspace,
        snapshot: Snapshot,
        family: Row,
    ) -> None:
        super().__init__("versions", reads, snapshot.offline, self.read_family, self.show_family)
        self.commands = commands
        self.workspace = workspace
        self.snapshot = snapshot
        self.family = family
        self.catalog: Family | None = None
        self.target: Target | None = None
        self.blocked_comparison: Release | None = None
        self.form = RuntimeChoices()
        self.comparison = Static()
        self.comparison.display = False
        self.viewport = VerticalScroll(self.body, self.comparison, self.form)

    def compose(self) -> ComposeResult:
        with Vertical(classes="dialog"):
            yield Static(Text(plain(f"Versions / {self.family.label}")), classes="title")
            yield self.viewport
            yield self.bar

    def read_family(self) -> Family:
        if self.snapshot.problem or not self.snapshot.fresh or not self.snapshot.store:
            raise Problem(Reason.CHANGED, "Store unavailable. Return and refresh.")
        family = self.workspace.family(self.family.key)
        if family.id != self.family.key or family.name != self.family.label:
            raise Problem(Reason.CHANGED, "Family changed. Return and refresh.")
        return family

    def reload(self, *, manual: bool = False) -> None:
        if not self.active:
            return
        self.catalog = None
        self.blocked_comparison = None
        self.comparison.display = False
        self.present("Reading runtime releases…", "Checking selection")
        super().reload(manual=manual)

    def receive(self, result: Family | Problem) -> None:
        if self.active and isinstance(result, Problem):
            self.form.display = False
        super().receive(result)

    def show_family(self, family: Family) -> None:
        self.catalog = family
        for release in family.releases:
            if self.target == Target(self.snapshot.store, release.id, release.runtime.bundle):
                self.form.populate(release)
                self.update_actions()
                return
        self.form.display = False
        lines = [overview(family)]
        if self.target:
            lines.extend(("Selection unavailable / bundle SHA-256:", self.target.revision))
        for release in family.releases:
            entry = row(release)
            lines.append(plain(f"{entry.label} / {entry.state} / {entry.summary}"))
        if not family.releases:
            lines.append("No versions. Import a trusted bundle in Runtimes.")
        self.present(
            "\n".join(lines),
            "Choose version to inspect an exact bundle" if family.releases else "No versions",
            "warning" if self.target else "normal",
            actions=("select",) if family.releases else (),
        )

    def update_actions(self) -> None:
        if self.catalog and self.form.display and self.form.release:
            interactive = (
                self.blocked_comparison == self.form.release and self.reads.authenticate is not None
            )
            if interactive:
                action = lookup("versions.authenticate")
                status = f"{action.binding.upper()}: {action.label}"
            else:
                status = self.form.status()
            self.present(
                f"{identity(self.form.release)}\n{overview(self.catalog)}",
                status,
                interactive=interactive,
                actions=(
                    "select",
                    *(("compare",) if self.form.release.registered else ()),
                    *self.form.selections(),
                ),
            )

    def on_selection_list_selected_changed(self) -> None:
        self.update_actions()

    def on_select_changed(self) -> None:
        self.update_actions()

    def choose(self, target: Target | None) -> None:
        if target and self.active and target != self.target:
            self.target = target
            self.form.display = False
            self.viewport.scroll_home(animate=False)
        self.reload()

    def dispatch(self, item: Action) -> None:
        if not self.active or not item.availability(self.context):
            return
        if item.command == "authenticate" and self.blocked_comparison:
            self.authenticate_comparison(self.blocked_comparison)
            return
        if item.context != "form":
            super().dispatch(item)
            return
        if not self.catalog or self.bar.layout_result.blocked:
            return
        if item.destination == "picker":
            releases = replace(
                self.snapshot,
                scope=Workspace.RUNTIMES,
                rows=tuple(row(r) for r in self.catalog.releases),
            )
            self.reads.stop()
            self.app.push_screen(ResourcePicker(releases, self.target), self.choose)
        elif item.command == "compare" and self.form.release:
            self.set_focus(self.viewport)
            self.viewport.scroll_home(animate=False)
            self.compare(self.form.release)
        elif selection := self.form.selections().get(item.id.removeprefix("versions.")):
            self.review(selection)

    def authenticate_comparison(self, release: Release) -> None:
        self.reads.stop()
        error = self.reads.challenge()
        if not self.active or self.blocked_comparison != release or self.form.release != release:
            return
        if error:
            self.message, self.tone = error, "failed"
            self.present_bar()
        else:
            self.compare(release)

    def compare(self, release: Release) -> None:
        self.blocked_comparison = None
        self.update_actions()
        self.comparison.update("Comparing preparation evidence…")
        self.comparison.display = True
        self.reads.start(partial(self.workspace.compare, release), partial(self.compared, release))

    def compared(self, release: Release, result: tuple[Comparison, ...] | Problem) -> None:
        if not self.active or self.form.release != release:
            return
        if isinstance(result, Problem):
            text = f"Cannot compare: {explain(result)}"
            if result.reason == Reason.INTERACTIVE:
                self.blocked_comparison = release
                self.update_actions()
        else:
            text = comparison_text(result)
        self.comparison.update(Text(text))

    def review(self, selection: Selection) -> None:
        purpose = ""
        if selection.profiles:
            operation = "prepare"
            purpose = "verify_image" if selection.installation else "build_verify"
            first = selection.profiles[0]
            target = Target(self.snapshot.store, first.id, str(first.revision))
        else:
            operation = "runtimes.build"
            target = Target(
                self.snapshot.store, selection.release.id, selection.release.runtime.bundle
            )
        open_review(
            self,
            ReviewScreen(
                self.reads,
                self.commands,
                target,
                self.offline,
                partial(self.workspace.preview, selection, self.commands.operations, self.snapshot),
                operation=operation,
                purpose=purpose,
                guard=partial(self.workspace.guard, selection),
                subject=subject(selection),
            ),
        )
