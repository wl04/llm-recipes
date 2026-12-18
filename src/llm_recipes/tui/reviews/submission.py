"""Keep an unanswered admission bound to its original material across screen changes."""

import asyncio
from dataclasses import dataclass, field
from uuid import uuid4

from textual.app import App

from llm_recipes.application.contracts import Operations, Receipt
from llm_recipes.application.jobs.recovery import Attempt, Recovery, RecoveryState
from llm_recipes.domain.contracts import Problem, Reason, Review
from llm_recipes.tui.components.inventory import plain

REFUSALS = (Reason.BLOCKED, Reason.INVALID, Reason.DENIED, Reason.CHANGED, Reason.UNSUPPORTED)


def submission_identity(store: str, submission_id: str) -> str:
    return "\n".join((plain(f"Store: {store}"), plain(f"Submission: {submission_id}")))


class StaleSubmission(Problem):
    def __init__(self) -> None:
        super().__init__(Reason.CHANGED, RecoveryState.STALE)


@dataclass(slots=True)
class Submission:
    review: Review
    id: str = field(default_factory=lambda: str(uuid4()))
    sending: bool = False
    durable: Attempt | None = None

    def inspect(self, operations: Operations, recovery: Recovery | None = None) -> Receipt | None:
        if recovery and self.durable:
            result = recovery.check(self.durable)
            if result.state == RecoveryState.ABSENT:
                return None
            if result.state == RecoveryState.STALE:
                raise StaleSubmission()
            if result.receipt:
                return result.receipt
            raise Problem(Reason.UNCERTAIN, result.state, remedy="Check again in Jobs")
        try:
            return operations.inspect_submission(self.id)
        except OSError as error:
            raise Problem(Reason.UNAVAILABLE, "Receipt unavailable") from error

    def matches(self, receipt: Receipt) -> bool:
        return (
            receipt.store == self.review.store
            and receipt.digest == self.review.digest
            and receipt.submission_id == self.id
            and bool(receipt.job_id)
        )


def acknowledge(app: App[None], recovery: Recovery | None, attempt: Attempt | None) -> None:
    if recovery is None or attempt is None:
        return

    async def finish() -> None:
        try:
            await asyncio.to_thread(recovery.acknowledge, attempt)
        except Problem:
            app.notify(
                "Could not dismiss the submission. Check Needs attention.", severity="warning"
            )

    app.run_worker(finish(), group="admissions")
