"""Inspect an admitted job without taking ownership of its execution."""

import asyncio
import time
from collections.abc import Callable
from dataclasses import dataclass
from itertools import pairwise

from textual.widget import Widget

from llm_recipes.application.contracts import Job, JobState, Receipt
from llm_recipes.application.jobs import can_run_docker_job_here
from llm_recipes.domain.contracts import Problem, Reason
from llm_recipes.tui.components.bar import ActionButton
from llm_recipes.tui.components.inventory import Target, plain
from llm_recipes.tui.logs.view import Logs
from llm_recipes.tui.navigation.dialogs import Decision, More, Result
from llm_recipes.tui.navigation.registry import DECISIONS, Action
from llm_recipes.tui.observations.inspection import Inspection, bindings
from llm_recipes.tui.observations.reads import Reads, explain
from llm_recipes.tui.reviews.view import ReviewScreen
from llm_recipes.tui.workspaces.instances.identity import Launch
from llm_recipes.tui.workspaces.jobs.commands import JobCommands, eligible
from llm_recipes.tui.workspaces.jobs.presentation import STATUS, job_text, launched, report_target

_DECISION_CHANGED = "Job changed before confirmation. Check its current state."


@dataclass(frozen=True, slots=True)
class _DecisionChange:
    previous_state: JobState


class JobDetail(Inspection[Job | Receipt]):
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
            "job", reads, offline, self.inspect_job, self.show_job, screen_id=screen_id
        )
        self.commands = commands
        self.target = target
        self.identity = (target.store, target.key)
        self.expected_digest = expected_digest
        self.receipt = receipt
        self.job: Job | None = None
        self.expanded = False
        self.outcome: tuple[Job, str | Problem | _DecisionChange] | None = None

    def inspect_job(self) -> Job | Receipt:
        if self.receipt:
            return self.commands.receipt_job(self.receipt)
        job = self.commands.inspect(self.target)
        if self.expected_digest and job.review.digest != self.expected_digest:
            raise Problem(Reason.CHANGED, "Job no longer matches the selected target")
        return job

    @property
    def polling(self) -> bool:
        return self.job is not None and not self.job.state.terminal and not self.pending

    def receive(self, result: Job | Receipt | Problem) -> None:
        if isinstance(result, Problem):
            self.job = None
        super().receive(result)

    def show_job(self, job: Job | Receipt) -> None:
        if isinstance(job, Receipt):
            self.job = None
            self.present(plain(f"Job: {job.job_id} / {job.disposition}"), "History cleared")
            self.reads.schedule(False)
            return
        self.job = job
        actions = eligible(job, self.offline) if self.identity not in self.commands.pending else ()
        if self.commands.launches and launched(job):
            actions += ("instance",)
        if self.commands.performance and report_target(job):
            actions += ("results",)
        status = STATUS[job.state]
        guidance = ""
        disabled_reasons: tuple[tuple[str, str], ...] = ()
        if self.commands.running_here is not None:
            disabled_reasons = (("job.quit", "Wait for the in-session Job before quitting."),)
        failure = self.session_problem(job)
        if self.commands.running_here == self.identity:
            actions = tuple(action for action in actions if action == "cancel")
            disabled_reasons += (("job.run_here", "This Job is already running in this session."),)
            guidance = (
                "Keep the launcher open. Back only closes this view. "
                "Cancel job requests cancellation; a running Docker command may continue."
            )
            if job.state == JobState.QUEUED:
                status = "Starting in this session / checking the approval"
        elif "resume_queued" in actions:
            guidance = "Wait for normal execution. Detached work can continue after Quit."
            if self.commands.run_here and can_run_docker_job_here(job, self.offline):
                if self.commands.running_here is not None:
                    guidance += " Another in-session job is active."
                elif self.can_authenticate(job):
                    actions += ("reauthenticate",)
                    guidance = "Authenticate Docker, then choose Run in this session."
                else:
                    actions += ("run_here",)
                    guidance += "\nRun here for terminal-only access. Keep the launcher open."
        last = self.outcome[1] if self.outcome and self.outcome[0] == job else None
        if isinstance(last, Problem):
            failure = last
        outcome = last if isinstance(last, str) else explain(failure) if failure else ""
        body_note = _DECISION_CHANGED if isinstance(last, _DecisionChange) else outcome
        if body_note:
            guidance = f"{body_note}\n{guidance}" if guidance else body_note
        if failure:
            message, tone = explain(failure), "warning"
        elif job.state in (JobState.BLOCKED, JobState.UNCERTAIN):
            message, tone = status, "warning"
        elif job.state.terminal:
            message, tone = outcome or status, "normal"
        elif isinstance(last, _DecisionChange) and last.previous_state == job.state:
            message, tone = _DECISION_CHANGED, "warning"
        else:
            message, tone = status, "active"
        self.present(
            job_text(job, time.time(), expanded=self.expanded, guidance=guidance),
            message,
            tone,
            actions=("steps", *actions),
            disabled_reasons=disabled_reasons,
        )
        self.reads.schedule(self.polling)

    def session_problem(self, job: Job) -> Problem | None:
        failure = self.commands.session_failure
        return failure[1] if failure and failure[0] == job else None

    def can_authenticate(self, job: Job) -> bool:
        failure = self.session_problem(job)
        return (
            self.reads.authenticate is not None
            and self.commands.running_here is None
            and can_run_docker_job_here(job, self.offline)
            and failure is not None
            and failure.reason == Reason.INTERACTIVE
        )

    def dispatch(self, item: Action) -> None:
        if not self.active or not item.availability(self.context):
            return
        job = self.job
        if item.id == "job.results" and job and self.commands.performance:
            from llm_recipes.tui.workspaces.results import Results

            if target := report_target(job):
                self.reads.stop()
                screen = Results(self.reads, self.commands.performance, self.offline, target=target)
                self.app.push_screen(screen, self.restore)
            return
        if item.id == "job.instance" and job and self.commands.launches and (key := launched(job)):
            self.reads.stop()
            launch = Launch(self.target.store, key)
            logs = Logs(self.reads, *self.commands.launches, launch, self.offline)
            self.app.push_screen(logs, self.restore)
            return
        if item.context != "eligible job" or job is None:
            if item.command == "refresh":
                self.outcome = None
                if job is not None and self.session_problem(job):
                    self.commands.session_failure = None
            super().dispatch(item)
        elif item.command == "steps":
            self.expanded = not self.expanded
            self.show_job(job)
        elif item.command == "run_here":
            self.start_in_session(job)
        elif item.destination == "review":
            self.reads.stop()
            review = ReviewScreen(
                self.reads,
                self.commands,
                self.target,
                self.offline,
                lambda: self.commands.retry(self.target, job, self.offline),
                retry=job,
            )
            self.app.push_screen(review, self.return_from_review)
        elif item.destination in DECISIONS:
            self.reads.start(
                self.inspect_job,
                lambda latest: self.review_decision(item, job, latest),
                manual=True,
            )
        else:
            self.request_command(item.command, job)

    def review_decision(self, item: Action, expected: Job, latest: Job | Receipt | Problem) -> None:
        if not self.active or self.job != expected:
            return
        if latest != expected:
            if isinstance(latest, Job):
                self.outcome = (latest, _DecisionChange(expected.state))
            self.receive(latest)
            return
        if item.availability(self.context) is not True:
            return
        warning = (
            "Request cancellation? Completed effects remain. Wait for confirmed stop."
            if item.destination == "cancel"
            else "Check ownership and record confirmed effects? This does not retry work."
        )
        if item.destination == "cancel" and self.commands.running_here == self.identity:
            warning += " A running Docker command may continue until it returns or times out."
        text = "\n".join(
            (
                warning,
                plain(f"Job: {expected.id} / Revision: {expected.revision}"),
                plain(f"{expected.review.operation}: {expected.review.target}"),
                plain(f"Store: {expected.review.store}"),
            )
        )
        self.app.push_screen(
            Decision(item.destination, text=text), lambda result: self.confirm(expected, result)
        )

    def return_from_review(self, result: Result | None) -> None:
        receipt = result.receipt if result and result.action.id == "review.job" else None
        if receipt and self.active and receipt.store == self.target.store:
            target = Target(receipt.store, receipt.job_id, "")
            detail = JobDetail(
                self.reads,
                self.commands,
                target,
                self.offline,
                screen_id=f"job-{len(self.app.screen_stack)}",
                receipt=receipt,
            )
            self.app.push_screen(detail, self.restore)
        else:
            self.reload()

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
            or self.commands.running_here is not None
            or not can_run_docker_job_here(job, self.offline)
            or run is None
        ):
            return
        self.reads.stop()
        self.commands.running_here = self.identity
        self.commands.session_failure = None
        self.outcome = None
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
            self.commands.running_here = None
        screen = self.app.screen
        if isinstance(screen, JobDetail):
            screen.reload()
        for origin, overlay in pairwise(self.app.screen_stack):
            if isinstance(origin, JobDetail) and isinstance(overlay, More):
                latest = finished if origin.identity == self.identity and finished else origin.job
                if latest is not None:
                    origin.show_job(latest)
                overlay.refresh_options(origin.bar.layout_result.overflow, origin.context)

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
        latest = await asyncio.to_thread(self.inspect_action_target)
        if latest == expected:
            if not error:
                self.commands.session_failure = None
            self.outcome = (latest, error or "Docker access checked. Choose Run in this session.")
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
        self.present(job_text(job, time.time(), expanded=self.expanded), "Request in progress…")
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
        finally:
            self.pending = False
            self.commands.pending.discard(self.identity)
        if not self.is_mounted or not self.active:
            return
        if isinstance(result, Problem):
            message = explain(result)
            self.outcome = (job, result)
            self.present(message, "Checking current job…", "warning")
            self.reload()
        else:
            self.show_job(result)
            if (
                isinstance(focus, ActionButton)
                and focus.item.id == "job.reauthenticate"
                and focus.display
                and not focus.disabled
                and self.focused is self.bar.buttons[0]
            ):
                self.set_focus(focus, scroll_visible=False)
