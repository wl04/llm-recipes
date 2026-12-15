"""Keep an unanswered admission bound to its original material across screen changes."""

from dataclasses import dataclass, field
from uuid import uuid4

from llm_recipes.application.contracts import Operations, Receipt
from llm_recipes.domain.contracts import Problem, Reason, Review

type Intent = tuple[str, str, str]


@dataclass(slots=True)
class Submission:
    review: Review
    id: str = field(default_factory=lambda: str(uuid4()))
    sending: bool = False

    def inspect(self, operations: Operations) -> Receipt | None:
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
