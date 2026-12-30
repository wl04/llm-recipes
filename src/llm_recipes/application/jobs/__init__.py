"""Run a single admitted operation. No external work inside database transactions."""

import time
from collections.abc import Callable
from contextlib import AbstractContextManager
from dataclasses import dataclass
from typing import Protocol
from uuid import uuid4

from llm_recipes.application.benchmarking import RUN as BENCHMARK
from llm_recipes.application.contracts import Job, JobState, Progress, Receipt
from llm_recipes.application.instances import START
from llm_recipes.application.models.importing import IMPORT, TRANSFER
from llm_recipes.application.preparation import INTENTS
from llm_recipes.domain.contracts import Options, Problem, Reason, Review, Step

SESSION_OPERATIONS = ("runtimes.build", "prepare", START)
WORKER_ACCESS_REFUSAL = "Worker requires Docker authentication"


def can_run_docker_job_here(job: Job, offline: bool) -> bool:
    return (
        job.state == JobState.QUEUED
        and job.started_at is None
        and not job.cancel_requested
        and "resume_queued" in job.actions
        and any("docker" in step.access for step in job.review.steps)
        and not (
            (offline or job.review.offline)
            and any("network" in step.access for step in job.review.steps)
        )
    )


def worker_access_refused(job: Job) -> bool:
    """Report a worker observation, not permission to resume the job."""
    return (
        job.review.operation in SESSION_OPERATIONS
        and can_run_docker_job_here(job, offline=False)
        and job.progress[:1] == (Progress("unstarted", WORKER_ACCESS_REFUSAL),)
    )


def completed(step: Step, outputs: Options) -> Progress:
    if step.kind == BENCHMARK:
        outcome = dict(outputs).get("outcome")
        if outcome == "cancelled":
            return Progress("cancelled", "Benchmark cancelled", outputs=outputs)
        if outcome != "complete":
            return Progress("failed", f"Benchmark evidence: {outcome}", outputs=outputs)
    if step.kind == TRANSFER and step.size:
        return Progress("succeeded", completed=step.size, total=step.size, outputs=outputs)
    return Progress("succeeded", outputs=outputs)


def verify_resumed_import(job: Job, verify: Callable[[Job], None] | None) -> None:
    if verify is None:
        raise Problem(Reason.UNSUPPORTED, "No local import recovery provider")
    verify(job)


class Submissions(Protocol):
    def inspect_submission(self, submission_id: str) -> Receipt | None: ...
    def inspect_job(self, job_id: str) -> Job: ...
    def submit(self, review: Review, submission_id: str) -> tuple[Receipt, bool]: ...


@dataclass(frozen=True)
class Admission:
    journal: Submissions
    revalidate: Callable[[Review, Job | None], Review]
    spawn: Callable[[str, int], None]
    verify_import: Callable[[Job], None] | None = None

    def _existing(self, review: Review, submission_id: str) -> Receipt | None:
        previous = self.journal.inspect_submission(submission_id)
        if previous and (previous.digest != review.digest or previous.store != review.store):
            raise Problem(Reason.CONFLICT, "Submission key already used")
        return previous

    def approve(self, review: Review, submission_id: str) -> Receipt | Review:
        if previous := self._existing(review, submission_id):
            return previous
        try:
            fresh = self.revalidate(review, None)
        except Problem:
            if previous := self._existing(review, submission_id):
                return previous
            raise
        if review.digest != fresh.digest:
            return self._existing(review, submission_id) or fresh
        fresh.require(review.store, review.digest)
        receipt, admitted = self.journal.submit(fresh, submission_id)
        if admitted:
            try:
                self.spawn(receipt.job_id, 1)
            except OSError:
                # The durable receipt, not a successful spawn, acknowledges admission.
                return receipt
        return receipt

    def resume(self, job_id: str, revision: int) -> Job:
        job = self.journal.inspect_job(job_id)
        if job.state != JobState.QUEUED:
            return job
        if job.revision != revision or "resume_queued" not in job.actions:
            raise Problem(Reason.CHANGED, "Queued operation no longer eligible")
        try:
            if job.review.operation == IMPORT and job.started_at is not None:
                verify_resumed_import(job, self.verify_import)
            else:
                self.revalidate(job.review, job).require(job.review.store, job.review.digest)
        except Problem:
            if (latest := self.journal.inspect_job(job_id)).revision != revision:
                return latest
            raise
        try:
            self.spawn(job_id, revision)
        except OSError as exc:
            raise Problem(
                Reason.UNAVAILABLE, "Worker launch failed", job_id, "Inspect job"
            ) from exc
        return self.journal.inspect_job(job_id)


class Journal(Protocol):
    def worker_lock(self, job_id: str) -> AbstractContextManager[bool]: ...
    def inspect_job(self, job_id: str) -> Job: ...
    def claim(self, job_id: str, revision: int, owner: str, digest: str) -> bool: ...
    def begin(self, job_id: str, owner: str, position: int) -> str | None: ...
    def finish(self, job_id: str, owner: str, intent: str, progress: Progress) -> Job: ...
    def block(self, job_id: str, owner: str, position: int, detail: str) -> Job: ...


def unpublished_bundle(step: Step, intent: str) -> Options:
    return (("not_published", step.target), ("operation", intent))


def no_effect(step: Step, intent: str) -> Options:
    return (("no_outstanding_effect", step.target), ("operation", intent))


@dataclass(frozen=True)
class Worker:
    journal: Journal
    revalidate: Callable[[Review], Review]
    perform: Callable[[Step, str], Options]
    record_access_refusal: Callable[[Job], None] | None = None

    def run(self, job_id: str, revision: int) -> Job:
        job = self.journal.inspect_job(job_id)
        if job.state != JobState.QUEUED or job.revision != revision:
            return job
        approved = job.review
        try:
            self.revalidate(approved).require(approved.store, approved.digest)
        except Problem as problem:
            if (
                self.record_access_refusal is not None
                and problem.reason == Reason.INTERACTIVE
                and problem.resource == "docker"
                and approved.operation in SESSION_OPERATIONS
            ):
                self.record_access_refusal(job)
            if (latest := self.journal.inspect_job(job_id)).revision != revision:
                return latest
            raise
        with self.journal.worker_lock(job_id) as acquired:
            if not acquired:
                return self._observe_winner(job_id)
            return self._run_locked(job_id, revision, approved)

    def _observe_winner(self, job_id: str) -> Job:
        deadline = time.monotonic() + 2
        while (job := self.journal.inspect_job(job_id)).state == JobState.QUEUED:
            if time.monotonic() >= deadline:
                raise Problem(Reason.UNCERTAIN, "Claim not yet observed", job_id, "Inspect job")
            time.sleep(0.01)
        return job

    def _run_locked(self, job_id: str, revision: int, approved: Review) -> Job:
        owner = str(uuid4())
        if not self.journal.claim(job_id, revision, owner, approved.digest):
            return self.journal.inspect_job(job_id)
        job = self.journal.inspect_job(job_id)
        for position, step in enumerate(approved.steps):
            if approved.operation == IMPORT and job.progress[position].state == "succeeded":
                continue
            try:
                self.revalidate(approved).require(approved.store, approved.digest)
            except Problem as exc:
                return self.journal.block(job_id, owner, position, exc.detail)
            intent = self.journal.begin(job_id, owner, position)
            if intent is None:
                return self.journal.inspect_job(job_id)
            try:
                outputs = self.perform(step, intent)
            except Problem as exc:
                state = "failed" if exc.reason == Reason.FAILED else "uncertain"
                proof: Options = ()
                if state == "failed" and step.kind == "materialize-bundle":
                    proof = unpublished_bundle(step, intent)
                elif state == "failed" and approved.operation in INTENTS:
                    proof = no_effect(step, intent)
                progress = Progress(state, exc.detail, outputs=proof)
            except Exception:  # noqa: BLE001 - no untrusted exception text in durable state
                progress = Progress("uncertain", "Execution interrupted; inspect effect")
            else:
                progress = completed(step, outputs)
            job = self.journal.finish(job_id, owner, intent, progress)
            if job.state != JobState.RUNNING:
                break
        return job
