"""Inspect an admitted job without taking ownership of its execution."""

import asyncio
import time
from collections.abc import Callable
from dataclasses import dataclass
from itertools import pairwise
from typing import TYPE_CHECKING

from rich.text import Text
from textual.app import ComposeResult
from textual.containers import Vertical, VerticalScroll
from textual.widget import Widget
from textual.widgets import Static

from llm_recipes.application.contracts import Job, JobState, Receipt, Workspace
from llm_recipes.application.jobs import can_run_docker_job_here
from llm_recipes.application.models.importing import IMPORT
from llm_recipes.domain.contracts import Problem, Reason, Review
from llm_recipes.tui.components.bar import ActionButton
from llm_recipes.tui.components.inventory import Target, plain, runtime_family_label
from llm_recipes.tui.navigation.controls import ControlsOrigin, ControlsOverlay
from llm_recipes.tui.navigation.dialogs import Decision, Result
from llm_recipes.tui.navigation.registry import DECISIONS, Action
from llm_recipes.tui.observations.inspection import Inspection, bindings
from llm_recipes.tui.observations.reads import Reads, explain
from llm_recipes.tui.reviews.presentation import preparation_target
from llm_recipes.tui.workspaces.jobs.commands import JobCommands, checked, eligible
from llm_recipes.tui.workspaces.jobs.launch import StartProgress, observe_start, open_instance
from llm_recipes.tui.workspaces.jobs.presentation import (
    STATUS,
    job_text,
    receipt_text,
    report_target,
)
from llm_recipes.tui.workspaces.jobs.progress import BuildProgress

if TYPE_CHECKING:
    from llm_recipes.tui.reviews.view import ReviewScreen

_DECISION_CHANGED = "Job changed before confirmation. Check its current state."
_CANCELLATION_FINISHED = "Already finished. No cancellation requested."
_CANCELLATION_NOT_RECORDED = "This cancellation request was not recorded."


@dataclass(frozen=True, slots=True)
class _DecisionChange:
    previous_state: JobState
    cancellation: bool


def unrecorded_cancellation(job: Job | Receipt | Problem) -> str:
    if not isinstance(job, Job):
        return _CANCELLATION_NOT_RECORDED
    if job.cancel_requested:
        return f"Job changed. {_CANCELLATION_NOT_RECORDED}"
    if job.state.terminal:
        return _CANCELLATION_FINISHED
    return "Job changed. No cancellation requested."


def job_decision(item: Action, expected: Job, *, local: bool, label: str = "") -> Decision:
    cancel = item.destination == "cancel"
    build = expected.review.operation == "runtimes.build"
    question = f"Cancel this {'build' if build else 'Job'}?" if cancel else "Reconcile this Job?"
    effects = (
        "Completed effects remain. Wait for confirmed stop."
        if cancel
        else "Check ownership and record confirmed effects. This does not retry work."
    )
    if cancel and expected.state == JobState.RUNNING:
        stages = {
            step.kind: progress.state
            for step, progress in zip(expected.review.steps, expected.progress, strict=False)
        }
        if build and stages.get("pull-base") == "running":
            effects += "\nThe current download may finish."
        else:
            effects += "\nWork already in progress may finish before cancellation takes effect."
        if build and stages.get("register-packaged-bundle") == "succeeded":
            effects += "\nThe package registration remains."
        if build and "unstarted" in stages.values():
            effects += "\nCancellation leaves unstarted build steps unstarted."
    if cancel and local:
        effects += "\nA running Docker command may continue until it returns or times out."
    outcome = (
        item.destination == "reconcile"
        and expected.review.operation == "instances.start"
        and expected.state == JobState.UNCERTAIN
    )
    if outcome:
        facts = dict(expected.review.facts)
        name = facts.get("profile_name", expected.review.target)
        label = plain(f"{name}  ·  r{facts.get('profile_revision', '?')}")
        question = "Check the Start outcome?"
        effects = (
            "Inspect the recorded creation and save confirmed effects. "
            "This does not create or start another container.\n\n"
            + plain(f"Host: {facts.get('daemon', '?')} / Local port: {facts.get('port', '?')}")
        )
    target = plain(f"{expected.review.operation}: {expected.review.target}")
    return Decision(
        item.destination,
        target=label or target,
        state="Confirm",
        question=question,
        effects="\n".join(
            (
                effects,
                target,
                plain(f"Job: {expected.id} / Revision: {expected.revision}"),
                f"State: {expected.state.value}",
                plain(f"Store: {expected.review.store}"),
            )
        ),
        hint="Back leaves the Job unchanged.",
        actions=("outcome",) if outcome else (),
    )


@dataclass(frozen=True, slots=True)
class StartNotice:
    message: str = ""
    job: Job | None = None

    def for_job(self, observed: Job | Receipt | Problem) -> str:
        return self.message if self.job is None or self.job == observed else ""


def review_start_outcome(screen: JobDetail | ReviewScreen, item: Action, expected: Job) -> None:
    """Bind both Start recovery entry points to the same decision and pending command."""
    commands, receipt = screen.commands, screen.receipt
    target = Target(expected.review.store, expected.id, "")
    identity = target.store, target.key

    def current() -> bool:
        job = screen.job if isinstance(screen, JobDetail) else screen.progress
        return (
            screen.active and not screen.pending and screen.receipt == receipt and job == expected
        )

    def inspect() -> Job | Receipt:
        return commands.receipt_job(receipt) if receipt else commands.inspect(target)

    def decide(latest: Job | Receipt | Problem) -> None:
        if not current() or item.availability(screen.context) is not True:
            return
        if latest != expected or not commands.can_check_outcome(expected, screen.offline):
            screen.start_notice = StartNotice(
                explain(latest) if isinstance(latest, Problem) else _DECISION_CHANGED,
                latest if isinstance(latest, Job) else expected,
            )
            screen.reload(manual=True)
            return
        screen.app.push_screen(job_decision(item, expected, local=False), confirm)

    def confirm(result: Result | None) -> None:
        if not current():
            return
        if not result or result.action.id != "reconcile.confirm":
            screen.reload(manual=True)
            return
        if not commands.can_check_outcome(expected, screen.offline):
            screen.start_notice = StartNotice("Job already in progress. Check its state.", expected)
            screen.reload(manual=True)
            return
        screen.reads.stop()
        screen.pending = True
        commands.pending.add(identity)
        screen.start_notice = StartNotice()
        screen.present("Checking the original Start…", "Outcome check in progress…")
        screen.app.run_worker(execute(), group="job-commands")

    async def execute() -> None:
        try:
            result = await asyncio.to_thread(
                commands.execute, "reconcile", target, expected, screen.offline
            )
            if result.state == JobState.UNCERTAIN:
                screen.start_notice = StartNotice(
                    "Outcome still unknown. The port stays reserved.", result
                )
        except Problem as error:
            screen.start_notice = StartNotice(
                explain(error), None if error.reason == Reason.CHANGED else expected
            )
        finally:
            screen.pending = False
            commands.pending.discard(identity)
        if screen.is_mounted and current():
            screen.reload(manual=True)

    if current() and commands.can_check_outcome(expected, screen.offline):
        screen.reads.start(inspect, decide, manual=True)


class JobDetail(Inspection[Job | Receipt | StartProgress]):
    BINDINGS = bindings("job")

    def __init__(
        self,
        reads: Reads,
        commands: JobCommands,
        target: Target,
        offline: bool,
        *,
        screen_id: str | None = None,
        expected_digest: str = "",
        receipt: Receipt | None = None,
    ) -> None:
        super().__init__(
            "job", reads, offline, self.inspect_detail, self.show_job, screen_id=screen_id
        )
        self.commands = commands
        self.target = target
        self.identity = (target.store, target.key)
        self.expected_digest = expected_digest
        self.receipt = receipt
        self.job: Job | None = None
        self.start_progress: StartProgress | None = None
        self.start_notice = StartNotice()
        self.expanded = False
        self.outcome: tuple[Job, str | Problem | _DecisionChange] | None = None
        self.access: tuple[Job, Problem | None] | None = None
        self.progress_panel = BuildProgress("Jobs")
        self.viewport = VerticalScroll(self.body)

    def compose(self) -> ComposeResult:
        with Vertical(classes="dialog"):
            yield Static("Job", classes="title")
            yield self.progress_panel
            yield self.viewport
            yield self.bar

    def present_bar(self) -> None:
        job = self.job
        build = job is not None and job.review.operation == "runtimes.build"
        prepare = preparation_target(job.review) if job is not None else None
        framed = (
            job is not None
            and not self.expanded
            and (
                not (self.outcome and self.outcome[0] == job)
                or (self.start_progress is not None and job.state == JobState.SUCCEEDED)
            )
            and "steps" in self.context.actions
            and (
                (
                    build
                    and job.state in (JobState.RUNNING, JobState.CANCELLING)
                    and self.tone == "active"
                )
                or (prepare is not None and self.message == STATUS[job.state])
                or (
                    self.start_progress is not None
                    and not self.access
                    and not self.session_problem(job)
                )
            )
        )
        entering_progress = framed and not self.progress_panel.display
        self.set_class(framed, "-progress")
        self.bar.set_class(framed, "-frame")
        self.viewport.display = not framed
        self.progress_panel.display = framed
        if not framed or job is None:
            super().present_bar()
            return
        local = self.commands.running_here == self.identity
        if self.start_progress:
            self.progress_panel.show_start(self.start_progress, local=local)
            hint = self.message if self.tone == "failed" else self.start_progress.hint
            self.bar.present(self.context, hint, self.tone)
            if self.focused is None or (
                entering_progress and not isinstance(self.focused, ActionButton)
            ):
                self.set_focus(self.bar.buttons[0], scroll_visible=False)
            return
        self.progress_panel.show_job(
            job,
            time.time(),
            prepare or f"Build {job.review.target}",
            f"Job: {job.id}" if build else "",
            local=local,
        )
        hint = self.message
        if job.state == JobState.RUNNING:
            hint = (
                "Keep the launcher open. Back hides progress; Quit is unavailable."
                if local
                else "Running outside this session. Back hides progress."
            )
        self.bar.present(self.context, hint, self.tone if prepare else "normal")
        if prepare and self.focused is None:
            self.set_focus(self.bar.buttons[0], scroll_visible=False)

    @property
    def controls_origin(self) -> ControlsOrigin:
        job = self.job
        target = f"Job {self.target.key}"
        if job:
            target = f"{target} · {job.review.target}"
        state = STATUS[job.state] if job else self.message
        return ControlsOrigin(target, state, "Job commands")

    def inspect_job(self) -> Job | Receipt:
        if self.receipt:
            return self.commands.receipt_job(self.receipt)
        job = self.commands.inspect(self.target)
        if self.expected_digest and job.review.digest != self.expected_digest:
            raise Problem(Reason.CHANGED, "Job no longer matches the selected target")
        return job

    def inspect_detail(self) -> Job | Receipt | StartProgress:
        job = self.inspect_job()
        if isinstance(job, Job) and job.review.operation == "instances.start":
            return observe_start(job, self.commands)
        return job

    @property
    def polling(self) -> bool:
        return (
            self.job is not None
            and not self.pending
            and (
                not self.job.state.terminal
                or bool(self.start_progress and self.start_progress.poll)
            )
        )

    def receive(self, result: Job | Receipt | StartProgress | Problem) -> None:
        if not self.active:
            return
        if isinstance(result, Problem):
            self.show_unavailable_detail(result)
        else:
            self.show_job(result)

    def show_unavailable_detail(self, result: Receipt | Problem, *, note: str = "") -> None:
        self.job = self.access = self.start_progress = None
        lines = [note] if note else []
        if isinstance(result, Receipt):
            lines.extend((receipt_text(result), plain(result.disposition)))
            self.present("\n".join(lines), "History cleared")
        else:
            if self.receipt:
                lines.append(receipt_text(self.receipt))
            lines.append(explain(result))
            self.present(
                "\n".join(lines),
                "Inspection unavailable",
                "failed",
                interactive=result.reason == Reason.INTERACTIVE,
            )
        self.reads.schedule(False)

    def show_job(self, job: Job | Receipt | StartProgress) -> None:
        self.start_progress = job if isinstance(job, StartProgress) else None
        if isinstance(job, StartProgress):
            job = job.job
        if isinstance(job, Receipt):
            self.show_unavailable_detail(job)
            return
        self.job = job
        if self.access and self.access[0] != job:
            self.access = None
        actions = eligible(job, self.offline) if self.identity not in self.commands.pending else ()
        if self.commands.can_check_outcome(job, self.offline):
            actions += ("outcome",)
        if self.start_progress:
            actions += self.start_progress.instance_actions
        if self.commands.performance and report_target(job):
            actions += ("results",)
        status = STATUS[job.state]
        guidance = ""
        disabled_reasons: tuple[tuple[str, str], ...] = ()
        if self.commands.running_here is not None:
            disabled_reasons = (("job.quit", "Wait for the in-session Job before quitting."),)
        failure = self.session_problem(job) or (self.access[1] if self.access else None)
        if self.commands.running_here == self.identity:
            actions = tuple(action for action in actions if action == "cancel")
            disabled_reasons += (("job.run_here", "This Job is already running in this session."),)
            guidance = (
                "Keep the launcher open. Back only closes this view. "
                "Cancel job requests cancellation; a running Docker command may continue."
            )
            if job.state == JobState.QUEUED:
                status = "Starting in this session / checking the approval"
        elif (
            job.state == JobState.BLOCKED
            and job.review.operation == IMPORT
            and "resume_queued" in actions
        ):
            guidance = (
                "Continue this import with Resume queued job. "
                "The launcher verifies the remaining files before transferring them."
            )
        elif "resume_queued" in actions:
            guidance = "Wait for normal execution. Detached work can continue after Quit."
            if self.can_check_access(job):
                if self.access == (job, None):
                    actions += ("run_here",)
                    guidance += "\nDocker access checked. Choose Run in this session to take over."
                elif self.can_authenticate(job):
                    actions += ("reauthenticate",)
                    guidance += "\nAuthenticate Docker, then choose whether to run here."
                else:
                    actions += ("check_access",)
                    guidance += "\nCheck session access before running here."
            elif self.commands.running_here is not None:
                guidance += " Another in-session job is active."
        last = self.outcome[1] if self.outcome and self.outcome[0] == job else None
        if isinstance(last, Problem):
            failure = last
        outcome = last if isinstance(last, str) else explain(failure) if failure else ""
        body_note = _DECISION_CHANGED if isinstance(last, _DecisionChange) else outcome
        if notice := self.start_notice.for_job(job):
            body_note = "\n".join(filter(None, (notice, body_note)))
        if (
            isinstance(last, _DecisionChange)
            and last.cancellation
            and job.state.terminal
            and not job.cancel_requested
        ):
            body_note += f"\n{_CANCELLATION_FINISHED}"
        if self.start_progress:
            self.progress_panel.notice.update(Text(body_note))
            self.progress_panel.notice.display = bool(body_note)
        if body_note:
            guidance = f"{body_note}\n{guidance}" if guidance else body_note
        if failure:
            message, tone = explain(failure), "warning"
        elif job.state in (JobState.BLOCKED, JobState.UNCERTAIN):
            message, tone = status, "warning"
        elif job.state.terminal:
            message, tone = status, "normal"
        elif isinstance(last, _DecisionChange) and last.previous_state == job.state:
            message, tone = _DECISION_CHANGED, "warning"
        else:
            message, tone = status, "active"
        self.present(
            self.job_body(job, guidance=guidance),
            message,
            tone,
            actions=("steps", *actions),
            interactive=bool(self.start_progress and self.start_progress.interactive),
            disabled_reasons=disabled_reasons,
        )
        self.reads.schedule(self.polling)
        if (
            job.review.operation == "instances.start"
            and job.state == JobState.SUCCEEDED
            and not self.start_progress
        ):
            self.reload()

    def job_body(self, job: Job, *, guidance: str = "") -> str:
        return job_text(
            job, time.time(), expanded=self.expanded, guidance=guidance, receipt=self.receipt
        )

    def session_problem(self, job: Job) -> Problem | None:
        failure = self.commands.session_failure
        return failure[1] if failure and failure[0] == job else None

    def can_check_access(self, job: Job) -> bool:
        return (
            self.commands.check_access is not None
            and self.commands.run_here is not None
            and self.commands.running_here is None
            and not self.pending
            and can_run_docker_job_here(job, self.offline)
        )

    def can_authenticate(self, job: Job) -> bool:
        return (
            self.reads.authenticate is not None
            and self.commands.running_here is None
            and can_run_docker_job_here(job, self.offline)
            and self.access is not None
            and self.access[0] == job
            and self.access[1] is not None
            and self.access[1].reason == Reason.INTERACTIVE
        )

    def inspect_session_access(self, job: Job) -> Job:
        if (check := self.commands.check_access) is None:
            raise Problem(Reason.UNAVAILABLE, "Session access check unavailable")
        return checked(check(job), self.target)

    def check_session_access(self, job: Job) -> None:
        if not self.can_check_access(job):
            return
        self.outcome = self.access = self.commands.session_failure = None
        self.present(self.job_body(job), "Checking session access…")

        def apply(result: Job | Problem) -> None:
            if not self.active or self.job != job:
                return
            if isinstance(result, Problem):
                self.access = (job, result)
                self.show_job(job)
            else:
                if result == job:
                    self.access = (job, None)
                self.show_job(result)

        self.reads.start(lambda: self.inspect_session_access(job), apply)

    def dispatch(self, item: Action) -> None:
        if not self.active or not item.availability(self.context):
            return
        job = self.job
        if item.id == "job.reconcile" and job and "outcome" in self.context.actions:
            review_start_outcome(self, item, job)
            return
        if item.id == "job.results" and job and self.commands.performance:
            from llm_recipes.tui.workspaces.results import Results

            if target := report_target(job):
                self.reads.stop()
                screen = Results(self.reads, self.commands.performance, self.offline, target=target)
                self.app.push_screen(screen, self.restore)
            return
        if item.id == "job.instance" and self.start_progress and self.start_progress.launch:
            open_instance(self, self.commands, self.start_progress.launch)
            return
        if item.context != "eligible job" or job is None:
            if item.command == "refresh":
                self.outcome = None
                self.start_notice = StartNotice()
                self.access = None
                if job is not None and self.session_problem(job):
                    self.commands.session_failure = None
            super().dispatch(item)
        elif item.command == "steps":
            self.expanded = not self.expanded
            self.show_job(self.start_progress or job)
        elif item.command == "check_access":
            self.check_session_access(job)
        elif item.command == "run_here":
            self.start_in_session(job)
        elif item.destination == "review":
            from llm_recipes.tui.reviews.view import ReviewScreen, StartPreview
            from llm_recipes.tui.workspaces.profiles.launch import assess_start

            def preview_retry() -> Review | StartPreview:
                plan = self.commands.retry(self.target, job, self.offline)
                if plan.operation != "instances.start":
                    return plan
                profiles = self.commands.profiles
                if profiles is None:
                    raise Problem(Reason.UNAVAILABLE, "Cannot check profile capacity for Start")
                return assess_start(profiles, plan, profiles.profiles.get(plan.target))

            focus = self.focused
            self.reads.stop()
            review = ReviewScreen(
                self.reads,
                self.commands,
                self.target,
                self.offline,
                preview_retry,
                retry=job,
            )
            self.app.push_screen(review, lambda _: return_to_inspection(self, focus))
        elif item.destination in DECISIONS:
            self.reads.start(
                lambda: self.inspect_decision(job),
                lambda evidence: self.review_decision(item, job, evidence),
                manual=True,
            )
        else:
            self.request_command(item.command, job)

    def inspect_decision(self, expected: Job) -> tuple[Job | Receipt, str]:
        latest = self.inspect_job()
        if latest != expected or expected.review.operation != "runtimes.build":
            return latest, ""
        observations = self.commands.observations
        if not observations:
            return latest, ""
        try:
            inventory = observations.observe(Workspace.RUNTIMES)
        except Problem:
            # The label is supplementary; retain the original Job's exact identity.
            return latest, ""
        if not inventory.fresh or inventory.problem or inventory.store != expected.review.store:
            return latest, ""
        label = next(
            (
                f"Build {runtime_family_label(row.label)}  {version}"
                for row in inventory.rows
                for release, version in row.releases
                if release == expected.review.target
            ),
            "",
        )
        return latest, label

    def review_decision(
        self, item: Action, expected: Job, evidence: tuple[Job | Receipt, str] | Problem
    ) -> None:
        latest, label = (evidence, "") if isinstance(evidence, Problem) else evidence
        if not self.active or self.job != expected:
            return
        if latest != expected:
            if isinstance(latest, Job):
                self.outcome = (
                    latest,
                    _DecisionChange(expected.state, item.destination == "cancel"),
                )
            self.receive(latest)
            return
        if item.availability(self.context) is not True:
            return
        self.app.push_screen(
            job_decision(
                item, expected, local=self.commands.running_here == self.identity, label=label
            ),
            lambda result: self.confirm(expected, result),
        )

    def note_unrecorded_cancellation(self, job: Job) -> None:
        self.outcome = (job, unrecorded_cancellation(job))

    def show_cancel_refusal(
        self, expected: Job, refusal: Problem, latest: Job | Receipt | Problem
    ) -> None:
        if not self.active:
            return
        if not isinstance(latest, Job):
            self.show_unavailable_detail(latest, note=_CANCELLATION_NOT_RECORDED)
            return
        if latest == expected:
            self.outcome = (latest, refusal)
        else:
            self.note_unrecorded_cancellation(latest)
        self.show_job(latest)

    def confirm(self, expected: Job, result: Result | None) -> None:
        if result and self.job == expected:
            self.request_command(result.action.command, expected)
        else:
            self.reload()

    def start_in_session(self, job: Job) -> None:
        run = self.commands.run_here
        if (
            not self.active
            or self.identity in self.commands.pending
            or not self.can_check_access(job)
            or self.access != (job, None)
            or run is None
        ):
            return
        self.reads.stop()
        self.commands.session_job = job
        self.commands.session_failure = None
        self.outcome = self.access = None
        self.show_job(job)
        self.app.run_worker(self.run_in_session(run, job), group="job-session")

    async def run_in_session(self, run: Callable[[Job], Job], job: Job) -> None:
        work = asyncio.create_task(asyncio.to_thread(run, job))
        finished: Job | None = None
        try:
            try:
                finished = await asyncio.shield(work)
            except asyncio.CancelledError:
                # Cancelling the UI task does not stop the journaled execution.
                await work
                raise
        except Problem as error:
            self.commands.session_failure = (job, error)
        finally:
            self.commands.session_job = None
        screen = self.app.screen
        if isinstance(screen, JobDetail):
            screen.reload()
        for origin, overlay in pairwise(self.app.screen_stack):
            if isinstance(origin, JobDetail) and isinstance(overlay, ControlsOverlay):
                latest = finished if origin.identity == self.identity and finished else origin.job
                if latest is not None:
                    origin.show_job(latest)
                overlay.update_origin(
                    origin.controls_origin, origin.context, origin.bar.layout_result.overflow
                )

    def inspect_action_target(self) -> Job:
        job = self.inspect_job()
        if isinstance(job, Receipt):
            raise Problem(Reason.MISSING, "Job history cleared")
        return job

    async def authenticate_job(self, expected: Job) -> Job:
        latest = await asyncio.to_thread(self.inspect_action_target)
        if not self.active or latest != expected or not self.can_authenticate(latest):
            return latest
        error = self.reads.challenge()
        if error:
            self.access = None
            latest = await asyncio.to_thread(self.inspect_action_target)
            if latest == expected:
                self.outcome = (latest, error)
            return latest
        latest = await asyncio.to_thread(self.inspect_session_access, expected)
        if latest == expected:
            self.access = (latest, None)
        return latest

    def request_command(self, action: str, job: Job) -> None:
        if (
            not self.active
            or self.identity in self.commands.pending
            or (action != "reauthenticate" and action not in eligible(job, self.offline))
            or (action == "reauthenticate" and not self.can_authenticate(job))
            or (self.commands.running_here == self.identity and action != "cancel")
        ):
            return
        focus = self.focused if action == "reauthenticate" else None
        self.reads.stop()
        self.pending = True
        self.commands.pending.add(self.identity)
        self.outcome = None
        self.present(self.job_body(job), "Request in progress…")
        self.app.run_worker(self.run_command(action, job, focus), group="job-commands")

    async def run_command(self, action: str, job: Job, focus: Widget | None) -> None:
        try:
            result: Job | Problem
            if action == "reauthenticate":
                result = await self.authenticate_job(job)
            else:
                result = await asyncio.to_thread(
                    self.commands.execute, action, self.target, job, self.offline
                )
        except Problem as error:
            result = error
            if action == "reauthenticate":
                self.access = (job, error)
        finally:
            self.pending = False
            self.commands.pending.discard(self.identity)
        if not self.is_mounted or not self.active:
            return
        if isinstance(result, Problem):
            message = explain(result)
            self.outcome = (job, result)
            self.present(message, "Checking current job…", "warning")
            if action == "cancel" and result.reason == Reason.CHANGED:
                self.reads.start(
                    self.inspect_job, lambda latest: self.show_cancel_refusal(job, result, latest)
                )
            else:
                self.reload()
        else:
            if action == "cancel" and result != job and not result.cancel_requested:
                self.note_unrecorded_cancellation(result)
            self.show_job(result)
            if (
                isinstance(focus, ActionButton)
                and focus.item.id == "job.reauthenticate"
                and focus.display
                and not focus.disabled
                and self.focused is self.bar.buttons[0]
            ):
                self.set_focus(focus, scroll_visible=False)


def return_to_inspection[T](origin: Inspection[T], focus: Widget | None) -> None:
    if origin.active:
        if focus and focus.is_mounted and focus.display and not focus.disabled:
            origin.set_focus(focus, scroll_visible=False)
        origin.reload(manual=True)


def open_receipted_job[T](
    origin: Inspection[T], commands: JobCommands, receipt: Receipt, focus: Widget | None
) -> None:
    target = Target(receipt.store, receipt.job_id, "")
    nested = any(isinstance(screen, JobDetail) for screen in origin.app.screen_stack)
    screen_id = f"job-{len(origin.app.screen_stack)}" if nested else None
    origin.reads.stop()
    origin.app.push_screen(
        JobDetail(
            origin.reads, commands, target, origin.offline, screen_id=screen_id, receipt=receipt
        ),
        lambda _: return_to_inspection(origin, focus),
    )
