"""Client fixtures for screens that render reviewed work and instance receipts."""

from dataclasses import dataclass, replace

from llm_recipes.application.contracts import (
    Finding,
    InstanceKey,
    Receipt,
    Report,
    Request,
    Snapshot,
)
from llm_recipes.domain.contracts import Problem, Reason, Review, Step


@dataclass
class Approvals:
    current: Snapshot
    available: bool = True
    receipt: Receipt | None = None

    def preview(self, request: Request, snapshot: Snapshot) -> Review:
        return Review(
            snapshot.store,
            request.operation,
            request.target,
            (Step(request.operation, request.target, request.options),),
            facts=(("revision", snapshot.revision),),
            offline=request.offline,
        )

    def approve(self, review: Review, submission_id: str) -> Receipt | Review:
        existing = self.inspect_submission(submission_id)
        if existing:
            if existing.digest != review.digest:
                raise Problem(Reason.CONFLICT, "Submission key in use")
            return existing
        fresh = replace(review, facts=(("revision", self.current.revision),))
        if fresh.digest != review.digest:
            return fresh
        review.require(self.current.store, fresh.digest)
        self.receipt = Receipt(review.store, submission_id, fresh.digest, "job", 5, "queued")
        return self.receipt

    def inspect_submission(self, submission_id: str) -> Receipt | None:
        if not self.available:
            raise Problem(Reason.UNAVAILABLE, "Cannot read receipts")
        if self.receipt and self.receipt.submission_id == submission_id:
            return self.receipt
        return None


@dataclass
class Service:
    instance: InstanceKey
    stopped: bool = False

    def start(self, review: Review) -> InstanceKey:
        if review.operation != "start":
            raise Problem(Reason.INVALID, "Not a start")
        return self.instance

    def stop(self, instance: InstanceKey) -> None:
        if instance != self.instance:
            raise Problem(Reason.CHANGED, "Instance changed")
        self.stopped = True

    def verify(self, instance: InstanceKey, review: Review) -> tuple[Finding, ...]:
        raise Problem(
            Reason.UNAVAILABLE, "No verification evidence", instance.key, review.operation
        )

    def benchmark(self, instance: InstanceKey, review: Review) -> Report:
        raise Problem(Reason.UNSUPPORTED, "Provider unavailable", instance.key, review.operation)
