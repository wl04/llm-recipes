"""Choose, approve and follow a model-free build on one surface."""

import asyncio
import time
from collections.abc import Callable
from dataclasses import dataclass, field, replace
from functools import partial
from typing import ClassVar

from rich.text import Text
from textual.app import ComposeResult
from textual.binding import Binding, BindingType
from textual.containers import Vertical, VerticalScroll
from textual.events import Click
from textual.widgets import Input, OptionList, Static, Tab, Tabs
from textual.widgets.option_list import Option

from llm_recipes.application.contracts import Job, JobState, Receipt, Snapshot, Workspace
from llm_recipes.application.jobs import can_run_docker_job_here, worker_access_refused
from llm_recipes.application.runtimes.acquisition import Strategy
from llm_recipes.application.runtimes.workspace import Release, RuntimeWorkspace, Selection
from llm_recipes.domain.contracts import Problem, Reason, Review
from llm_recipes.tui.components.frame import WorkspaceStrip, frame_margin
from llm_recipes.tui.components.inventory import Target, plain, runtime_family_label
from llm_recipes.tui.diagnostics.view import Diagnostics
from llm_recipes.tui.navigation.controls import ControlsOrigin
from llm_recipes.tui.navigation.dialogs import MenuOptions, Result
from llm_recipes.tui.navigation.registry import Action, lookup
from llm_recipes.tui.observations.reads import Reads, explain
from llm_recipes.tui.reviews.launch import StartPanels
from llm_recipes.tui.reviews.presentation import DecisionPanels, size
from llm_recipes.tui.reviews.submission import Submission
from llm_recipes.tui.reviews.view import Preview, ReviewScreen
from llm_recipes.tui.workspaces.jobs.commands import JobCommands
from llm_recipes.tui.workspaces.jobs.presentation import elapsed_clock, job_status, job_text
from llm_recipes.tui.workspaces.runtimes.bundle import RegisterBundle
from llm_recipes.tui.workspaces.runtimes.panels import release_row, requirements
from llm_recipes.tui.workspaces.runtimes.picker import installation_details
from llm_recipes.tui.workspaces.runtimes.versions import Versions


@dataclass
class BuildState:
    """Keep release identity and acknowledged jobs across workspace switches."""

    selection: Target | None = None
    receipts: dict[Target, Receipt] = field(default_factory=dict)
    filter_text: str = ""
    statuses: dict[Target, str] = field(default_factory=dict)


@dataclass(frozen=True, slots=True, kw_only=True)
class RuntimeChoice(Result):
    target: Target


class RuntimeBuild(ReviewScreen):
    """Share build admission and progress between Runtimes and profile setup."""

    AUTO_FOCUS = "#build-releases"
    BINDINGS: ClassVar[list[BindingType]] = [
        Binding("enter", "build_selected", show=False, priority=True),
        Binding("left", "switch_tab(-1)", show=False),
        Binding("right", "switch_tab(1)", show=False),
    ]
    DEFAULT_CSS = """
    RuntimeBuild .build-form { background: $background; }
    RuntimeBuild Tabs { dock: top; }
    RuntimeBuild Tab { padding: 0 1; }
    RuntimeBuild .build-column { width: 100%; height: 1fr; padding: 1 2; }
    RuntimeBuild ScreenHeading { margin-bottom: 1; }
    RuntimeBuild #release-list { background: $panel; padding: 1 2; height: 1fr; }
    RuntimeBuild #release-columns { height: 1; color: $launcher-muted; margin-bottom: 1; }
    RuntimeBuild #build-content {
        width: 100%; height: auto; max-height: 55%; background: $panel; padding: 1 2;
    }
    RuntimeBuild #build-content.-details { height: 1fr; max-height: 100%; }
    RuntimeBuild #build-filter { height: 1; }
    RuntimeBuild .-split #build-filter { margin-bottom: 1; }
    RuntimeBuild #build-releases { padding: 0; border: none; height: 1fr; background: $panel; }
    RuntimeBuild #build-releases:focus { border: none; }
    RuntimeBuild #build-releases > .option-list--option { padding: 0; }
    RuntimeBuild #build-releases > .option-list--option-highlighted { text-style: bold; }
    RuntimeBuild #build-subject { height: auto; margin: 1 0; text-style: bold; color: $secondary; }
    RuntimeBuild #review-summary, RuntimeBuild #review-details { height: auto; margin: 0; }
    RuntimeBuild .build-column.-split {
        layout: grid; grid-size: 2 3; grid-columns: 1fr 1fr; grid-rows: 2 auto 1fr;
        grid-gutter: 0 3;
    }
    RuntimeBuild .-split ScreenHeading { column-span: 2; }
    RuntimeBuild .-split #release-list { row-span: 2; height: 100%; }
    RuntimeBuild .-split #build-subject { background: $panel; margin: 0; padding: 1 2 0 2; }
    RuntimeBuild .-split #build-content { height: 100%; max-height: 100%; }
    """

    def __init__(
        self,
        reads: Reads,
        commands: JobCommands,
        workspace: RuntimeWorkspace,
        snapshot: Snapshot,
        state: BuildState,
        *,
        for_profile: bool = False,
    ) -> None:
        self.for_profile = for_profile
        self.workspace = workspace
        self.snapshot = snapshot
        self.state = state
        self.releases: tuple[Release, ...] = ()
        self.matches: tuple[Release, ...] = ()
        self.selected: Target | None = None
        self.filter_text = state.filter_text
        self.loading_releases = False
        self.painted: Submission | None = None
        self.needs_access = False
        self.approved: Receipt | None = None
        super().__init__(
            reads,
            commands,
            Target(snapshot.store, "", ""),
            snapshot.offline,
            self.preview_release,
            operation="runtimes.build",
        )
        self.tabs = (
            WorkspaceStrip("Runtimes")
            if for_profile
            else Tabs(
                *(Tab(scope.title(), id=scope.value) for scope in Workspace), active="runtimes"
            )
        )
        self.column = Vertical(classes="build-column")
        self.field = Input(
            self.filter_text, placeholder="Filter releases", id="build-filter", compact=True
        )
        self.field.display = bool(self.filter_text)
        self.choices = MenuOptions()
        self.choices.id = "build-releases"
        self.selected_label = Static(id="build-subject")
        self.list_panel = Vertical(
            self.field,
            Static(release_row("Runtime", "Version", "Status"), id="release-columns"),
            self.choices,
            id="release-list",
        )
        self.viewport = VerticalScroll(
            self.body,
            self.evidence,
            id="build-content",
        )
        self.bar.add_class("-frame")

    def on_mount(self) -> None:
        self.watch(self.viewport, "virtual_size", self.schedule_measurement, init=False)

    def compose(self) -> ComposeResult:
        with Vertical(classes="build-form"):
            yield self.tabs
            with self.column:
                yield self.build_heading
                yield self.list_panel
                yield self.selected_label
                yield self.viewport
            yield self.bar

    def on_resize(self) -> None:
        margin = frame_margin(self.size.width)
        self.tabs.styles.padding = (0, margin)
        self.column.styles.padding = (1, margin)
        self.reflow_panes()
        self.schedule_measurement()

    def reflow_panes(self) -> None:
        self.column.set_class(self.size.width >= 120 and self.list_panel.display, "-split")

    def on_click(self, event: Click) -> None:
        if isinstance(event.widget, Tab) and event.widget.id == "runtimes":
            self.set_focus(self.choices)

    def on_tabs_tab_activated(self, event: Tabs.TabActivated) -> None:
        if event.tab.id and event.tab.id != "runtimes" and self.active:
            self.leave(Workspace(event.tab.id))

    def action_switch_tab(self, direction: int) -> None:
        if self.active and not self.for_profile and not isinstance(self.focused, Input):
            self.leave(Workspace.MODELS if direction < 0 else Workspace.INSTANCES)

    def leave(self, scope: Workspace) -> None:
        self.invalidate()
        self.reads.stop()
        if self.receipt:
            self.finish_receipt()
        self.dismiss(Result(lookup(f"shell.{scope}")))

    @property
    def highlighted_release(self) -> Release | None:
        index = self.choices.highlighted
        return self.matches[index] if index is not None and 0 <= index < len(self.matches) else None

    def target(self, release: Release) -> Target:
        return Target(self.snapshot.store, release.id, release.runtime.bundle)

    def preview_release(self) -> Review:
        raise Problem(Reason.CHANGED, "Choose a release first")

    def invalidate(self) -> None:
        self.painted = None
        self.bar.cancel_pointer_presses()
        self.choices.pointer_press.cancel()

    def reload(self, *, manual: bool = False) -> None:
        if not self.active or self.pending:
            return
        self.invalidate()
        finished = (self.progress and self.progress.state.terminal) or (
            self.receipt and self.receipt.history_cleared
        )
        if manual and finished and self.selected:
            self.finish_receipt()
            self.state.receipts.pop(self.selected, None)
            self.state.statuses.pop(self.selected, None)
            self.receipt = self.progress = None
            self.progress_details = False
            self.submission = self.saved_attempt = None
        if self.receipt or self.intent in self.commands.unanswered or self.saved_attempt:
            super().reload(manual=manual)
            return
        if self.focused and (
            self.focused.id in ("review-build", "review-prepare_build")
            or self.focused is self.viewport
        ):
            self.set_focus(self.choices, scroll_visible=False)
        if self.choices.disabled:
            self.choices.disabled = False
            self.set_focus(self.choices, scroll_visible=False)
        self.loading_releases = True
        self.reset_decision_view()
        self.present("Reading runtime releases…", "Checking availability")

        def query() -> tuple[Release, ...]:
            if (
                self.snapshot.problem
                or not self.snapshot.fresh
                or self.snapshot.store != self.workspace.materials.models.store
            ):
                raise Problem(Reason.CHANGED, "Store unavailable. Return and refresh.")
            return self.workspace.releases(None)

        self.reads.start(query, self.show_releases, manual=manual)

    def show_releases(self, result: tuple[Release, ...] | Problem) -> None:
        if not self.active:
            return
        self.loading_releases = False
        if isinstance(result, Problem):
            self.releases = self.matches = ()
            self.choices.clear_options()
            self.receive(result)
            return
        self.releases = result
        self.state.statuses.clear()
        self.filter_releases()

    def release_label(self, release: Release) -> str:
        runtime = release.runtime
        name = f"{runtime_family_label(runtime.family)}  {runtime.release}"
        duplicates = [
            item.runtime.bundle
            for item in self.releases
            if (item.runtime.family, item.runtime.release) == (runtime.family, runtime.release)
            and item.runtime.bundle != runtime.bundle
        ]
        if duplicates:
            length = 8
            while any(other.startswith(runtime.bundle[:length]) for other in duplicates):
                length += 8
            name += f"  ·  {runtime.bundle[:length]}"
        return plain(name)

    @staticmethod
    def search_text(item: Release) -> str:
        runtime = item.runtime
        return f"{runtime.family} {runtime.release} {runtime.bundle}".casefold()

    def filter_releases(self) -> None:
        self.invalidate()
        filtering = self.filter_text != self.field.value
        self.filter_text = self.field.value
        self.state.filter_text = self.filter_text
        term = self.filter_text.strip().casefold()
        self.matches = tuple(item for item in self.releases if term in self.search_text(item))
        self.choices.clear_options()
        for release in self.matches:
            status = self.state.statuses.get(self.target(release), release.state)
            self.choices.add_option(Option(self.row(release, status)))
        selected = self.state.selection
        self.choices.highlighted = next(
            (
                i
                for i, release in enumerate(self.matches)
                if self.target(release) == selected
                or (
                    self.for_profile
                    and selected
                    and not selected.revision
                    and release.id == selected.key
                )
            ),
            0 if self.matches and (filtering or selected is None) else None,
        )
        self.choose_release()

    def row(self, release: Release, status: str) -> Text:
        family = runtime_family_label(release.runtime.family)
        version = self.release_label(release).removeprefix(family).strip()
        return release_row(family, version, plain(status))

    def choose_release(self) -> None:
        self.invalidate()
        self.reads.stop()
        release = self.highlighted_release
        self.needs_access = False
        if self.receipt:
            self.finish_receipt()
            self.saved_attempt = None
        self.receipt = self.progress = None
        self.progress_details = False
        self.reset_decision_view()
        if not release:
            self.subject = ""
            self.selected = None
            self.submission = None
            self.present(
                "No matching releases" if not self.matches else "Choose an exact release",
                "Selection unavailable",
                "warning",
            )
            return
        target = self.target(release)
        if self.selected != target:
            self.selected = target
            self.state.selection = target
            self.intent = self.scope = (target.store, "runtimes.build", target.key)
            self.submission = self.commands.unanswered.get(self.intent)
            self.absent_attempt = self.saved_attempt = None
            self.changes = ""
            self.build_changes = ()
            self.changes_seen = False
        self.subject = self.release_label(release)
        self.build_platform = release.runtime.platform
        self.build_detail = plain(f"{self.build_platform} · {release.runtime.architecture}")
        selection = Selection(release, Strategy.BUILD)
        self.guard = partial(self.workspace.guard, selection)
        self.installation = partial(installation_details, self.workspace, release)
        self.query_result = partial(
            self.workspace.build_preview, selection, self.commands.operations, self.snapshot
        )
        if receipt := self.state.receipts.get(target):
            self.show_receipt(None, receipt)
        elif (
            self.for_profile and release.registered and self.intent not in self.commands.unanswered
        ):
            self.submission = None
            self.present(
                f"Registered runtime. No build required.\nProfiles: {len(release.profiles)}",
                "Use this runtime to return to your profile.",
                actions=("use_runtime",),
            )
        else:
            super().reload()

    def on_option_list_option_highlighted(self, event: OptionList.OptionHighlighted) -> None:
        if (
            self.active
            and self.choices.display
            and not self.choices.disabled
            and self.list_panel.display
            and not self.loading_releases
            and event.option_list is self.choices
            and event.option_index == self.choices.highlighted
            and (release := self.highlighted_release)
            and self.target(release) != self.selected
        ):
            self.choose_release()

    def on_input_changed(self, event: Input.Changed) -> None:
        if (
            self.active
            and self.field.display
            and event.input is self.field
            and not self.loading_releases
        ):
            self.filter_releases()

    def on_input_submitted(self, event: Input.Submitted) -> None:
        if self.active and event.input is self.field and self.choices.display:
            self.set_focus(self.choices)
            self.field.display = bool(self.field.value)

    @property
    def controls_origin(self) -> ControlsOrigin:
        origin = super().controls_origin
        if "build" not in self.context.actions:
            return origin
        return replace(
            origin,
            help_lines=(
                "Enter builds the highlighted release when the list has focus.",
                "In the filter, Enter returns to the list without building.",
            ),
        )

    def check_action(self, action: str, parameters: tuple[object, ...]) -> bool | None:
        if action == "build_selected":
            return self.active and self.focused is self.choices
        return super().check_action(action, parameters)

    def action_build_selected(self) -> None:
        if self.focused is self.choices:
            if "use_runtime" in self.context.actions:
                self.dispatch(lookup("review.use_runtime"))
            else:
                self.dispatch(
                    lookup("review.prepare_build" if self.needs_access else "review.build")
                )

    def use_runtime(self, action: Action) -> None:
        release = self.highlighted_release
        if (
            not self.for_profile
            or not release
            or self.target(release) != self.selected
            or self.field.value != self.filter_text
            or self.bar.layout_result.blocked
        ):
            return
        target = self.target(release)
        self.set_focus(self.choices, scroll_visible=False)
        self.present("Checking the selected runtime…", "Checking registration")

        def query() -> Target:
            observed = self.workspace.release(target.key)
            if not observed.registered or self.target(observed) != target:
                raise Problem(Reason.CHANGED, "Selected release is no longer available")
            return target

        def apply(result: Target | Problem) -> None:
            if (
                not self.active
                or self.selected != target
                or self.highlighted_release != release
                or self.field.value != self.filter_text
            ):
                return
            if isinstance(result, Problem):
                self.present(explain(result), "Refresh to check available runtimes.", "warning")
                return
            if self.receipt:
                self.finish_receipt()
            self.dismiss(RuntimeChoice(action, target=result))

        self.reads.start(query, apply)

    def receive(self, result: Preview | Problem) -> None:
        if not self.active:
            return
        self.needs_access = False
        if isinstance(result, Problem) and result.reason == Reason.INTERACTIVE:
            self.needs_access = self.reads.authenticate is not None
            self.present(
                "Docker needs permission to inspect this release.",
                "Review build opens the system password prompt. No build will start."
                if self.needs_access
                else "Open the launcher in a foreground terminal to continue.",
                "warning",
                actions=("prepare_build",) if self.needs_access else (),
            )
            return
        super().receive(result)

    def decision_content(
        self,
        review: Review,
        panels: DecisionPanels | StartPanels,
        _caption: str,
        _hint: str,
        notices: list[str],
        /,
    ) -> Text:
        if not isinstance(panels, DecisionPanels):
            raise ValueError("Expected a runtime decision")
        return requirements(
            review,
            panels,
            notices,
            self.app.get_theme_variable_defaults()["launcher-muted"],
            self.app.current_theme.success or "default",
        )

    def present_bar(self) -> None:
        self.invalidate()
        release = self.highlighted_release
        details = self.details_return is not None or self.progress_details
        self.viewport.set_class(details, "-details")
        self.list_panel.display = not details
        self.reflow_panes()
        locked = self.receipt is None and (
            self.saved_attempt is not None or self.intent in self.commands.unanswered
        )
        self.choices.disabled = locked
        self.field.disabled = locked
        title = "Details" if details else "Build requirements"
        if self.for_profile and release and release.registered and not details:
            title = "Runtime"
        if self.progress and not details:
            title = job_status(self.progress).partition(" / ")[0]
        self.selected_label.update(Text(f"{title}   {self.subject}"))
        count = len(self.matches)
        self.build_heading.show_target("Runtimes", f"{count} release" + ("s" if count != 1 else ""))
        version = plain(release.runtime.release) if release else ""
        actions = [action for action in self.context.actions if action != "runtime_root"]
        actions.extend(("inline_build", "quit"))
        if not self.for_profile and not details and not self.field.display:
            actions.append("runtime_root")
        if not details and not locked:
            actions.extend(("filter_releases", "install"))
            if not self.for_profile:
                if self.commands.observations:
                    actions.append("diagnostics")
                if release:
                    actions.append("runtime_advanced")
                    if release.installations and "build" in actions:
                        actions.remove("build")
        self.context = replace(
            self.context, build_version=version, actions=tuple(dict.fromkeys(actions))
        )
        message = self.message
        if details:
            message = "Read only. Back returns to Runtimes."
        elif "build" in actions and not self.changes:
            message = f"Ready to build {self.subject}."
        elif release and release.installations and message == "No work submitted":
            message = "Image recorded. Use Advanced runtime actions to rebuild."
        prefix = "Offline / " if self.offline else ""
        self.bar.present(self.context, prefix + message, self.tone)
        self.schedule_measurement()

    def schedule_measurement(self) -> None:
        if self.active and "build" in self.context.actions and self.submission:
            self.call_after_refresh(self.measure_decision, self.submission)

    def decision_visible(self) -> bool:
        release = self.highlighted_release
        return bool(
            self.active
            and self.choices.display
            and self.list_panel.display
            and not self.choices.disabled
            and self.selected_label.region.bottom <= self.viewport.region.y
            and not self.loading_releases
            and release
            and self.target(release) == self.selected
            and self.filter_text == self.field.value
            and not self.decision_overflows()
            and self.viewport.content_region.contains_region(self.body.region)
            and self.body.region.height
            and self.bar.region.y >= self.body.region.bottom
            and self.app.size == self.size
            and not self.bar.layout_result.blocked
        )

    def measure_decision(self, submission: Submission) -> None:
        if (
            not self.active
            or self.submission is not submission
            or "build" not in self.context.actions
        ):
            return
        if self.decision_visible():
            if "build" not in self.bar.context.actions:
                self.present_bar()
            else:
                self.painted = submission
            return
        self.painted = None
        self.bar.present(
            replace(self.context, actions=tuple(a for a in self.context.actions if a != "build")),
            "Enlarge to see the full build.",
            "warning",
        )

    def on_screen_suspend(self) -> None:
        self.invalidate()

    def on_screen_resume(self) -> None:
        if self.is_mounted:
            self.present_bar()

    def approve(self, attempt: Submission) -> None:
        if (
            self.painted is attempt
            and attempt is self.submission
            and "build" in self.context.actions
            and self.decision_visible()
        ):
            super().approve(attempt)

    def toggle_decision_details(self) -> None:
        if self.details_return:
            self.context, _ = self.details_return
            self.details_return = None
            self.evidence.display = False
            self.body.display = True
            if self.changes_seen and self.submission:
                self.show_review(self.build_preview or self.submission.review)
            else:
                self.present_bar()
            self.set_focus(self.choices, scroll_visible=False)
        else:
            self.details_return = self.context, self.viewport.scroll_offset
            self.context = replace(self.context, actions=("expand",), build_details=True)
            self.update_evidence()
            self.body.display = False
            self.evidence.display = True
            self.present_bar()
            self.set_focus(self.viewport)
        self.viewport.scroll_home(animate=False, immediate=True)
        self.refresh_bindings()

    def dispatch(self, item: Action) -> None:
        if not self.active or not item.availability(self.context):
            return
        if item.id == "review.use_runtime":
            self.use_runtime(item)
        elif item.command == "filter_releases":
            self.field.display = True
            self.present_bar()
            self.set_focus(self.field)
        elif item.command == "back" and not (self.details_return or self.progress_details):
            if self.for_profile:
                super().dispatch(item)
            elif self.field.display and not self.field.disabled:
                self.field.display = False
                self.field.value = ""
                self.set_focus(self.choices)
                self.filter_releases()
        elif item.command == "prepare_build":
            release = self.highlighted_release
            if not self.needs_access or not release or self.target(release) != self.selected:
                return
            self.reads.stop()
            error = self.reads.challenge()
            if error:
                self.message, self.tone = error, "failed"
                self.present_bar()
            elif self.active:
                self.set_focus(self.choices)
                self.reload()
        elif item.destination == "bundle":
            bundle = RegisterBundle(self.reads, self.commands, self.workspace, self.snapshot)
            if self.for_profile:
                self.reads.stop()
                self.app.push_screen(bundle, lambda _: self.reload())
            else:
                self.open_controls(bundle)
        elif item.destination in ("versions", "diagnostics"):
            release = self.highlighted_release
            if release and self.target(release) != self.selected:
                return
            family = next(
                (
                    row
                    for row in self.snapshot.rows
                    if release and row.label == release.runtime.family
                ),
                None,
            )
            if item.destination == "diagnostics" and self.commands.observations:
                self.open_controls(
                    Diagnostics(self.reads, self.commands.observations, self.snapshot, family)
                )
            elif family:
                self.open_controls(
                    Versions(self.reads, self.commands, self.workspace, self.snapshot, family)
                )
        elif item.command in ("expand", "changes") and not self.receipt:
            if item.command == "changes":
                self.changes_seen = True
            self.toggle_decision_details()
        else:
            if item.command == "check" and self.focused is self.query_one("#review-check"):
                self.set_focus(self.viewport, scroll_visible=False)
            super().dispatch(item)
            if item.command == "expand" and self.progress_details:
                self.set_focus(self.viewport, scroll_visible=False)

    def show_receipt(self, review: Review | None, receipt: Receipt) -> None:
        if self.selected:
            self.state.receipts[self.selected] = receipt
        super().show_receipt(review, receipt)
        self.set_focus(self.choices, scroll_visible=False)

    def update_row(self, status: str | None) -> None:
        release = self.highlighted_release
        index = self.choices.highlighted
        if release is None or index is None or self.target(release) != self.selected:
            return
        target = self.target(release)
        if status == self.state.statuses.get(target):
            return
        if status is None:
            self.state.statuses.pop(target, None)
        else:
            self.state.statuses[target] = status
        self.choices.replace_option_prompt_at_index(
            index, self.row(release, status or release.state)
        )

    def show_progress(self, result: Job | Receipt | Problem) -> None:
        if isinstance(result, Receipt) and self.selected:
            self.state.receipts[self.selected] = result
            self.update_row(None)
        if not isinstance(result, Job) or not self.receipt:
            super().show_progress(result)
            return
        self.progress = result
        self.reads.schedule(self.polling)
        status = {
            JobState.SUCCEEDED: "Built",
            JobState.RUNNING: "Building",
        }.get(result.state, job_status(result).partition(" / ")[0])
        self.update_row(status)
        if self.progress_details:
            self.present(
                job_text(result, time.time(), expanded=True, receipt=self.receipt),
                "Read only. Back returns to progress.",
                actions=("job", "expand", "progress_details"),
            )
            return
        actions = ["job", "expand"]
        success = result.state == JobState.SUCCEEDED
        message, tone = job_status(result), "active"
        if success:
            actions.append("installation")
            if self.for_profile:
                actions.append("use_runtime")
            message, tone = f"{self.subject} built locally.", "success"
        elif self.commands.running_here == (result.review.store, result.id):
            message = "Keep the launcher open while this session runs the build."
        elif result.state == JobState.RUNNING:
            message = "Building in the background."
        elif result.state == JobState.QUEUED:
            if self.approved == self.receipt and (
                self.commands.requires_session(result.review) or worker_access_refused(result)
            ):
                self.launch_session(result)
            failure = self.commands.session_failure
            if failure and failure[0] == result:
                message, tone = explain(failure[1]), "warning"
        else:
            tone = "warning"
        if self.cancel_notice and self.cancel_notice[0] == result:
            message = self.cancel_notice[1]
        self.present(
            build_progress(result), message, tone, actions=self.progress_actions(result, *actions)
        )

    async def send(self, attempt: Submission) -> Receipt | Review:
        intent = self.intent
        if self.commands.requires_session(attempt.review) and self.commands.session_job:
            raise Problem(Reason.BLOCKED, "Another build is using this terminal")
        submit = partial(self.commands.submit, intent, attempt, session_build=True)
        try:
            result = await asyncio.to_thread(submit)
        except Problem as error:
            if error.reason != Reason.INTERACTIVE or attempt.durable is not None:
                raise
            if not self.active or self.commands.unanswered.get(intent) is not attempt:
                raise
            failure = self.reads.challenge()
            if failure or not self.active:
                raise Problem(Reason.DENIED, failure or "Build interrupted") from error
            # The same approval and submission ID must still pass admission revalidation.
            result = await asyncio.to_thread(submit)
        if isinstance(result, Receipt) and attempt.matches(result):
            self.approved = result
            if self.commands.requires_session(attempt.review) and not result.history_cleared:
                try:
                    current = await asyncio.to_thread(self.commands.receipt_job, result)
                except Problem:
                    # Admission succeeded. Let the receipt reader report or retry inspection.
                    return result
                if isinstance(current, Job):
                    self.launch_session(current)
        return result

    def launch_session(self, job: Job) -> None:
        commands = self.commands
        if (
            not commands.run_here
            or commands.session_job
            or (job.review.store, job.id) in commands.pending
            or not can_run_docker_job_here(job, self.offline)
        ):
            return
        self.approved = None
        commands.session_failure = None
        commands.session_job = job
        self.app.run_worker(self.continue_job(commands.run_here, job), group="job-session")

    async def continue_job(self, run: Callable[[Job], Job], job: Job) -> None:
        commands = self.commands
        await commands.run_in_session(run, job)
        failure = commands.session_failure
        if (
            failure
            and failure[0] == job
            and failure[1].reason == Reason.INTERACTIVE
            and self.active
            and self.receipt
            and self.receipt.job_id == job.id
            and self.reads.authenticate
        ):
            receipt, target = self.receipt, self.selected

            def still_selected() -> bool:
                release = self.highlighted_release
                return bool(
                    self.is_mounted
                    and self.active
                    and self.receipt == receipt
                    and self.selected == target
                    and release
                    and self.target(release) == target
                    and not commands.session_job
                    and (job.review.store, job.id) not in commands.pending
                )

            try:
                current = await asyncio.to_thread(commands.receipt_job, receipt)
            except Problem as error:
                if still_selected():
                    self.show_progress(error)
                return
            if current == job and still_selected():
                failure_message = self.reads.challenge()
                if failure_message:
                    commands.session_failure = (job, Problem(Reason.DENIED, failure_message))
                elif still_selected():
                    commands.session_job = job
                    commands.session_failure = None
                    await commands.run_in_session(run, job)
        if self.is_mounted and self.active and self.receipt and self.receipt.job_id == job.id:
            self.read_progress()


def build_progress(job: Job) -> str:
    names = {
        "register-packaged-bundle": "Register package",
        "pull-base": "Download base",
        "build-image": "Build image",
    }
    lines = []
    for step, progress in zip(job.review.steps, job.progress, strict=True):
        name = names.get(step.kind, plain(step.kind))
        blocked = job.state == JobState.BLOCKED and progress.detail
        status = {"unstarted": "Blocked" if blocked else "Pending", "succeeded": "Done"}.get(
            progress.state
        )
        lines.append(f"{name:<20}{status or progress.state.capitalize()}")
        if progress.state == "running" and step.kind == "pull-base":
            lines.append("Downloading the pinned base")
            lines.append(
                "Transfer size unknown"
                if progress.total is None
                else f"Transfer: {size(progress.completed)} / {size(progress.total)}"
            )
        if progress.detail and (blocked or progress.state in ("failed", "blocked", "uncertain")):
            lines.append(plain(progress.detail))
    completed = sum(p.state == "succeeded" for p in job.progress)
    clock = elapsed_clock(job.state, job.started_at, job.ended_at, time.time())
    elapsed = f" · {clock} elapsed" if clock else ""
    lines.append(f"\n{completed} of {len(job.review.steps)} steps complete{elapsed}")
    return "\n".join(lines)
