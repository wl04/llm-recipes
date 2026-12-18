"""Correlate interrupted terminal submissions without replaying an approval."""

import re
import time
from collections.abc import Callable
from contextlib import AbstractContextManager
from dataclasses import dataclass
from enum import StrEnum
from hashlib import sha256
from typing import Protocol

from llm_recipes.application.contracts import Job, Receipt
from llm_recipes.domain.contracts import Problem, Reason, Review, canonical

type Intent = tuple[str, str, str]
type Cursor = tuple[float, float, str]


def intent_key(intent: Intent) -> str:
    return sha256(canonical(intent).encode()).hexdigest()


def valid_submission_key(key: str) -> bool:
    return re.fullmatch(r"[A-Za-z0-9_.:-]{1,128}", key) is not None


@dataclass(frozen=True, slots=True)
class Attempt:
    store: str
    scope: str
    submission_id: str
    digest: str
    operation: str
    started_at: float

    @classmethod
    def from_review(cls, intent: Intent, review: Review, key: str) -> Attempt:
        if intent[0] != review.store or not valid_submission_key(key):
            raise Problem(Reason.INVALID, "Invalid submission scope or key")
        return cls(review.store, intent_key(intent), key, review.digest, intent[1], time.time())


class AttemptGone(Problem):
    def __init__(self) -> None:
        super().__init__(Reason.UNCERTAIN, "Submission handle changed; check the original receipt")


class WrongStore(Problem):
    def __init__(self) -> None:
        super().__init__(Reason.CONFLICT, "Submission belongs to another store")


class RecoveryState(StrEnum):
    SENDING = "Sending"
    UNKNOWN = "Submission unknown"
    INACCESSIBLE = "Store inaccessible"
    WRONG_STORE = "Wrong store"
    ABSENT = "Proven absent"
    STALE = "Submission handle changed"
    NO_RECEIPT = "No receipt in this store"
    ADMITTED = "Admitted"
    CLEARED = "History cleared"


@dataclass(frozen=True, slots=True)
class RecoveryResult:
    state: RecoveryState
    receipt: Receipt | None = None
    job: Job | None = None


@dataclass(frozen=True, slots=True)
class JobPage:
    jobs: tuple[Job, ...]
    next_cursor: Cursor | None = None


class Attempts(Protocol):
    def entries(self, store: str) -> tuple[Attempt, ...]: ...
    def find(self, intent: Intent) -> Attempt | None: ...
    def sending(self, attempt: Attempt, *, repeat: bool) -> AbstractContextManager[None]: ...
    def idle(self, attempt: Attempt) -> AbstractContextManager[bool]: ...
    def remove(self, attempt: Attempt, verify: Callable[[], bool]) -> None: ...


class JobEvidence(Protocol):
    def submission_evidence(self, store: str, key: str) -> tuple[Receipt | None, Job | None]: ...
    def search_history(
        self, store: str, text: str, *, after: Cursor | None = None, limit: int = 25
    ) -> JobPage: ...
    def attention(self, store: str, *, after: Cursor | None = None) -> JobPage: ...


@dataclass(frozen=True, slots=True)
class Recovery:
    attempts: Attempts
    jobs: JobEvidence

    def entries(self, store: str) -> tuple[Attempt, ...]:
        return self.attempts.entries(store)

    def find(self, intent: Intent) -> Attempt | None:
        return self.attempts.find(intent)

    def send(
        self,
        attempt: Attempt,
        review: Review,
        approve: Callable[[Review, str], Receipt | Review],
        *,
        repeat: bool = False,
    ) -> Receipt | Review:
        if (attempt.store, attempt.digest) != (review.store, review.digest):
            raise Problem(Reason.CHANGED, "Submission no longer matches the review")
        with self.attempts.sending(attempt, repeat=repeat):
            if repeat:
                checked = self._lookup(attempt.store, attempt.submission_id, attempt)
                if checked.receipt:
                    return checked.receipt
                if checked.state != RecoveryState.ABSENT:
                    raise Problem(Reason.UNCERTAIN, "Check the original submission first")
            result = approve(review, attempt.submission_id)
            if isinstance(result, Receipt) and (
                (result.store, result.digest, result.submission_id)
                != (attempt.store, attempt.digest, attempt.submission_id)
                or not result.job_id
            ):
                raise Problem(Reason.UNCERTAIN, "Receipt identity changed")
            return result

    def _lookup(self, store: str, key: str, attempt: Attempt | None = None) -> RecoveryResult:
        receipt, job = self.jobs.submission_evidence(store, key)
        if receipt is None:
            return RecoveryResult(RecoveryState.ABSENT if attempt else RecoveryState.NO_RECEIPT)
        if receipt.store != store:
            return RecoveryResult(RecoveryState.WRONG_STORE)
        if (
            not receipt.job_id
            or receipt.submission_id != key
            or (attempt and receipt.digest != attempt.digest)
        ):
            return RecoveryResult(RecoveryState.UNKNOWN)
        if receipt.history_cleared:
            return RecoveryResult(RecoveryState.CLEARED, receipt)
        if job and (job.review.store, job.id, job.review.digest) == (
            receipt.store,
            receipt.job_id,
            receipt.digest,
        ):
            return RecoveryResult(RecoveryState.ADMITTED, receipt, job)
        return RecoveryResult(RecoveryState.UNKNOWN)

    def check(self, attempt: Attempt) -> RecoveryResult:
        try:
            with self.attempts.idle(attempt) as idle:
                if not idle:
                    return RecoveryResult(RecoveryState.SENDING)
                return self._lookup(attempt.store, attempt.submission_id, attempt)
        except AttemptGone:
            try:
                result = self._lookup(attempt.store, attempt.submission_id, attempt)
            except Problem as error:
                return self._unavailable(error)
            if result.state == RecoveryState.ABSENT:
                return RecoveryResult(RecoveryState.STALE)
            return result
        except Problem as error:
            return self._unavailable(error)

    def lookup(self, store: str, key: str) -> RecoveryResult:
        if not valid_submission_key(key):
            raise Problem(Reason.INVALID, "Enter a valid submission key")
        try:
            return self._lookup(store, key)
        except Problem as error:
            return self._unavailable(error)

    @staticmethod
    def _unavailable(error: Problem) -> RecoveryResult:
        if isinstance(error, WrongStore):
            return RecoveryResult(RecoveryState.WRONG_STORE)
        if error.reason in (Reason.CHANGED, Reason.CONFLICT, Reason.UNCERTAIN):
            return RecoveryResult(RecoveryState.UNKNOWN)
        return RecoveryResult(RecoveryState.INACCESSIBLE)

    def acknowledge(self, attempt: Attempt) -> None:
        def admitted() -> bool:
            return self._lookup(attempt.store, attempt.submission_id, attempt).receipt is not None

        try:
            self.attempts.remove(attempt, admitted)
        except AttemptGone:
            if not admitted():
                raise

    def abandon_absent(self, attempt: Attempt) -> None:
        self.attempts.remove(
            attempt,
            lambda: (
                self._lookup(attempt.store, attempt.submission_id, attempt).state
                == RecoveryState.ABSENT
            ),
        )
