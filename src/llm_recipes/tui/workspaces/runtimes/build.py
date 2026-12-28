"""Choose, approve and follow a model-free build on one surface."""

import time
from collections.abc import Callable
from dataclasses import replace
from functools import partial
from typing import ClassVar

from rich.cells import cell_len
from rich.text import Text
from textual.app import ComposeResult
from textual.binding import Binding, BindingType
from textual.containers import Vertical, VerticalScroll
from textual.widgets import Input, OptionList, Static
from textual.widgets.option_list import Option

from llm_recipes.application.contracts import Job, JobState, Receipt, Snapshot
from llm_recipes.application.jobs import can_run_docker_job_here, worker_access_refused
from llm_recipes.application.runtimes.acquisition import Strategy
from llm_recipes.application.runtimes.workspace import Release, RuntimeWorkspace, Selection
from llm_recipes.domain.contracts import Problem, Reason, Review
from llm_recipes.tui.components.frame import WorkspaceStrip
from llm_recipes.tui.components.inventory import Target, plain, runtime_family_label
from llm_recipes.tui.navigation.controls import ControlsOrigin
from llm_recipes.tui.navigation.dialogs import MenuOptions
from llm_recipes.tui.navigation.registry import Action, lookup
from llm_recipes.tui.observations.reads import Reads, explain
from llm_recipes.tui.reviews.launch import StartPanels
from llm_recipes.tui.reviews.presentation import DecisionPanels, size
from llm_recipes.tui.reviews.submission import Submission
from llm_recipes.tui.reviews.view import ReviewScreen
from llm_recipes.tui.workspaces.jobs.commands import JobCommands
from llm_recipes.tui.workspaces.jobs.presentation import STATUS, elapsed_clock, job_text
from llm_recipes.tui.workspaces.runtimes.picker import installation_details


class RuntimeBuild(ReviewScreen):
    """Use the shared review admission and receipt lifecycle, without a picker handoff."""

    AUTO_FOCUS = "#build-releases"
    BINDINGS: ClassVar[list[BindingType]] = [
        Binding("enter", "build_selected", show=False, priority=True)
    ]
    DEFAULT_CSS = """
    RuntimeBuild .build-form { background: $background; align-horizontal: center; }
    RuntimeBuild WorkspaceStrip { dock: top; }
    RuntimeBuild #build-content.-details { height: 1fr; }
    RuntimeBuild .build-column { width: 100%; max-width: 98; height: 1fr; padding: 1 2 0 2; }
    RuntimeBuild ScreenHeading { margin-bottom: 1; }
    RuntimeBuild #build-content {
        width: 100%; height: auto; max-height: 100%; background: $panel; padding: 1 2;
    }
    RuntimeBuild #build-filter { height: 1; margin-bottom: 1; }
    RuntimeBuild #build-releases { padding: 0; border: none; background: $panel; }
    RuntimeBuild #build-releases:focus { border: none; }
    RuntimeBuild #build-releases > .option-list--option { padding: 0 1; }
    RuntimeBuild #build-releases > .option-list--option-highlighted { text-style: bold; }
    RuntimeBuild #build-subject { height: auto; text-style: bold; color: $secondary; }
    RuntimeBuild #review-summary, RuntimeBuild #review-details { height: auto; margin-top: 1; }
    """

    def __init__(
        self,
        reads: Reads,
        commands: JobCommands,
        workspace: RuntimeWorkspace,
        snapshot: Snapshot,
        family: str | None,
    ) -> None:
        self.workspace = workspace
        self.snapshot = snapshot
        self.family = family
        self.releases: tuple[Release, ...] = ()
        self.matches: tuple[Release, ...] = ()
        self.selected: Target | None = None
        self.filter_text = ""
        self.loading_releases = False
        self.painted: Submission | None = None
        self.access: tuple[Job, Problem | None] | None = None
        super().__init__(
            reads,
            commands,
            Target(snapshot.store, "", ""),
            snapshot.offline,
            self.preview_release,
            operation="runtimes.build",
        )
        self.field = Input(placeholder="Filter releases", id="build-filter", compact=True)
        self.choices = MenuOptions()
        self.choices.id = "build-releases"
        self.selected_label = Static(id="build-subject")
        self.selected_label.display = False
        self.viewport = VerticalScroll(
            self.field,
            self.choices,
            self.selected_label,
            self.body,
            self.evidence,
            id="build-content",
        )
        self.bar.add_class("-frame")

    def on_mount(self) -> None:
        self.watch(self.viewport, "virtual_size", self.schedule_measurement, init=False)

    def compose(self) -> ComposeResult:
        with Vertical(classes="build-form"):
            yield WorkspaceStrip("Runtimes")
            with Vertical(classes="build-column"):
                yield self.build_heading
                yield self.viewport
            yield self.bar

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
        if self.receipt or self.intent in self.commands.unanswered or self.saved_attempt:
            super().reload(manual=manual)
            return
        if self.focused and (
            self.focused.id in ("review-build", "review-authenticate")
            or self.focused is self.viewport
        ):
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
            return self.workspace.releases(self.family)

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
        term = self.filter_text.strip().casefold()
        self.matches = tuple(item for item in self.releases if term in self.search_text(item))
        self.choices.clear_options()
        self.choices.styles.height = max(1, min(3, len(self.matches)))
        for release in self.matches:
            label = self.release_label(release)
            self.choices.add_option(Option(Text(f"{label}    {plain(release.state)}")))
        self.choices.highlighted = next(
            (i for i, release in enumerate(self.matches) if self.target(release) == self.selected),
            0 if self.matches and (filtering or self.selected is None) else None,
        )
        self.choose_release()

    def choose_release(self) -> None:
        self.invalidate()
        self.reads.stop()
        release = self.highlighted_release
        if not release:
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
            self.workspace.preview, selection, self.commands.operations, self.snapshot
        )
        super().reload()

    def on_option_list_option_highlighted(self, event: OptionList.OptionHighlighted) -> None:
        if (
            self.active
            and self.choices.display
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
            self.dispatch(lookup("review.build"))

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
        # A scrollable list can hide the highlight without changing the approved target.
        identity = self.build_detail
        if len(self.matches) > 3 or any(
            cell_len(self.release_label(item)) + cell_len(item.state) > 64 for item in self.matches
        ):
            identity = f"{self.subject} · {identity}"
        rows = (
            *notices,
            identity,
            panels.mode,
            *panels.effects,
        )
        muted = self.app.get_theme_variable_defaults()["launcher-muted"]
        success = f"bold {self.app.current_theme.success}" if panels.allowed else ""
        return Text.assemble(
            "\n".join(filter(None, rows)),
            ("\nDownload   ", muted),
            panels.transfer,
            ("\nDisk       ", muted),
            panels.disk,
            ("\nDocker     ", muted),
            (panels.docker, success),
            f" · {panels.caption.removeprefix('Changes on ')}\n           {panels.recheck}",
            "\nDisk use may be higher." if review.warnings else "",
        )

    def present_bar(self) -> None:
        self.invalidate()
        release = self.highlighted_release
        details = self.details_return is not None
        self.viewport.set_class(details or self.progress_details, "-details")
        choosing = not (
            self.receipt or details or self.saved_attempt or self.intent in self.commands.unanswered
        )
        self.field.display = self.choices.display = choosing
        self.selected_label.display = not choosing
        self.selected_label.update(Text(self.subject))
        badge = "Details" if details or self.progress_details else "Build only"
        if self.progress and not self.progress_details:
            badge = STATUS[self.progress.state].partition(" / ")[0]
        self.build_heading.show_target("Build a runtime", badge)
        version = plain(release.runtime.release) if release and choosing else ""
        actions = tuple(dict.fromkeys((*self.context.actions, "inline_build")))
        if choosing and "filter_releases" not in actions:
            actions += ("filter_releases",)
        self.context = replace(self.context, build_version=version, actions=actions)
        message = self.message
        if details:
            message = "Read only. Back returns to the build."
        elif "build" in actions and not self.changes:
            message = "No model will start or run tests."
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
                self.show_review(self.submission.review)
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
        if item.command == "filter_releases":
            self.set_focus(self.field)
        elif item.command == "done":
            self.action_back()
        elif item.command in ("expand", "changes") and not self.receipt:
            if item.command == "changes":
                self.changes_seen = True
            self.toggle_decision_details()
        elif item.command in ("check_access", "reauthenticate", "run_here") and self.progress:
            self.recover(item.command, self.progress)
        else:
            if item.command == "check" and self.focused is self.query_one("#review-check"):
                self.set_focus(self.viewport, scroll_visible=False)
            super().dispatch(item)
            if item.command == "expand" and self.progress_details:
                self.set_focus(self.viewport, scroll_visible=False)

    def show_receipt(self, review: Review | None, receipt: Receipt) -> None:
        super().show_receipt(review, receipt)
        self.set_focus(self.viewport, scroll_visible=False)

    def show_progress(self, result: Job | Receipt | Problem) -> None:
        if not isinstance(result, Job) or not self.receipt:
            super().show_progress(result)
            return
        self.progress = result
        self.reads.schedule(self.polling)
        if self.progress_details:
            self.present(
                job_text(result, time.time(), expanded=True, receipt=self.receipt),
                "Read only. Back returns to progress.",
                actions=("job", "expand", "progress_details"),
            )
            return
        actions = ["job", "expand"]
        success = result.state == JobState.SUCCEEDED
        message = "Back hides progress without cancelling the build."
        tone = "active"
        if success:
            actions.extend(("done", "installation"))
            message, tone = "No model was started or tested.", "success"
        elif self.commands.running_here == (result.review.store, result.id):
            message = "Keep the launcher open while this session runs the build."
        elif result.state == JobState.RUNNING:
            message = "Running outside this session. Back hides progress."
        elif self.can_recover(result):
            actions.append("check_access")
            if worker_access_refused(result):
                actions.append("worker_refused")
                message, tone = "Worker requires Docker authentication", "warning"
            if self.access and self.access[0] == result:
                problem = self.access[1]
                if not problem:
                    actions.append("run_here")
                    message, tone = "Docker access checked. Run the approved job here.", "normal"
                else:
                    message, tone = explain(problem), "warning"
                    if problem.reason == Reason.INTERACTIVE and self.reads.authenticate:
                        actions.append("reauthenticate")
                if "run_here" in actions or "reauthenticate" in actions:
                    actions.remove("check_access")
        else:
            message, tone = STATUS[result.state], "warning"
        if self.cancel_notice and self.cancel_notice[0] == result:
            message = self.cancel_notice[1]
        self.present(
            build_progress(result), message, tone, actions=self.progress_actions(result, *actions)
        )
        if success and self.focused is self.viewport:
            self.set_focus(self.query_one("#review-done"), scroll_visible=False)

    def can_recover(self, job: Job) -> bool:
        return bool(
            self.commands.run_here
            and self.commands.check_access
            and not self.commands.session_job
            and (job.review.store, job.id) not in self.commands.pending
            and can_run_docker_job_here(job, self.offline)
        )

    def recover(self, command: str, job: Job) -> None:
        receipt, check = self.receipt, self.commands.check_access
        if not receipt or not check or not self.can_recover(job):
            return
        self.reads.stop()
        if command == "run_here":
            if self.access != (job, None) or not self.commands.run_here:
                return
            self.access = self.commands.session_failure = None
            self.commands.session_job = job
            self.show_progress(job)
            self.app.run_worker(self.continue_job(self.commands.run_here, job), group="job-session")
            return
        self.present(build_progress(job), "Checking session access…")

        def checked(result: Job | Receipt | Problem) -> None:
            if not self.active or self.receipt != receipt:
                return
            if isinstance(result, Problem):
                self.access = (job, result)
                self.show_progress(job)
            elif result != job:
                # Only a fresh receipt lookup may advance the approved job's revision.
                self.access = None
                self.read_progress()
            else:
                self.access = (job, None)
                self.show_progress(job)

        def authenticate(current: Job | Receipt | Problem) -> None:
            if not self.active or current != job or not self.can_recover(job):
                self.show_progress(current)
                return
            error = self.reads.challenge()
            if error:
                checked(Problem(Reason.INTERACTIVE, error))
            elif self.active:
                self.reads.start(lambda: check(job), checked)

        if command == "reauthenticate":
            self.reads.start(lambda: self.commands.receipt_job(receipt), authenticate)
        else:
            self.reads.start(lambda: check(job), checked)

    async def continue_job(self, run: Callable[[Job], Job], job: Job) -> None:
        await self.commands.run_in_session(run, job)
        self.access = self.commands.session_failure
        if self.is_mounted and self.active:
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
