"""Job commands remain bound to the selected store, job and observed revision."""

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
from llm_recipes.domain.contracts import Problem, Reason, Review
from llm_recipes.tui.components.inventory import Target
from llm_recipes.tui.reviews.submission import Intent, Submission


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
    running_here: tuple[str, str] | None = None
    session_failure: tuple[Job, Problem] | None = None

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
