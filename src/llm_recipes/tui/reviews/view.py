"""Review one intent, admit it explicitly and recover an unanswered submission."""

import asyncio
import time
from collections.abc import Callable
from dataclasses import dataclass, replace

from rich.cells import cell_len
from rich.text import Text
from textual.app import ComposeResult
from textual.containers import Vertical, VerticalScroll
from textual.geometry import Offset
from textual.widgets import Static

from llm_recipes.application.contracts import Job, JobState, Receipt, Row
from llm_recipes.application.jobs.recovery import (
    Attempt,
    Intent,
    Recovery,
    RecoveryResult,
    RecoveryState,
)
from llm_recipes.application.runtimes.requirements import BuildPreview
from llm_recipes.application.verification import inference_facts
from llm_recipes.domain.contracts import Options, Problem, Reason, Review
from llm_recipes.tui.components.frame import ScreenHeading, WorkspaceStrip, frame_margin, roomy_rows
from llm_recipes.tui.components.inventory import Target, plain
from llm_recipes.tui.navigation.controls import ControlsOrigin
from llm_recipes.tui.navigation.dialogs import Result
from llm_recipes.tui.navigation.registry import Action, Context
from llm_recipes.tui.observations.inspection import Inspection, bindings
from llm_recipes.tui.observations.reads import Reads, explain
from llm_recipes.tui.reviews.instances import (
    InstancePanel,
    instance_decision,
    instance_delta,
    instance_progress,
)
from llm_recipes.tui.reviews.launch import StartPanels, start_delta, start_details, start_panels
from llm_recipes.tui.reviews.presentation import (
    DecisionPanels,
    build_delta,
    build_details,
    build_panels,
    details,
    difference,
    preparation_delta,
    preparation_notices,
    preparation_panels,
    preparation_target,
    summary,
)
from llm_recipes.tui.reviews.submission import (
    REFUSALS,
    StaleSubmission,
    Submission,
    acknowledge,
    submission_identity,
)
from llm_recipes.tui.workspaces.jobs.commands import JobCommands, eligible
from llm_recipes.tui.workspaces.jobs.detail import (
    StartNotice,
    job_decision,
    open_receipted_job,
    review_start_outcome,
    unrecorded_cancellation,
)
from llm_recipes.tui.workspaces.jobs.launch import StartProgress, observe_start, open_instance
from llm_recipes.tui.workspaces.jobs.presentation import job_status, job_text
from llm_recipes.tui.workspaces.jobs.progress import BuildProgress

_DECISION_NEEDS_ROOM = "Resize to show the full decision before approval."

INTENTS = {
    "prepare": ("prepare", "Review preparation"),
    "runtimes.build": ("build", "Review build only"),
    "runtimes.install": ("register_bundle", "Register trusted runtime bundle"),
    "models.acquire": ("download", "Download pinned files"),
    "instances.start": ("start", "Review instance start"),
    "instances.verify": ("verify", "Review functional verification"),
    "benchmark": ("benchmark", "Review benchmark"),
    "benchmark.install": ("install_tool", "Review optional tool installation"),
    "cleanup": ("cleanup", "Review irreversible removal"),
    "instances.stop": ("stop", "Review instance stop"),
    "clients.pi": ("pi", "Review Pi configuration"),
    "endpoints.release": ("release", "Review endpoint release"),
    "endpoints.rebind": ("rebind", "Review endpoint replacement"),
    "endpoints.reconcile": ("reconcile", "Review endpoint reconciliation"),
}


class InstallationDetails(Inspection[str]):
    BINDINGS = bindings("details")

    def __init__(self, reads: Reads, offline: bool, query: Callable[[], str]) -> None:
        super().__init__("details", reads, offline, query, self.show_installation)

    def receive(self, result: str | Problem) -> None:
        if isinstance(result, Problem):
            if self.active:
                self.present(
                    f"Installation unavailable\n\n{explain(result)}",
                    "Inspection unavailable",
                    "failed",
                    interactive=result.reason == Reason.INTERACTIVE,
                )
        else:
            super().receive(result)

    def show_installation(self, result: str) -> None:
        self.present(f"Verified installation\n\n{result}", "Read only", "success")


class BuildDecision(Vertical):
    """Keep the complete decision visible when a notice occupies the footer or heading."""

    def __init__(self) -> None:
        self.full_target = Static()
        self.caption = Static(classes="build-caption")
        self.effects = Static(id="build-effects")
        self.disk = Static()
        self.transfer = Static(classes="build-cost")
        self.docker = Static(classes="build-cost")
        self.recheck = Static(id="build-recheck")
        self.notes = Static(id="build-notes")
        changes = Vertical(
            self.caption, self.effects, id="build-effects-panel", classes="build-panel"
        )
        self.cost_caption = Static("Cost and access", classes="build-caption")
        costs = Vertical(
            self.cost_caption,
            self.disk,
            self.transfer,
            self.docker,
            self.recheck,
            id="build-costs-panel",
            classes="build-panel",
        )
        super().__init__(self.full_target, Vertical(changes, costs, id="build-panels"), self.notes)
        self.steps: tuple[str, ...] = ()
        self.mode = ""
        self.hint = ""

    def show_decision(self, panels: DecisionPanels | StartPanels, target: str, hint: str) -> None:
        self.full_target.update(Text(target))
        self.caption.update(Text(panels.caption))
        self.steps = panels.effects
        self.mode = panels.mode
        self.hint = hint
        if isinstance(panels, StartPanels):
            self.cost_caption.update("Execution target")
            fields = (self.disk, self.transfer, self.docker, self.recheck)
            for field, value in zip(fields, panels.target_rows, strict=True):
                field.update(Text(value))
            return
        muted = self.app.get_theme_variable_defaults()["launcher-muted"]
        success = f"bold {self.app.current_theme.success}" if panels.allowed else ""
        label = "Disk allowance" if panels.free else "Disk peak"
        disk = f"{panels.disk} · {panels.free}" if panels.free else panels.disk
        self.disk.update(Text.assemble((label.ljust(15), muted), disk))
        self.transfer.update(Text.assemble(("Download".ljust(15), muted), panels.transfer))
        self.docker.update(Text.assemble(("Docker".ljust(15), muted), (panels.docker, success)))
        self.recheck.update(Text(panels.recheck))

    def reflow(self, columns: int, *, hint_in_bar: bool, notice: bool) -> None:
        width = columns - 2 * frame_margin(columns)
        heading_width = cell_len(f" Build {self.full_target.content} Review ")
        self.full_target.display = heading_width > width
        self.set_class(notice or self.full_target.display, "-notice")
        roomy = roomy_rows(self.app.size)
        self.set_class(roomy, "-roomy")
        separator = "\n\n" if roomy else "\n"
        self.effects.update(Text(separator.join(self.steps)))
        notes = [self.mode]
        if not hint_in_bar:
            notes.append(self.hint)
        self.notes.update(Text("\n".join(filter(None, notes))))
        self.notes.display = any(notes)


@dataclass(frozen=True)
class StartPreview:
    review: Review
    profile: Row | None
    warning: str
    estimate: str
    projected: str


type Preview = Review | StartPreview | BuildPreview


class ReviewScreen(Inspection[Preview]):
    BINDINGS = bindings("review")
    AUTO_FOCUS = "#review-back"
    DEFAULT_CSS = """
    ReviewScreen.-build .dialog {
        width: 100%; max-width: 112; height: 100%; max-height: 34; padding: 0 2;
    }
    ReviewScreen .instance-card { height: auto; }
    ReviewScreen.-instance .instance-card {
        padding: 1 2; background: $panel;
    }
    ReviewScreen .instance-caption { height: auto; margin-bottom: 1; text-style: bold; }
    ReviewScreen.-blocked-start #review-summary {
        margin: 1 2; padding: 1 2; background: $panel;
    }
    ReviewScreen.-stop WorkspaceStrip { visibility: hidden; }
    """

    def __init__(
        self,
        reads: Reads,
        commands: JobCommands,
        target: Target,
        offline: bool,
        preview: Callable[[], Preview],
        *,
        retry: Job | None = None,
        operation: str = "prepare",
        subject: str = "",
        instance: Row | None = None,
        pinned: Options = (),
        guard: Callable[[Review], None] | None = None,
        review_start: Callable[[], ReviewScreen] | None = None,
        purpose: str = "",
        installation: Callable[[Review, Job | None], str] | None = None,
        build_platform: str = "",
        build_architecture: str = "",
    ) -> None:
        stack = reads.app.screen_stack
        screen_id = f"review-{len(stack)}" if any(s.id == "review" for s in stack) else None
        super().__init__("review", reads, offline, preview, self.show_review, screen_id=screen_id)
        self.commands = commands
        self.retry = retry
        if operation not in INTENTS:
            raise Problem(Reason.INVALID, "Unsupported review intent")
        self.action, self.heading = (
            ("retry", "Review failed steps") if retry else INTENTS[operation]
        )
        if purpose:
            if operation != "prepare" or retry or purpose not in ("verify_image", "build_verify"):
                raise Problem(Reason.INVALID, "Unexpected preparation purpose")
            self.action = purpose
            self.heading = "Review " + purpose.replace("_", " ")
        self.guard = guard
        self.review_start = review_start
        self.start_preview: StartPreview | None = None
        self.build_preview: BuildPreview | None = None
        self.start_progress: StartProgress | None = None
        self.start_notice = StartNotice()
        self.ready_focused = False
        self.installation = installation
        self.subject = subject
        self.instance = instance if self.action in ("verify", "stop", "pi") else None
        self.instance_panel: InstancePanel | None = None
        self.build_platform = build_platform
        self.build_detail = " · ".join(filter(None, (build_platform, build_architecture)))
        self.pinned = pinned
        self.intent: Intent = (target.store, "retry" if retry else operation, target.key)
        self.scope = (
            target.store,
            retry.review.operation if retry else operation,
            retry.review.target if retry else target.key,
        )
        self.submission = commands.unanswered.get(self.intent)
        self.receipt: Receipt | None = None
        self.receipt_target = ""
        self.progress: Job | None = None
        self.progress_panel = BuildProgress("Runtimes" if self.action == "build" else "Profiles")
        self.progress_details = False
        self.cancel_notice: tuple[Job | Receipt | Problem, str] | None = None
        self.saved_attempt: Attempt | None = None
        self.absent_attempt: Attempt | None = None
        self.changes = ""
        self.build_changes: tuple[str, ...] = ()
        self.build_inputs: tuple[str, ...] = ()
        self.build_notes = ""
        self.changes_seen = False
        self.body = Static(id="review-summary")
        self.evidence = Static(id="review-details")
        self.evidence.display = False
        self.build_heading = ScreenHeading()
        self.build_decision = BuildDecision()
        self.build_decision.display = False
        self.details_return: tuple[Context, Offset] | None = None
        self.no_preparation_needed = False
        self.framed_intent = (
            self.action in ("build", "prepare")
            or self.scope[1] == "instances.start"
            or self.instance is not None
        )
        if self.instance:
            self.instance_caption = Static(classes="instance-caption")
            self.instance_caption.display = False
            card = Vertical(self.instance_caption, self.body, classes="instance-card")
            self.viewport = VerticalScroll(card, self.evidence)
        else:
            self.viewport = VerticalScroll(self.body, self.build_decision, self.evidence)
        self.set_class(self.action == "build", "-build")
        self.set_class(self.scope[1] == "instances.start", "-launch")

    def on_mount(self) -> None:
        if self.has_class("-launch"):
            # Details and the decision share a viewport with different scroll extents.
            self.watch(self.viewport, "virtual_size", self.check_decision_layout, init=False)

    @property
    def controls_origin(self) -> ControlsOrigin:
        target = self.subject or self.receipt_target or self.intent[2]
        if self.start_progress:
            target = self.start_progress.target
        if self.progress:
            target = f"{target} · Job {self.progress.id}"
            return ControlsOrigin(target, self.progress.state.value.capitalize(), "Job commands")
        return ControlsOrigin(target, self.message, "Review tasks")

    def compose(self) -> ComposeResult:
        with Vertical(classes="dialog"):
            if self.framed_intent:
                yield self.progress_panel
                workspace = "Runtimes" if self.action == "build" else "Profiles"
                yield WorkspaceStrip("Instances" if self.instance else workspace)
                yield self.build_heading
            yield Static(self.heading, classes="title")
            yield self.viewport
            yield self.bar

    def present_bar(self) -> None:
        if self.framed_intent:
            if self.progress_panel.display:
                self.remove_class("-decision")
                self.progress_panel.reflow(self.app.size.width)
                self.bar.set_class(True, "-frame")
                super().present_bar()
                return
            decision = self.build_decision.display or self.instance_panel is not None
            expanded = self.details_return is not None
            framed = (
                decision or expanded or self.progress_details or self.has_class("-blocked-start")
            )
            self.set_class(framed, "-decision")
            self.set_class(expanded, "-inputs")
            self.bar.set_class(framed, "-frame")
            if self.instance:
                self.instance_caption.display = decision and not expanded
                self.set_class(self.instance_caption.display, "-instance")
                self.body.styles.color = self.app.current_theme.foreground
                self.set_class(self.action == "stop" and not self.receipt, "-stop")

            columns = self.app.size.width
            margin = frame_margin(columns)
            self.viewport.styles.padding = (
                0,
                margin if self.build_decision.display or self.progress_details else 0,
            )
            if framed:
                self.build_heading.align_below_strip(columns)
            if expanded:
                self.present_decision_details(columns, margin)
                return
            self.viewport.styles.width = None
            self.viewport.styles.margin = None
            if self.instance_panel:
                inset = max(margin, (columns - 94) // 2)
                self.viewport.styles.padding = (2, inset, 0, inset)
            if decision and self.action != "build" and self.action in self.context.actions:
                self.call_after_refresh(self.check_decision_layout)
                reason = (f"review.{self.action}", _DECISION_NEEDS_ROOM)
                if reason in self.context.disabled_reasons:
                    self.bar.present(self.context, _DECISION_NEEDS_ROOM, "warning")
                    return
            if self.build_decision.display:
                hint_in_bar = (
                    self.action in self.context.actions and not self.changes and not self.offline
                )
                self.body.display = bool(self.body.content)
                self.build_decision.reflow(
                    columns, hint_in_bar=hint_in_bar, notice=self.body.display
                )
                if hint_in_bar:
                    self.bar.present(self.context, self.build_decision.hint)
                    return
        super().present_bar()

    def decision_overflows(self) -> bool:
        return bool(self.viewport.max_scroll_y or self.viewport.max_scroll_x)

    def check_decision_layout(self) -> None:
        if (
            not self.active
            or not (self.build_decision.display or self.instance_panel)
            or self.action not in self.context.actions
        ):
            return
        reason = (f"review.{self.action}", _DECISION_NEEDS_ROOM)
        disabled = self.context.disabled_reasons
        overflow = self.decision_overflows()
        if overflow == (reason in disabled):
            return
        if overflow:
            if self.focused is self.query_one(f"#review-{self.action}"):
                self.set_focus(self.bar.buttons[0], scroll_visible=False)
            self.context = replace(self.context, disabled_reasons=(*disabled, reason))
            self.bar.present(self.context, _DECISION_NEEDS_ROOM, "warning")
        else:
            self.context = replace(
                self.context, disabled_reasons=tuple(item for item in disabled if item != reason)
            )
            self.present_bar()
        self.refresh_bindings()

    def present_decision_details(self, columns: int, margin: int) -> None:
        width = max(1, min(94, columns - 2 * margin))
        self.viewport.styles.width = width
        self.viewport.styles.margin = (2, 0, 0, (columns - width) // 2)
        self.update_evidence()
        hint = (
            "Read only. Back returns to preparation review."
            if self.action == "prepare"
            else "Read only. Return to the review to approve."
        )
        self.bar.present(self.context, hint)

    def update_evidence(self) -> None:
        separator = "\n\n" if roomy_rows(self.app.size) else "\n"
        caption = Text(
            "Technical details  ·  build inputs" if self.action == "build" else "Technical details",
            f"bold {self.app.current_theme.secondary}",
        )
        evidence = Text.assemble(caption, "\n\n")
        if self.changes:
            evidence.append("What changed\n" + "\n".join(self.build_changes) + "\n\n")
        evidence.append(separator.join(self.build_inputs))
        evidence.append(f"\n\n{self.build_notes}")
        if self.changes:
            evidence.append(f"\n\n{self.changes}")
        self.evidence.update(evidence)

    def reset_decision_view(self) -> None:
        self.remove_class("-blocked-start")
        self.no_preparation_needed = False
        self.details_return = None
        self.instance_panel = None
        self.build_decision.display = False
        self.body.display = True
        self.evidence.display = False

    def toggle_decision_details(self) -> None:
        if self.details_return is None:
            self.details_return = self.context, self.viewport.scroll_offset
            self.context = replace(self.context, actions=("expand",), build_details=True)
            self.body.display = self.build_decision.display = False
            self.evidence.display = True
            self.present_bar()
            focus = (
                self.query_one("#review-expand")
                if self.action in ("build", "start")
                else self.viewport
            )
            self.set_focus(focus, scroll_visible=False)
            self.viewport.scroll_home(animate=False, immediate=True)
        else:
            self.context, scroll = self.details_return
            self.details_return = None
            self.evidence.display = False
            self.body.display = True
            self.build_decision.display = self.instance is None
            if "changes" in self.context.actions and self.changes_seen and self.submission:
                self.show_review(self.build_preview or self.submission.review)
            self.present_bar()
            self.set_focus(self.query_one("#review-back"), scroll_visible=False)
            self.viewport.scroll_to(*scroll, animate=False)
        self.refresh_bindings()

    def restore(self, result: Result | None) -> None:
        if result is None and not self.receipt and "expand" in self.context.actions:
            # Keep the displayed review intact. Admission still rechecks it before any effect.
            return
        super().restore(result)

    @property
    def polling(self) -> bool:
        return (
            self.receipt is not None
            and not self.receipt.history_cleared
            and (
                self.progress is None
                or not self.progress.state.terminal
                or (self.start_progress is not None and self.start_progress.poll)
            )
        )

    def reload(self, *, manual: bool = False) -> None:
        if not self.active:
            return
        if self.receipt:
            self.read_progress(manual=manual)
            return
        if self.intent in self.commands.unanswered:
            self.show_unknown()
            return
        self.reset_decision_view()
        self.present("Resolving current plan…", "No work submitted")
        if (recovery := self.commands.recovery) is None:
            super().reload(manual=manual)
            return
        if manual and (saved := self.saved_attempt or self.absent_attempt):
            self.check_saved(recovery, saved)
            return
        absent = self.absent_attempt

        def resolve() -> Attempt | Preview:
            saved = recovery.find(self.intent)
            return saved if saved and saved != absent else self.query_result()

        self.reads.start(resolve, self.receive_review, manual=manual)

    def receive_review(self, result: Attempt | Preview | Problem) -> None:
        if not self.active:
            return
        if isinstance(result, Attempt):
            self.saved_attempt = result
            self.show_saved()
        else:
            self.saved_attempt = None
            self.receive(result)

    def receive(self, result: Preview | Problem) -> None:
        if self.active and self.action == "start" and isinstance(result, Problem):
            self.start_blocked(result)
            return
        super().receive(result)

    def start_blocked(self, problem: Problem) -> None:
        self.reset_decision_view()
        self.add_class("-blocked-start")
        self.build_heading.show_target(self.subject, "Start unavailable")
        self.set_focus(self.bar.buttons[0], scroll_visible=False)
        self.present(
            f"{explain(problem)}\n\nStart is blocked. No target was substituted.",
            "Start unavailable / R: recheck or Back to review the profile",
            "warning",
            interactive=problem.reason == Reason.INTERACTIVE,
        )

    def check_saved(self, recovery: Recovery, saved: Attempt) -> None:
        self.saved_attempt = saved
        self.present(submission_identity(saved.store, saved.submission_id), "Checking submission…")
        self.reads.start(lambda: recovery.check(saved), self.show_saved)

    def show_saved(self, result: RecoveryResult | Problem | None = None) -> None:
        saved = self.saved_attempt
        if not self.active or not saved:
            return
        if isinstance(result, RecoveryResult):
            if result.state == RecoveryState.STALE:
                self.saved_attempt = self.absent_attempt = self.submission = None
                self.reload()
                return
            if result.state == RecoveryState.ABSENT:
                self.absent_attempt = saved
                self.saved_attempt = None
                self.reload()
                return
            if result.receipt:
                self.show_receipt(result.job.review if result.job else None, result.receipt)
                return
        status = result.state if isinstance(result, RecoveryResult) else "Submission unanswered"
        detail = explain(result) if isinstance(result, Problem) else "Check before approving again."
        self.present(
            plain(saved.operation)
            + "\n"
            + submission_identity(saved.store, saved.submission_id)
            + f"\n{detail}",
            status,
            "warning",
            actions=("check",),
        )

    def show_review(self, result: Preview) -> None:
        if isinstance(result, StartPreview):
            self.start_preview = result
        review = result if isinstance(result, Review) else result.review
        self.build_preview = None
        self.reset_decision_view()
        if self.guard:
            try:
                self.guard(review)
            except Problem as error:
                self.evidence.display = False
                self.present(explain(error), "Approval unavailable / refresh selection", "failed")
                return
        facts = dict(review.facts)
        if (review.store, review.operation, review.target) != self.scope or any(
            key in facts and facts[key] != value for key, value in self.pinned
        ):
            self.present(
                "Review scope changed. Return to the source and refresh.",
                "Approval unavailable",
                "failed",
            )
            return
        if receipt := self.commands.cleared.get((review.store, review.digest)):
            self.show_receipt(review, receipt)
            return
        if self.absent_attempt and self.absent_attempt.digest != review.digest:
            self.present(
                "The original attempt was not admitted. The review changed. "
                "Dismiss the absent attempt in Jobs, then refresh this review.",
                "Review changed",
                "warning",
            )
            return
        build = self.action == "build"
        prepare = preparation_target(review) if self.action == "prepare" else None
        launch = review.operation == "instances.start"
        framed = build or prepare is not None or launch
        cached = prepare is not None and not review.steps and not review.blockers
        previous = self.submission
        if previous is None or previous.review.digest != review.digest:
            self.changes = difference(previous.review, review) if previous else ""
            self.build_changes = ()
            if previous and framed:
                delta = build_delta if build else start_delta if launch else preparation_delta
                self.build_changes = delta(previous.review, review)
            elif previous and self.instance:
                self.build_changes = instance_delta(previous.review, review)
            self.changes_seen = False
            absent = self.absent_attempt
            self.submission = (
                Submission(review, id=absent.submission_id, durable=absent)
                if absent
                else Submission(review)
            )
        else:
            previous.review = review
        warnings = tuple(plain(f"Warning: {item}") for item in review.warnings) if prepare else ()
        if build:
            self.build_preview = (
                result if isinstance(result, BuildPreview) else BuildPreview(review)
            )
            self.build_inputs, self.build_notes = build_details(
                self.build_preview, self.build_platform
            )
        else:
            supplemental: Options = ()
            if self.instance and review.operation == "instances.verify":
                output_limit = dict(self.instance.details).get("output_limit")
                supplemental = inference_facts(output_limit if type(output_limit) is int else None)
            evidence = details(review, supplemental=supplemental)
            self.evidence.update(Text(evidence))
            if self.instance:
                self.build_notes = f"{self.subject}\n\n{evidence}"
            if prepare:
                self.build_inputs = ()
                self.build_notes = "\n".join(
                    filter(None, (self.subject, *warnings, *map(plain, review.blockers), evidence))
                )
        self.viewport.scroll_to(y=0, animate=False)
        if framed:
            panels: DecisionPanels | StartPanels
            if self.build_preview:
                target = self.subject or plain(review.target)
                self.build_heading.show_target(
                    f"Build {target}", "Review", detail=self.build_detail
                )
                caption = f"{target}   {self.build_detail}".rstrip()
                panels = build_panels(self.build_preview)
                estimate = "Disk use may be higher. " if review.warnings else ""
                hint = estimate + "No model will start or run tests."
            elif launch:
                caption = (
                    f"Retry Start · Job {self.retry.id}" if self.retry else f"Start {self.subject}"
                )
                self.build_heading.show_target(caption, "Review")
                self.build_notes = start_details(review)
                if preview := self.start_preview:
                    panels = start_panels(review, preview.profile, projected=preview.projected)
                    self.build_notes += f"\n\n{preview.estimate}"
                else:
                    panels = start_panels(review)
                hint = "Runs until stopped. No build, download or inference test."
            else:
                caption = prepare or ""
                state = "Cached" if cached else "Blocked" if review.blockers else "Review"
                self.build_heading.show_target(caption, state, detail=self.subject)
                panels = preparation_panels(review)
                hint = (
                    "No preparation needed. Back to Profiles for Review start."
                    if cached
                    else "No service will start. Start requires a separate review."
                )
            notices: list[str] = []
            if self.start_preview and self.start_preview.warning:
                notices.append(plain(f"Warning: {self.start_preview.warning}"))
            if self.build_changes:
                first, *remaining = self.build_changes
                more = f" / {len(remaining)} more in Details" if remaining else ""
                notices.append(f"{first}{more}")
            if prepare:
                notices[0:0] = [plain(f"Blocked: {item}") for item in review.blockers[1:]]
            text = self.decision_content(review, panels, caption, hint, notices)
        elif self.instance:
            panel = instance_decision(self.instance, review)
            text = self.show_instance_panel(self.instance, panel)
            if self.changes and self.changes_seen:
                text = "\n".join((*self.build_changes, text))
        else:
            text = summary(review, self.retry is not None)
        if self.subject and not framed and not self.instance:
            text = "\n".join(
                (
                    self.subject,
                    *(
                        plain(f"{key.title()}: {facts[key]}")
                        for key in ("changes", "port", "service", "replacement")
                        if key in facts
                    ),
                    str(text),
                )
            )
        if self.changes and not self.changes_seen:
            if framed and review.blockers:
                text = f"Blocked: {plain(review.blockers[0])}\n{text}"
            self.present(
                text,
                "Review changed / view changes before deciding",
                "warning",
                actions=("expand", "changes"),
            )
            return
        if self.changes and not framed and not self.instance:
            text = f"{self.changes}\n\n{text}"
        if cached:
            self.no_preparation_needed = True
            self.present(text, "No Job submitted.", "success", actions=("expand",))
            return
        try:
            review.require(self.scope[0], review.digest)
            if self.offline and any("network" in step.access for step in review.steps):
                raise Problem(Reason.BLOCKED, "Offline: upstream access required")
        except Problem as error:
            if self.installation and not review.steps and not review.blockers:
                self.present(
                    text, "No build required", "success", actions=("installation", "expand")
                )
            else:
                blocker = plain(error.detail)
                if build:
                    missing_base = any(step.kind == "pull-base" for step in review.steps)
                    if blocker.startswith("Offline:") and missing_base:
                        blocker = "The pinned base is missing and offline mode blocks the pull"
                if framed:
                    text = f"Blocked: {blocker}\n{text}".rstrip("\n")
                self.present(text, blocker, "warning", actions=("expand",))
            return
        hint = self.instance_panel.hint if self.instance_panel else "No work submitted"
        self.present(
            text,
            "Review changed / decide again" if self.changes else hint,
            "warning" if self.changes else "normal",
            actions=(self.action, "expand"),
        )

    def decision_content(
        self,
        review: Review,
        panels: DecisionPanels | StartPanels,
        caption: str,
        hint: str,
        notices: list[str],
        /,
    ) -> str | Text:
        self.build_decision.show_decision(panels, caption, hint)
        self.build_decision.display = True
        if self.action == "prepare" and preparation_target(review):
            return preparation_notices(review, notices)
        return "\n".join(notices)

    def dispatch(self, item: Action) -> None:
        if not self.active or not item.availability(self.context):
            return
        if item.command == "back" and self.details_return is not None:
            self.toggle_decision_details()
            return
        if item.command == "refresh":
            self.start_notice = StartNotice()
        if item.id == "review.outcome" and self.progress:
            review_start_outcome(self, item, self.progress)
            return
        if item.destination == "cancel":
            self.review_cancellation(item)
            return
        if (
            self.receipt
            and self.progress
            and (item.command == "expand" or (item.command == "back" and self.progress_details))
        ):
            self.progress_details = not self.progress_details
            self.viewport.scroll_home(animate=False, immediate=True)
            self.show_progress(self.progress)
            return
        if item.context != "review state":
            if item.command == "back" and self.receipt:
                self.finish_receipt()
            super().dispatch(item)
            return
        if self.bar.layout_result.blocked:
            return
        if item.command == "check" and self.saved_attempt and (recovery := self.commands.recovery):
            self.check_saved(recovery, self.saved_attempt)
            return
        if item.id == "review.review_start" and self.review_start and self.progress:
            if self.can_review_start(self.progress):
                self.open_controls(self.review_start())
            return
        if item.id == "review.instance" and self.start_progress and self.start_progress.launch:
            open_instance(self, self.commands, self.start_progress.launch)
            return
        if item.id == "review.installation":
            self.open_installation()
            return
        if item.destination == "job" and self.progress is not None:
            self.read_progress(open_detail=True)
            return
        attempt = self.submission
        if not attempt:
            return
        if item.command == "expand":
            if self.build_decision.display or self.instance_panel or self.details_return:
                self.toggle_decision_details()
            else:
                self.evidence.display = not self.evidence.display
                self.set_focus(self.viewport)
                self.viewport.scroll_to(y=0, animate=False)
        elif item.command == "changes":
            self.changes_seen = True
            if self.build_decision.display:
                self.toggle_decision_details()
            else:
                focus = self.bar.buttons[0] if self.instance else self.viewport
                self.set_focus(focus, scroll_visible=False)
                self.show_review(attempt.review)
        elif item.command == self.action:
            self.approve(attempt)
        elif item.command == "check" and not attempt.sending:
            if self.commands.unanswered.get(self.intent) is not attempt:
                self.submission = None
                self.reload()
                return
            self.present(
                submission_identity(attempt.review.store, attempt.id), "Checking submission…"
            )
            self.reads.start(
                lambda: self.commands.check_submission(attempt),
                lambda result: self.checked(attempt, result),
            )

    def finish_receipt(self) -> None:
        attempt = self.saved_attempt or (self.submission.durable if self.submission else None)
        acknowledge(self.app, self.commands.recovery, attempt)

    def approve(self, attempt: Submission) -> None:
        if (
            self.details_return is not None
            or self.receipt
            or self.intent in self.commands.unanswered
        ):
            return
        if (
            (self.action != "build" and self.build_decision.display) or self.instance_panel
        ) and self.decision_overflows():
            self.set_focus(self.bar.buttons[0], scroll_visible=False)
            self.bar.present(self.context, _DECISION_NEEDS_ROOM, "warning")
            return
        self.reads.stop()
        self.commands.unanswered[self.intent] = attempt
        attempt.sending = True
        self.set_focus(self.viewport)
        self.show_unknown()
        self.app.run_worker(self.submit(attempt), group="admissions")

    async def send(self, attempt: Submission) -> Review | Receipt:
        return await asyncio.to_thread(self.commands.submit, self.intent, attempt)

    async def submit(self, attempt: Submission) -> None:
        try:
            result: Review | Receipt | Problem = await self.send(attempt)
        except Problem as error:
            result = error
        except OSError:
            result = Problem(Reason.UNCERTAIN, "Response lost")
        finally:
            attempt.sending = False
        if not self.is_mounted or not self.active:
            if (
                self.commands.recovery
                and attempt.durable is None
                and self.commands.unanswered.get(self.intent) is attempt
            ):
                del self.commands.unanswered[self.intent]
            screen = self.app.screen
            if isinstance(screen, ReviewScreen) and screen.intent == self.intent:
                screen.reload()
            return
        if self.commands.unanswered.get(self.intent) is not attempt:
            self.reload()
            return
        if isinstance(result, Review):
            self.absent_attempt = None
            del self.commands.unanswered[self.intent]
            if self.scope[1] in ("instances.start", "runtimes.build"):
                self.reload()
            else:
                self.show_review(result)
        elif isinstance(result, Problem) and result.reason in REFUSALS:
            self.absent_attempt = self.submission = None
            del self.commands.unanswered[self.intent]
            if self.action == "start":
                self.start_blocked(result)
                return
            self.present(explain(result), "Not admitted / refresh to review", "failed")
        else:
            self.checked(attempt, result)

    def show_unknown(self, error: str = "") -> None:
        attempt = self.commands.unanswered[self.intent]
        self.reset_decision_view()
        self.viewport.scroll_to(y=0, animate=False)
        self.present(
            plain(f"{attempt.review.operation}: {attempt.review.target}")
            + "\n"
            + submission_identity(attempt.review.store, attempt.id)
            + f"\nWork may be active. Check before retrying.\n{error}",
            "Submitting…" if attempt.sending else "Submission unknown",
            "warning",
            actions=() if attempt.sending else ("check",),
        )

    def checked(self, attempt: Submission, result: Receipt | Problem | None) -> None:
        if not self.active:
            return
        if self.commands.unanswered.get(self.intent) is not attempt:
            if self.submission is attempt:
                self.submission = None
            self.reload()
            return
        if isinstance(result, StaleSubmission):
            del self.commands.unanswered[self.intent]
            self.submission = self.absent_attempt = None
            self.reload()
        elif isinstance(result, Problem):
            self.show_unknown(explain(result))
        elif result is None:
            del self.commands.unanswered[self.intent]
            self.absent_attempt = attempt.durable
            self.reload()
        elif not attempt.matches(result):
            self.show_unknown("Receipt identity changed")
        else:
            del self.commands.unanswered[self.intent]
            self.show_receipt(attempt.review, result)

    def show_receipt(self, review: Review | None, receipt: Receipt) -> None:
        self.receipt = receipt
        self.receipt_target = plain(
            f"{review.operation}: {review.target}" if review else "Original submission"
        )
        self.evidence.display = False
        self.viewport.scroll_to(y=0, animate=False)
        self.set_focus(self.bar.buttons[0], scroll_visible=False)
        if receipt.history_cleared:
            self.show_progress(receipt)
        else:
            self.present(self.receipt_identity(receipt), "Admitted / reading details…", "active")
            self.read_progress()

    def receipt_identity(self, receipt: Receipt) -> str:
        return "\n".join(
            (
                self.receipt_target,
                submission_identity(receipt.store, receipt.submission_id),
                plain(f"Job: {receipt.job_id} / {receipt.disposition}"),
            )
        )

    def open_installation(self) -> None:
        receipt, resolve, attempt = self.receipt, self.installation, self.submission
        if not resolve:
            return
        focus = self.focused

        if receipt and (not self.progress or self.progress.state != JobState.SUCCEEDED):
            return
        review = attempt.review if attempt else None
        if not receipt and (not review or review.steps or review.blockers):
            return

        def query() -> str:
            if receipt:
                result = self.commands.receipt_job(receipt)
                if isinstance(result, Receipt):
                    raise Problem(Reason.CHANGED, "Build history cleared")
                return resolve(result.review, result)
            if review:
                return resolve(review, None)
            raise Problem(Reason.CHANGED, "Build review unavailable")

        self.reads.stop()
        self.app.push_screen(
            InstallationDetails(self.reads, self.offline, query),
            lambda _: self.set_focus(focus),
        )

    def show_instance_heading(self, row: Row, panel: InstancePanel) -> None:
        observed = dict(row.details)
        target = plain(f"{row.label}  ·  {observed.get('served_id', 'unknown')}")
        self.build_heading.show_target(target, panel.state, detail=plain(row.summary))
        theme = self.app.current_theme
        color = {"failed": theme.error, "success": theme.success, "warning": theme.warning}
        self.instance_caption.update(
            Text(panel.caption, color.get(panel.tone, theme.secondary) or "")
        )
        self.build_heading.badge.update(Text(panel.state, color.get(panel.tone) or ""))

    def show_instance_panel(self, row: Row, panel: InstancePanel) -> str:
        self.instance_panel = panel
        self.show_instance_heading(row, panel)
        return "\n\n".join(panel.rows)

    def progress_actions(self, job: Job, *actions: str) -> tuple[str, ...]:
        identity = job.review.store, job.id
        if identity not in self.commands.pending and "cancel" in eligible(job, self.offline):
            return (*actions, "cancel")
        return actions

    def show_build_progress(self, receipt: Receipt, job: Job) -> None:
        identity = receipt.store, receipt.job_id
        local = self.commands.running_here == identity
        success = job.state == JobState.SUCCEEDED
        actions = ["job", "expand"]
        if success:
            hint = "Build finished. View installation to check the image."
            if self.installation:
                actions.append("installation")
        else:
            hint = (
                "Keep the launcher open. Back hides progress; Quit is unavailable."
                if local
                else "Running outside this session. Back hides progress."
            )
            if job.state == JobState.CANCELLING:
                hint = job_status(job)
        text = ""
        if self.progress_details:
            self.build_heading.show_target(
                f"Build {self.subject}",
                job_status(job).partition(" / ")[0],
                detail=self.build_detail,
            )
            text = job_text(job, time.time(), expanded=True, receipt=receipt)
            actions.append("progress_details")
        else:
            self.add_class("-progress")
            self.viewport.display = False
            self.progress_panel.show_job(
                job, time.time(), f"Build {self.subject}", self.build_detail, local=local
            )
        if self.cancel_notice and self.progress_details:
            text = f"{self.cancel_notice[1]}\n{text}"
        self.present(text, hint, actions=self.progress_actions(job, *actions))

    def show_preparation_progress(self, receipt: Receipt, job: Job, title: str) -> None:
        if self.progress_details:
            self.build_heading.show_target(title, job.state.value.capitalize())
            self.present(
                (f"{self.cancel_notice[1]}\n" if self.cancel_notice else "")
                + job_text(job, time.time(), expanded=True, receipt=receipt),
                "Read only. Back returns to progress.",
                actions=("job", "expand", "progress_details"),
            )
            return
        self.add_class("-progress")
        self.viewport.display = False
        local = self.commands.running_here == (receipt.store, receipt.job_id)
        self.progress_panel.show_job(job, time.time(), title, "", local=local)
        hint = job_status(job)
        if job.state == JobState.RUNNING:
            hint = (
                "Keep the launcher open. Back only closes progress."
                if local
                else "Back only closes progress. Preparation continues while the worker runs."
            )
        actions = ["job", "expand"]
        if self.can_review_start(job):
            actions.append("review_start")
        self.present("", hint, actions=self.progress_actions(job, *actions))

    def can_review_start(self, job: Job) -> bool:
        if not self.review_start or not self.guard or job.state != JobState.SUCCEEDED:
            return False
        try:
            self.guard(job.review)
        except Problem:
            return False
        return True

    def review_cancellation(self, item: Action) -> None:
        receipt, expected = self.receipt, self.progress
        if not receipt or not expected or self.pending:
            return
        identity = receipt.store, receipt.job_id

        def decide(latest: Job | Receipt | Problem) -> None:
            if not self.active or self.receipt != receipt or self.progress != expected:
                return
            if latest != expected or identity in self.commands.pending:
                self.cancel_notice = (latest, "Job changed before confirmation. Check its state.")
                self.after_cancellation(latest)
                return
            local = self.commands.running_here == identity
            label = (
                f"Build {self.subject} {self.build_detail}".strip()
                if self.action == "build"
                else ""
            )
            self.app.push_screen(job_decision(item, expected, local=local, label=label), confirm)

        def confirm(result: Result | None) -> None:
            if not self.active or self.receipt != receipt or self.progress != expected:
                return
            if (
                not result
                or result.action.id != "cancel.confirm"
                or identity in self.commands.pending
                or "cancel" not in eligible(expected, self.offline)
            ):
                self.reload()
                return
            self.reads.stop()
            self.pending = True
            self.commands.pending.add(identity)
            self.present("", "Request in progress…")
            self.app.run_worker(self.cancel_job(receipt, expected), group="job-commands")

        self.cancel_notice = None
        self.reads.start(lambda: self.commands.receipt_job(receipt), decide, manual=True)

    async def cancel_job(self, receipt: Receipt, expected: Job) -> None:
        target = Target(receipt.store, receipt.job_id, "")
        try:
            observed: Job | Receipt | Problem
            try:
                observed = await asyncio.to_thread(
                    self.commands.execute, "cancel", target, expected, self.offline
                )
                if observed.review.digest != receipt.digest:
                    raise Problem(Reason.CHANGED, "Job no longer matches the submission receipt")
            except Problem as error:
                try:
                    observed = await asyncio.to_thread(self.commands.receipt_job, receipt)
                except Problem as unavailable:
                    observed = unavailable
                notice = (
                    unrecorded_cancellation(observed)
                    if error.reason == Reason.CHANGED and observed != expected
                    else explain(error)
                )
                self.cancel_notice = observed, notice
            else:
                if not observed.cancel_requested:
                    self.cancel_notice = observed, unrecorded_cancellation(observed)
        finally:
            self.pending = False
            self.commands.pending.discard((receipt.store, receipt.job_id))
        if self.is_mounted and self.active and self.receipt == receipt:
            self.after_cancellation(observed)

    def after_cancellation(self, result: Job | Receipt | Problem) -> None:
        if isinstance(result, Job) and result.review.operation == "instances.start":
            self.read_progress(manual=True)
        else:
            self.show_progress(result)

    def show_start_progress(self, receipt: Receipt, progress: StartProgress) -> None:
        job = progress.job
        if self.progress_details:
            self.build_heading.show_target(progress.target, progress.state)
            self.present(
                job_text(job, time.time(), expanded=True, receipt=receipt),
                "Read only. Back returns to progress.",
                actions=("job", "expand", "progress_details"),
            )
            return
        self.add_class("-progress")
        self.viewport.display = False
        local = self.commands.running_here == (receipt.store, receipt.job_id)
        self.progress_panel.show_start(progress, local=local)
        actions = ("job", "expand", *progress.instance_actions)
        if self.commands.can_check_outcome(job, self.offline):
            actions += ("outcome",)
        self.present(
            "",
            progress.hint,
            interactive=progress.interactive,
            actions=self.progress_actions(job, *actions),
        )
        if progress.state == "Ready" and not self.ready_focused:
            self.ready_focused = True
            self.set_focus(self.query_one("#review-job"), scroll_visible=False)

    def read_progress(self, *, manual: bool = False, open_detail: bool = False) -> None:
        receipt = self.receipt
        if not self.active or self.pending or receipt is None or receipt.history_cleared:
            return
        focus = self.focused

        def query() -> Job | Receipt | StartProgress:
            result = self.commands.receipt_job(receipt)
            if isinstance(result, Job) and result.review.operation == "instances.start":
                return observe_start(result, self.commands)
            return result

        def apply(result: Job | Receipt | StartProgress | Problem) -> None:
            if not self.active or self.receipt != receipt:
                return
            self.start_progress = result if isinstance(result, StartProgress) else None
            current = result.job if isinstance(result, StartProgress) else result
            self.show_progress(current)
            if open_detail and isinstance(current, Job):
                open_receipted_job(self, self.commands, receipt, focus)

        self.reads.start(query, apply, manual=manual)

    def show_progress(self, result: Job | Receipt | Problem) -> None:
        receipt = self.receipt
        if receipt is None:
            return
        if self.cancel_notice and self.cancel_notice[0] != result:
            self.cancel_notice = None
        notice = self.cancel_notice[1] + "\n" if self.cancel_notice else ""
        if outcome := self.start_notice.for_job(result):
            notice += outcome + "\n"
        self.progress_panel.notice.update(Text(notice.rstrip()))
        self.progress_panel.notice.display = bool(notice)
        self.progress_panel.display = False
        self.viewport.display = True
        self.remove_class("-progress")
        self.instance_panel = None
        if not isinstance(result, Problem):
            self.progress = result if isinstance(result, Job) else None
        if not isinstance(result, Job):
            self.progress_details = False
        if isinstance(result, Receipt):
            self.receipt = result
            self.commands.cleared[result.store, result.digest] = result
            self.present(notice + self.receipt_identity(result), "History cleared", "success")
        elif isinstance(result, Problem):
            self.present(
                f"{notice}{self.receipt_identity(receipt)}\n{explain(result)}",
                "Admitted / job details unavailable",
                "warning",
            )
        else:
            guidance = notice + "Back closes progress. View job for available actions."
            build = self.action == "build"
            tone = "normal" if result.state.terminal else "active"
            if self.instance and (result.review.operation, result.review.target) == self.scope[1:]:
                local = self.commands.running_here == (receipt.store, receipt.job_id)
                panel = instance_progress(self.instance, result, local=local)
                if self.progress_details:
                    self.show_instance_heading(self.instance, panel)
                    self.present(
                        notice + job_text(result, time.time(), expanded=True, receipt=receipt),
                        "Read only. Back returns to progress.",
                        actions=("job", "expand", "progress_details"),
                    )
                else:
                    self.present(
                        notice + self.show_instance_panel(self.instance, panel),
                        panel.hint,
                        panel.tone,
                        actions=self.progress_actions(result, "job", "expand"),
                    )
                self.reads.schedule(self.polling)
                return
            if self.start_progress and self.start_progress.job == result:
                self.show_start_progress(receipt, self.start_progress)
                self.reads.schedule(self.polling)
                return
            if self.action == "prepare" and (title := preparation_target(result.review)):
                self.show_preparation_progress(receipt, result, title)
                self.reads.schedule(self.polling)
                return
            if build and result.state in (
                JobState.RUNNING,
                JobState.CANCELLING,
                JobState.SUCCEEDED,
            ):
                self.show_build_progress(receipt, result)
                self.reads.schedule(self.polling)
                return
            self.progress_details = False
            if build:
                if self.commands.running_here == (receipt.store, receipt.job_id):
                    guidance = f"This build uses this session. Keep the launcher open.\n{guidance}"
                elif result.state == JobState.RUNNING:
                    guidance = f"This build is running outside this session.\n{guidance}"
                tone = {
                    JobState.SUCCEEDED: "success",
                    JobState.FAILED: "failed",
                    JobState.BLOCKED: "warning",
                    JobState.UNCERTAIN: "warning",
                }.get(result.state, tone)
            self.present(
                job_text(
                    result,
                    time.time(),
                    expanded=False,
                    guidance=guidance,
                    receipt=receipt,
                    subject=f"{self.subject}   {self.build_detail}".rstrip() if build else "",
                ),
                job_status(result),
                tone,
                actions=self.progress_actions(
                    result,
                    *(
                        ("installation", "job")
                        if self.installation and result.state == JobState.SUCCEEDED
                        else ("job",)
                    ),
                ),
            )
        self.reads.schedule(self.polling)
