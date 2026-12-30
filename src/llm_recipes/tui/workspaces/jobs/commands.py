"""Job commands remain bound to the selected store, job and observed revision."""

import asyncio
from collections.abc import Callable
from dataclasses import dataclass, field

from llm_recipes.application.benchmarking.workspace import Performance
from llm_recipes.application.contracts import (
    Instances,
    Job,
    JobState,
    Observations,
    Operations,
    Receipt,
)
from llm_recipes.application.jobs import SESSION_OPERATIONS
from llm_recipes.application.jobs.recovery import Attempt, Intent, Recovery
from llm_recipes.application.profiles.inventory import preparation_revision
from llm_recipes.application.profiles.workspace import ProfileWorkspace
from llm_recipes.domain.contracts import Problem, Reason, Review
from llm_recipes.tui.components.inventory import Target
from llm_recipes.tui.reviews.presentation import build_route
from llm_recipes.tui.reviews.submission import REFUSALS, Submission


def eligible(job: Job, offline: bool) -> tuple[str, ...]:
    allowed = {
        JobState.QUEUED: ("resume_queued", "cancel"),
        JobState.RUNNING: ("cancel", "reconcile"),
        JobState.BLOCKED: ("resume_queued", "cancel"),
        JobState.CANCELLING: ("reconcile",),
        JobState.UNCERTAIN: ("reconcile",),
        JobState.FAILED: ("retry_failed",),
    }.get(job.state, ())
    upstream = (offline or job.review.offline) and any(
        "network" in step.access for step in job.review.steps
    )
    return tuple(
        action
        for action in allowed
        if action in job.actions
        and not (action == "resume_queued" and (upstream or job.cancel_requested))
    )


def checked(job: Job, target: Target) -> Job:
    if not target.store or job.review.store != target.store or job.id != target.key:
        raise Problem(Reason.CONFLICT, "Job or store identity changed")
    return job


@dataclass
class JobCommands:
    operations: Operations
    pending: set[tuple[str, str]] = field(default_factory=set)
    unanswered: dict[Intent, Submission] = field(default_factory=dict)
    cleared: dict[tuple[str, str], Receipt] = field(default_factory=dict)
    launches: tuple[Observations, Instances] | None = None
    performance: Performance | None = None
    run_here: Callable[[Job], Job] | None = None
    check_access: Callable[[Job], Job] | None = None
    session_job: Job | None = None
    session_failure: tuple[Job, Problem] | None = None
    recovery: Recovery | None = None
    observations: Observations | None = None
    profiles: ProfileWorkspace | None = None
    admit_session_build: Callable[[Review, str], Receipt | Review] | None = None

    @property
    def running_here(self) -> tuple[str, str] | None:
        job = self.session_job
        return (job.review.store, job.id) if job else None

    async def run_in_session(self, run: Callable[[Job], Job], job: Job) -> Job | None:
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
            self.session_failure = (job, error)
        finally:
            self.session_job = None
        return finished

    def requires_session(self, review: Review) -> bool:
        if self.run_here is None or self.admit_session_build is None:
            return False
        if review.operation == "instances.start":
            return (
                len(review.steps) == 1
                and review.steps[0].kind == "start"
                and review.steps[0].target == review.target
                and {"docker", "cached"}.issubset(review.steps[0].access)
            )
        return (
            review.operation in SESSION_OPERATIONS
            and any("docker" in step.access for step in review.steps)
            and build_route(review) == "cached"
            and (review.operation != "prepare" or preparation_revision(review) is not None)
        )

    def submit(
        self, intent: Intent, attempt: Submission, *, session_build: bool = False
    ) -> Receipt | Review:
        review = attempt.review
        inline_session = (
            session_build
            and review.operation in SESSION_OPERATIONS
            and intent == (review.store, review.operation, review.target)
        )
        approve = (
            self.admit_session_build if inline_session and self.requires_session(review) else None
        )
        if approve is None:
            approve = self.operations.approve
        if not self.recovery:
            return approve(attempt.review, attempt.id)
        repeat = attempt.durable is not None
        durable = attempt.durable or Attempt.from_review(intent, attempt.review, attempt.id)
        attempt.durable = durable
        called = False

        def admit(review: Review, key: str) -> Receipt | Review:
            nonlocal called
            called = True
            return approve(review, key)

        try:
            result = self.recovery.send(durable, attempt.review, admit, repeat=repeat)
        except Problem as error:
            if called and (
                error.reason in REFUSALS or (inline_session and error.reason == Reason.INTERACTIVE)
            ):
                self.recovery.abandon_absent(durable)
                attempt.durable = None
            elif not called and not repeat:
                attempt.durable = None
                raise Problem(
                    Reason.BLOCKED, error.detail, remedy="Refresh or check Needs attention in Jobs"
                ) from error
            raise
        if isinstance(result, Review):
            self.recovery.abandon_absent(durable)
            attempt.durable = None
        return result

    def check_submission(self, attempt: Submission) -> Receipt | None:
        return attempt.inspect(self.operations, self.recovery)

    def receipt_job(self, receipt: Receipt) -> Job | Receipt:
        try:
            job = self.inspect(Target(receipt.store, receipt.job_id, ""))
        except OSError as error:
            raise Problem(Reason.UNAVAILABLE, "Cannot inspect the approved job") from error
        except Problem as error:
            if error.reason != Reason.MISSING:
                raise
            try:
                observed = self.operations.inspect_submission(receipt.submission_id)
            except OSError:
                raise error from None
            if (
                observed
                and observed.history_cleared
                and (observed.store, observed.job_id, observed.submission_id, observed.digest)
                == (receipt.store, receipt.job_id, receipt.submission_id, receipt.digest)
            ):
                return observed
            raise
        if job.review.digest != receipt.digest:
            raise Problem(Reason.CHANGED, "Job no longer matches the submission receipt")
        return job

    def can_check_outcome(self, job: Job, offline: bool) -> bool:
        identity = job.review.store, job.id
        return (
            job.review.operation == "instances.start"
            and job.state == JobState.UNCERTAIN
            and identity not in self.pending
            and identity != self.running_here
            and "reconcile" in eligible(job, offline)
        )

    def inspect(self, target: Target) -> Job:
        return checked(self.operations.inspect_job(target.key), target)

    def retry(self, target: Target, expected: Job, offline: bool) -> Review:
        latest = self.inspect(target)
        if (
            latest.revision != expected.revision
            or latest.review.digest != expected.review.digest
            or "retry_failed" not in eligible(latest, offline)
        ):
            raise Problem(Reason.CHANGED, "Job no longer eligible. Inspect again.")
        return self.operations.retry_failed(latest.id, latest.revision)

    def execute(self, action: str, target: Target, expected: Job, offline: bool) -> Job:
        latest = self.inspect(target)
        if (
            action == "reconcile"
            and expected.review.operation == "instances.start"
            and expected.state == JobState.UNCERTAIN
            and latest != expected
        ):
            raise Problem(Reason.CHANGED, "Start Job changed. No outcome check was requested.")
        if latest.revision != expected.revision:
            return latest
        if latest.review.digest != expected.review.digest or action not in eligible(
            latest, offline
        ):
            raise Problem(Reason.CHANGED, "Job no longer eligible. Inspect again.")
        command = {
            "resume_queued": self.operations.resume,
            "cancel": self.operations.cancel,
            "reconcile": self.operations.reconcile,
        }[action]
        return checked(command(latest.id, latest.revision), target)
