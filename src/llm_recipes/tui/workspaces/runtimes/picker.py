"""Select an exact runtime release without admitting work."""

from collections import Counter
from collections.abc import Callable
from dataclasses import replace
from functools import partial
from typing import Self

from rich.text import Text
from textual.app import ComposeResult
from textual.containers import Horizontal, Vertical
from textual.widgets import Input, OptionList, Static
from textual.widgets.option_list import Option

from llm_recipes.application.contracts import Job, Snapshot, Workspace
from llm_recipes.application.runtimes.acquisition import Strategy
from llm_recipes.application.runtimes.workspace import Release, RuntimeWorkspace, Selection
from llm_recipes.domain.contracts import Problem, Reason, Review
from llm_recipes.tui.components.bar import PointerButton
from llm_recipes.tui.components.inventory import Target, plain
from llm_recipes.tui.components.picker import ResourcePicker
from llm_recipes.tui.navigation.dialogs import MenuOptions
from llm_recipes.tui.observations.reads import Reads, explain
from llm_recipes.tui.reviews.presentation import build_readiness
from llm_recipes.tui.reviews.view import ReviewScreen
from llm_recipes.tui.workspaces.jobs.commands import JobCommands

from .presentation import row


def build_review(
    reads: Reads,
    commands: JobCommands,
    workspace: RuntimeWorkspace,
    snapshot: Snapshot,
    selection: Selection,
) -> ReviewScreen:
    release = selection.release

    def installation(review: Review, job: Job | None) -> str:
        if job:
            item = workspace.completed_installation(job)
        else:
            item = workspace.reused_installation(review)
        return plain(
            f"{release.runtime.family} {release.runtime.release}\n"
            f"Daemon: {item.daemon}\nInstallation: {item.id}\nImage: {item.image}"
        )

    return ReviewScreen(
        reads,
        commands,
        Target(snapshot.store, release.id, release.runtime.bundle),
        snapshot.offline,
        partial(workspace.preview, selection, commands.operations, snapshot),
        operation="runtimes.build",
        subject=plain(
            f"{release.runtime.family} / {release.runtime.release} / "
            f"{release.runtime.platform} / {release.runtime.architecture}"
        ),
        build_platform=release.runtime.platform,
        guard=partial(workspace.guard, selection),
        installation=installation,
    )


class ReleaseConfirmation(PointerButton):
    def __init__(self, label: str, choices: OptionList) -> None:
        super().__init__(label, id="picker-choose")
        self.choices = choices

    def press(self) -> Self:
        # Queue the highlighted option, not a button event that could resolve to a new row.
        if not self.disabled and self.display:
            self.choices.action_select()
        return self


class ReleasePicker(ResourcePicker):
    DEFAULT_CSS = """
    ReleasePicker #release-body { height: 1fr; }
    ReleasePicker #release-preview { height: auto; padding: 0 1; background: $panel; }
    ReleasePicker #release-preview-title { height: 1; color: $secondary; text-style: bold; }
    ReleasePicker #release-readiness { height: auto; max-height: 5; }
    ReleasePicker #release-facts { height: auto; }
    ReleasePicker #release-body.-wide { layout: horizontal; }
    ReleasePicker #release-body.-wide OptionList { width: 1fr; }
    ReleasePicker #release-body.-wide #release-preview { width: 1fr; margin-left: 1; }
    ReleasePicker #picker-choose {
        background: $accent; color: $launcher-on-primary; text-style: underline;
    }
    ReleasePicker #picker-choose:focus { background: $primary; color: $launcher-on-focus; }
    ReleasePicker #picker-choose:disabled { background: $panel; color: $launcher-muted; }
    """

    def __init__(
        self,
        reads: Reads,
        commands: JobCommands,
        workspace: RuntimeWorkspace,
        snapshot: Snapshot,
        *,
        build: Callable[[Release], ReviewScreen] | None = None,
        family: str | None = None,
        selected: Target | None = None,
        for_profile: bool = False,
    ) -> None:
        super().__init__(replace(snapshot, scope=Workspace.RUNTIMES, rows=()))
        self.release_options = MenuOptions()
        self.choices = self.release_options
        self.reads = reads
        self.commands = commands
        self.workspace = workspace
        self.snapshot = snapshot
        self.build = build
        self.family = family
        self.selected = selected
        self.for_profile = for_profile
        self.pending = False
        self.restore_confirmation = False
        self.releases: tuple[Release, ...] = ()
        self.matches: tuple[Release, ...] = ()
        self.field = Input(placeholder="Filter releases", compact=True, id="release-filter")
        self.readiness_target: Target | None = None
        self.readiness = Static(id="release-readiness")
        self.release_facts = Static(id="release-facts")
        preview_title = Static("Release and availability", id="release-preview-title")
        preview = Vertical(preview_title, self.readiness, self.release_facts, id="release-preview")
        self.content = Vertical(self.choices, preview, id="release-body")
        self.status = Static("Reading runtime releases…", classes="status")
        self.confirm = ReleaseConfirmation("Review build" if build else "Choose", self.choices)
        self.confirm.disabled = True

    def compose(self) -> ComposeResult:
        with Vertical(classes="dialog"):
            yield Static(self.heading, classes="title")
            yield self.field
            yield self.content
            yield self.status
            with Horizontal(classes="draft-actions"):
                yield PointerButton("Back", id="picker-back")
                yield self.confirm

    def on_mount(self) -> None:
        super().on_mount()
        self.reload()

    def on_resize(self) -> None:
        self.content.set_class(self.app.size.width >= 120, "-wide")

    def on_screen_suspend(self) -> None:
        self.release_options.pointer_press.cancel()
        for button in self.query(PointerButton):
            button.pointer_press.cancel()

    def begin_read(self) -> None:
        self.pending = True
        if self.focused is self.confirm:
            self.restore_confirmation = True
            self.set_focus(self.choices)
        self.confirm.disabled = True

    def finish_read(self) -> None:
        if self.restore_confirmation and self.focused is self.choices and not self.confirm.disabled:
            self.set_focus(self.confirm)
        self.restore_confirmation = False

    def reload(self) -> None:
        self.begin_read()
        self.readiness_target = None
        self.readiness.update(Text("Reading runtime releases…"))

        def query() -> tuple[Release, ...]:
            if (
                self.snapshot.problem
                or not self.snapshot.fresh
                or self.snapshot.store != self.workspace.materials.models.store
            ):
                raise Problem(Reason.CHANGED, "Store unavailable. Return and refresh.")
            return self.workspace.releases(self.family)

        self.reads.start(query, self.show)

    def show(self, result: tuple[Release, ...] | Problem) -> None:
        if self.app.screen is not self:
            return
        self.pending = False
        if isinstance(result, Problem):
            self.releases = ()
            self.refresh_choices()
            self.status.update(explain(result))
            self.finish_read()
            return
        scroll = self.choices.scroll_y
        self.releases = result
        self.refresh_choices()
        self.choices.scroll_to(y=scroll, animate=False)
        self.finish_read()

    def target(self, release: Release) -> Target:
        return Target(self.snapshot.store, release.id, release.runtime.bundle)

    def release_search_text(self, release: Release) -> str:
        runtime = release.runtime
        return f"{runtime.family} {runtime.release} {runtime.bundle}".casefold()

    def refresh_choices(self, *, filtering: bool = False) -> None:
        term = self.field.value.strip().casefold()
        self.matches = tuple(
            release for release in self.releases if term in self.release_search_text(release)
        )
        self.targets = [self.target(release) for release in self.matches]
        self.release_options.pointer_press.cancel()
        self.confirm.pointer_press.cancel()
        self.choices.clear_options()
        versions = Counter(
            (release.runtime.family, release.runtime.release) for release in self.releases
        )
        for release in self.matches:
            runtime = release.runtime
            label = plain(f"{runtime.family} {runtime.release} / {release.state}")
            if versions[runtime.family, runtime.release] > 1:
                label += "\n" + plain(runtime.bundle)
            self.choices.add_option(Option(Text(label)))
        if not self.matches:
            self.choices.add_option(Option(Text("No matching releases"), disabled=True))
        self.choices.highlighted = next(
            (
                index
                for index, release in enumerate(self.matches)
                if self.target(release) == self.selected
                or (
                    self.selected and not self.selected.revision and release.id == self.selected.key
                )
            ),
            0 if self.matches and (filtering or self.selected is None) else None,
        )
        self.present_choice()

    def on_input_changed(self, event: Input.Changed) -> None:
        if event.input is self.field:
            self.refresh_choices(filtering=True)

    def on_option_list_option_highlighted(self, event: OptionList.OptionHighlighted) -> None:
        if (
            event.option_list is self.choices
            and event.option_index == self.choices.highlighted
            and 0 <= event.option_index < len(self.matches)
            and self.choices.get_option_at_index(event.option_index) is event.option
        ):
            self.selected = self.target(self.matches[event.option_index])
            self.present_choice()

    def present_choice(self) -> None:
        index = self.choices.highlighted
        release = self.matches[index] if index is not None and index < len(self.matches) else None
        use = self.for_profile and release is not None and release.registered
        self.confirm.disabled = self.pending or release is None
        self.confirm.label = "Use release" if use else "Review build" if self.build else "Choose"
        if release:
            message = "No model required. Choosing a release does not build it."
        else:
            message = (
                "Select a listed release." if self.selected is None else "Selection unavailable."
            )
        self.status.update(message)
        self.release_facts.update(Text(row(release).summary if release else ""))
        if not self.pending:
            self.read_readiness(release)

    def read_readiness(self, release: Release | None) -> None:
        target = self.target(release) if release else None
        if not self.active or (target is not None and target == self.readiness_target):
            return
        self.readiness_target = target
        if not release:
            self.readiness.update(Text(""))
            return
        self.readiness.update(Text("Checking build readiness…"))
        selection = Selection(release, Strategy.BUILD)

        def show(result: Review | Problem) -> None:
            if self.active and self.readiness_target == target:
                text = (
                    f"Build readiness unavailable: {explain(result)}"
                    if isinstance(result, Problem)
                    else build_readiness(result)
                )
                self.readiness.update(Text(text))

        self.reads.start(
            partial(self.workspace.preview, selection, self.commands.operations, self.snapshot),
            show,
        )

    def choose(self, index: int | None) -> None:
        if not self.active or self.pending or index is None or not 0 <= index < len(self.matches):
            return
        release = self.matches[index]
        self.selected = self.target(release)
        if self.build and not (self.for_profile and release.registered):
            self.app.push_screen(
                self.build(release),
                partial(self.return_from_review, confirmation=self.focused is self.confirm),
            )
        elif self.for_profile:
            self.use_release(release)
        else:
            self.dismiss(self.selected)

    def use_release(self, release: Release) -> None:
        target = self.target(release)
        self.begin_read()
        self.readiness_target = None

        def query() -> Target:
            observed = self.workspace.release(release.id)
            if not observed.registered or self.target(observed) != target:
                raise Problem(Reason.CHANGED, "Selected release is no longer available")
            return target

        def apply(result: Target | Problem) -> None:
            if self.app.screen is not self:
                return
            self.pending = False
            self.present_choice()
            self.finish_read()
            if isinstance(result, Problem):
                self.status.update(explain(result))
            elif self.active and self.selected == target:
                self.dismiss(result)

        self.reads.start(query, apply)

    def return_from_review(self, _result: object, *, confirmation: bool) -> None:
        if self.app.screen is self:
            self.restore_confirmation = confirmation
            self.reload()


def build_picker(
    reads: Reads,
    commands: JobCommands,
    workspace: RuntimeWorkspace,
    snapshot: Snapshot,
    *,
    family: str | None = None,
    selected: Target | None = None,
    for_profile: bool = False,
) -> ReleasePicker:
    return ReleasePicker(
        reads,
        commands,
        workspace,
        snapshot,
        build=lambda release: build_review(
            reads, commands, workspace, snapshot, Selection(release, Strategy.BUILD)
        ),
        family=family,
        selected=selected,
        for_profile=for_profile,
    )
