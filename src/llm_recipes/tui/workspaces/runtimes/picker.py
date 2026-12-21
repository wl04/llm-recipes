"""Select an exact runtime release without admitting work."""

from collections import Counter
from collections.abc import Callable
from dataclasses import replace
from functools import partial
from typing import Self

from rich.console import Group
from rich.table import Table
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
from llm_recipes.tui.components.frame import ScreenHeading, WorkspaceStrip, frame_margin, roomy_rows
from llm_recipes.tui.components.inventory import Target, plain, runtime_family_label
from llm_recipes.tui.components.picker import ResourcePicker
from llm_recipes.tui.navigation.dialogs import MenuOptions
from llm_recipes.tui.observations.reads import Reads, explain
from llm_recipes.tui.reviews.presentation import BuildReadiness, build_readiness
from llm_recipes.tui.reviews.view import ReviewScreen
from llm_recipes.tui.workspaces.jobs.commands import JobCommands


def build_review(
    reads: Reads,
    commands: JobCommands,
    workspace: RuntimeWorkspace,
    snapshot: Snapshot,
    selection: Selection,
) -> ReviewScreen:
    release = selection.release
    runtime = release.runtime
    family = runtime_family_label(runtime.family)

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
        subject=plain(f"{family}  {runtime.release}"),
        build_platform=runtime.platform,
        build_architecture=runtime.architecture,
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
    ReleasePicker ScreenHeading { margin-top: 1; }
    ReleasePicker #release-body { height: 1fr; margin-top: 1; }
    ReleasePicker #release-list, ReleasePicker #release-preview { background: $panel; }
    ReleasePicker #release-list { height: 7; padding-top: 1; margin-bottom: 1; }
    ReleasePicker #release-search { height: 1; padding: 0 2; margin-bottom: 1; }
    ReleasePicker #release-search Static { width: auto; margin-right: 1; }
    ReleasePicker #release-search Static.-list-focus { text-style: bold reverse; }
    ReleasePicker #release-search Static, ReleasePicker #release-preview-title {
        height: 1; color: $secondary; text-style: bold;
    }
    ReleasePicker #release-filter { width: 1fr; height: 1; border: none; background: $panel; }
    ReleasePicker #release-filter:focus { background: $primary; color: $launcher-on-focus; }
    ReleasePicker OptionList, ReleasePicker OptionList:focus {
        height: 1fr; border: none; padding: 0; background: $panel; background-tint: transparent;
    }
    ReleasePicker #release-list OptionList > .option-list--option { padding: 0 2; }
    ReleasePicker #release-list OptionList > .option-list--separator { color: $panel; }
    ReleasePicker #release-preview { height: 9; padding: 1 2 0 2; }
    ReleasePicker #release-preview-title { margin-bottom: 1; }
    ReleasePicker #release-readiness { height: auto; max-height: 6; }
    ReleasePicker #release-body.-wide { layout: horizontal; }
    ReleasePicker #release-body.-wide #release-list { width: 1fr; height: 9; margin: 0 3 0 0; }
    ReleasePicker #release-body.-wide #release-preview { width: 1fr; }
    ReleasePicker #release-actions { height: 1; background: $launcher-bar; }
    ReleasePicker #release-actions Button { width: auto; min-width: 0; height: 1; border: none; }
    /* Place the primary action first visually without changing Back-first Tab order. */
    ReleasePicker #picker-back {
        text-style: none; width: 10; offset-x: 22; background: $launcher-bar;
    }
    ReleasePicker:nocolor #picker-back:focus, ReleasePicker:nocolor #release-filter:focus {
        text-style: bold reverse;
    }
    ReleasePicker #picker-back:focus { background: $primary; color: $launcher-on-focus; }
    ReleasePicker #picker-choose {
        offset-x: -10;
        background: $accent; color: $launcher-on-primary; text-style: bold;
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
        self.filter_before_reload: str | None = None
        self.restore_confirmation = False
        self.releases: tuple[Release, ...] = ()
        self.matches: tuple[Release, ...] = ()
        self.field = Input(placeholder="Filter releases", compact=True, id="release-filter")
        self.spaced_options = False
        self.readiness_target: Target | None = None
        self.readiness_plan: BuildReadiness | None = None
        self.readiness = Static(id="release-readiness")
        self.banner = ScreenHeading()
        self.banner.show_target("Packaged runtimes", "Reading…")
        self.preview_title = Static("Release and availability", id="release-preview-title")
        self.list_caption = Static("Releases   Filter:")
        search = Horizontal(self.list_caption, self.field, id="release-search")
        releases = Vertical(search, self.choices, id="release-list")
        preview = Vertical(self.preview_title, self.readiness, id="release-preview")
        self.content = Vertical(releases, preview, id="release-body")
        self.actions = Horizontal(id="release-actions")
        self.back_button = PointerButton("Esc Back", id="picker-back")
        self.back_button.highlight_key = True
        self.status = Static("Reading runtime releases…", classes="status")
        self.confirm = ReleaseConfirmation("Review build" if build else "Choose", self.choices)
        self.confirm.disabled = True

    def compose(self) -> ComposeResult:
        columns = self.app.size.width
        self.align_frame(columns)
        strip = WorkspaceStrip("Runtimes")
        strip.styles.padding = (0, frame_margin(columns))
        yield strip
        yield self.banner
        yield self.content
        yield self.status
        with self.actions:
            yield self.back_button
            yield self.confirm

    def on_descendant_focus(self) -> None:
        self.update_action()

    @property
    def highlighted_release(self) -> Release | None:
        index = self.choices.highlighted
        return self.matches[index] if index is not None and 0 <= index < len(self.matches) else None

    def update_action(self) -> None:
        release = self.highlighted_release
        self.list_caption.set_class(self.focused is self.choices and release is None, "-list-focus")
        use = self.for_profile and release is not None and release.registered
        label = "Use release" if use else "Review build" if self.build else "Choose"
        can_enter = not self.confirm.disabled and self.focused in (self.choices, self.confirm)
        prefix = "Enter " if can_enter else ""
        self.confirm.label = prefix + label

    def on_mount(self) -> None:
        super().on_mount()
        self.reload()

    def align_frame(self, columns: int) -> None:
        margin = frame_margin(columns)
        wide = columns >= 120
        self.content.set_class(wide, "-wide")
        top = 2 if wide else 1
        self.content.styles.margin = (top, margin + int(wide), 0, margin)
        self.banner.align_below_strip(columns)
        self.actions.styles.padding = (0, margin)
        self.status.styles.padding = (0, margin + 1)

    def on_resize(self) -> None:
        self.align_frame(self.app.size.width)
        with self.choices.prevent(OptionList.OptionHighlighted):
            self.render_options(resizing=True)
        if self.readiness_plan is not None:
            self.readiness.update(self.readiness_rows(self.readiness_plan))

    def on_screen_suspend(self) -> None:
        self.release_options.pointer_press.cancel()
        for button in self.query(PointerButton):
            button.pointer_press.cancel()

    def begin_read(self) -> None:
        self.pending = True
        self.readiness_target = None
        self.readiness_plan = None
        self.preview_title.update("Release and availability")
        self.readiness.update("Checking runtime releases…")
        if self.focused is self.confirm:
            self.restore_confirmation = True
            self.set_focus(self.choices)
        self.confirm.disabled = True
        self.update_action()

    def finish_read(self) -> None:
        if self.restore_confirmation and self.focused is self.choices and not self.confirm.disabled:
            self.set_focus(self.confirm)
        self.restore_confirmation = False

    def reload(self) -> None:
        self.filter_before_reload = self.field.value
        self.status.update("Reading runtime releases…")
        self.begin_read()
        self.banner.show_target("Packaged runtimes", "Reading…")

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
        filtering = self.field.value != self.filter_before_reload
        self.filter_before_reload = None
        if isinstance(result, Problem):
            self.releases = ()
            self.refresh_choices()
            self.status.update(explain(result))
            self.finish_read()
            return
        scroll = self.choices.scroll_y
        self.releases = result
        self.refresh_choices(filtering=filtering)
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
        count = len(self.matches)
        badge = "1 match" if count == 1 else f"{count} matches"
        self.banner.show_target("Packaged runtimes", badge)
        self.targets = [self.target(release) for release in self.matches]
        self.render_options()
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

    @staticmethod
    def release_line(release: Release) -> Text:
        runtime = release.runtime
        family = runtime_family_label(runtime.family)
        return Text(plain(f"{family}  {runtime.release}"))

    def render_options(self, *, resizing: bool = False) -> None:
        versions = Counter(
            (release.runtime.family, release.runtime.release) for release in self.releases
        )
        # The release list has six lines below the filter. Duplicate versions include a digest.
        spaced = (
            roomy_rows(self.app.size)
            and 1 < len(self.matches) <= 3
            and len(versions) == len(self.releases)
            and all(self.release_line(r).cell_len + 1 + len(r.state) <= 50 for r in self.matches)
        )
        if resizing and spaced == self.spaced_options:
            return
        self.spaced_options = spaced
        highlighted = self.choices.highlighted
        self.release_options.pointer_press.cancel()
        self.confirm.pointer_press.cancel()
        self.choices.clear_options()
        for index, release in enumerate(self.matches):
            if spaced and index:
                self.choices.add_option(None)
            runtime = release.runtime
            line = Table.grid(expand=True, padding=(0, 1))
            line.add_column(ratio=1)
            line.add_column(justify="right", no_wrap=True)
            line.add_row(self.release_line(release), Text(release.state))
            duplicate = versions[runtime.family, runtime.release] > 1
            prompt = Group(line, Text(plain(runtime.bundle))) if duplicate else line
            self.choices.add_option(Option(prompt))
        if not self.matches:
            self.choices.add_option(Option(Text("No matching releases"), disabled=True))
        if resizing:
            self.choices.highlighted = highlighted

    def on_input_changed(self, event: Input.Changed) -> None:
        if event.input is self.field and self.filter_before_reload is None:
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
        release = self.highlighted_release
        self.confirm.disabled = self.pending or release is None
        self.update_action()
        if release:
            count = len(release.profiles)
            usage = f"Profiles: {count}" if count else "No profiles use this release."
            message = f"No model required. {usage}"
        else:
            message = (
                "Select a listed release." if self.selected is None else "Selection unavailable."
            )
        self.status.update(message)
        if not self.pending:
            self.read_readiness(release)

    def readiness_rows(self, plan: BuildReadiness) -> Text:
        theme = self.app.current_theme
        muted = self.app.get_theme_variable_defaults()["launcher-muted"]
        verified = plan.inputs.startswith("Verified ")
        blocked = plan.state == "Blocked"
        # The narrowest side-by-side panel has 50 content cells, including the label.
        compact = not roomy_rows(self.app.size) or blocked or len(plan.daemon) > 35
        gap = "\n" if compact else "\n\n"
        rows = Text()
        rows.append(f"{'Docker':15}", muted)
        rows.append(plan.daemon + gap)
        rows.append(f"{'Inputs':15}", muted)
        rows.append(plan.inputs, f"bold {theme.success}" if verified else "")
        rows.append(gap)
        if blocked:
            rows.append(f"Blocked: {plan.status}", f"bold {theme.warning}")
        else:
            rows.append(f"{plan.state:15}", muted)
            rows.append(plan.status)
        return rows

    def read_readiness(self, release: Release | None) -> None:
        target = self.target(release) if release else None
        if not self.active or (target is not None and target == self.readiness_target):
            return
        self.readiness_target = target
        self.readiness_plan = None
        self.preview_title.update("Release and availability")
        if not release:
            self.readiness.update(Text(""))
            return
        self.readiness.update(Text("Checking build readiness…"))
        selection = Selection(release, Strategy.BUILD)

        def show(result: Review | Problem) -> None:
            if self.active and self.readiness_target == target:
                if isinstance(result, Problem):
                    self.readiness.update(Text(f"Build readiness unavailable: {explain(result)}"))
                    return
                plan = build_readiness(result)
                self.readiness_plan = plan
                self.preview_title.update(plan.strategy)
                self.readiness.update(self.readiness_rows(plan))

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
                message = explain(result)
                if current := self.highlighted_release:
                    message += f"   Profiles: {len(current.profiles)}"
                self.status.update(Text(message))
            elif (
                self.active
                and self.selected == target
                and (current := self.highlighted_release) is not None
                and self.target(current) == target
                and self.field.value.strip().casefold() in self.release_search_text(current)
            ):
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
