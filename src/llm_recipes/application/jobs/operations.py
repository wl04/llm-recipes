"""Use the same review resolution and recovery checks for all front ends."""

from collections.abc import Callable
from dataclasses import dataclass, replace
from typing import Protocol

from llm_recipes.application.benchmarking import INSTALL
from llm_recipes.application.benchmarking import OPERATIONS as BENCHMARKS
from llm_recipes.application.clients.pi import OPERATIONS as CLIENTS
from llm_recipes.application.contracts import Job, JobState, Progress, Receipt, Request, Snapshot
from llm_recipes.application.instances import OPERATIONS, START, STOP
from llm_recipes.application.jobs import (
    Admission,
    Journal,
    Submissions,
    Worker,
    can_run_docker_job_here,
    completed,
    no_effect,
    unpublished_bundle,
    verify_resumed_import,
)
from llm_recipes.application.models.importing import IMPORT
from llm_recipes.application.preparation import INTENTS
from llm_recipes.application.preparation.planner import Planner, original
from llm_recipes.application.removal import CLEANUP
from llm_recipes.application.removal import request as cleanup_request
from llm_recipes.application.removal import review as cleanup_review
from llm_recipes.domain.contracts import Options, Problem, Reason, Review, Step
from llm_recipes.domain.json_input import document


class Repository(Submissions, Journal, Protocol):
    def cancel(self, job_id: str, revision: int) -> Job: ...
    def queue_import(self, job_id: str, revision: int) -> Job: ...
    def reconcile(
        self, job_id: str, revision: int, probe: Callable[[Step, str], Progress | None]
    ) -> Job: ...


def _unverified_build(previous: Progress, reason: str) -> Progress:
    """Keep the initial diagnostic and only the latest check, not a growing history."""
    original = previous.detail.partition("Last check: ")[0].rstrip()
    original = original.removesuffix(" Reconcile in Jobs.")
    if original == f"{reason}.":
        reason = "same result"
    return Progress("uncertain", f"{original} Last check: {reason}.".lstrip())


@dataclass(frozen=True)
class Controls:
    store: str
    offline: bool
    jobs: Repository
    plan: Callable[[Request], Review]
    spawn: Callable[[str, int], None]
    perform: Callable[[Step, str], Options]
    recover_effect: Callable[[Step, str], Options]
    preparation: Planner | None = None
    verify_import: Callable[[Job], None] | None = None

    def _planner(self) -> Planner:
        if not self.preparation:
            raise Problem(Reason.UNSUPPORTED, "No preparation provider for this runtime")
        return self.preparation

    def preview(self, request: Request, snapshot: Snapshot) -> Review:
        if snapshot.store != self.store or snapshot.problem or not snapshot.fresh:
            raise Problem(Reason.CHANGED, "Refresh observations before reviewing")
        effective = replace(request, offline=self.offline or request.offline)
        if effective.operation in INTENTS:
            return self._planner().plan(effective)
        return self.plan(effective)

    def _original(self, review: Review) -> Request:
        if review.store != self.store:
            raise Problem(Reason.CHANGED, "Different resource authority")
        if review.operation in INTENTS:
            return replace(original(review), offline=self.offline or review.offline)
        if review.operation in (*OPERATIONS, *CLIENTS, *BENCHMARKS, CLEANUP, IMPORT):
            raw = dict(review.facts).get("request")
            if not isinstance(raw, str):
                raise Problem(Reason.INVALID, "Missing requested options")
            options: Options = ()
            for key, value in document(raw.encode()).items():
                if not isinstance(value, str | bool):
                    raise Problem(Reason.INVALID, "Invalid operation option")
                options += ((key, value),)
            return Request(review.operation, review.target, options, review.offline)
        if review.operation == "runtimes.install":
            source = dict(review.steps[0].inputs).get("source")
            if not isinstance(source, str):
                raise Problem(Reason.INVALID, "Missing runtime source")
            return Request(review.operation, source, (("digest", review.target),), review.offline)
        return Request(review.operation, review.target, offline=review.offline)

    def _revalidate(self, review: Review, job: Job | None = None) -> Review:
        parent = dict(review.facts).get("retry_job")
        if isinstance(parent, str):
            original = self.inspect_job(parent)
            restricted = replace(self, offline=self.offline or review.offline)
            fresh = restricted.retry_failed(parent, original.revision)
        else:
            if self.offline and any("network" in step.access for step in review.steps):
                raise Problem(Reason.BLOCKED, "Operation requires upstream access")
            request = self._original(review)
            if review.operation not in INTENTS:
                return self.plan(request)
            fresh = self._planner().plan(request, approved=review, job=job)
        # A stricter caller can execute an unchanged local approval. Resolve under
        # the effective restriction first, then compare all other material facts.
        if (
            self.offline
            and not review.offline
            and fresh.offline
            and replace(fresh, offline=False).digest == review.digest
            and not any("network" in step.access for step in fresh.steps)
        ):
            return review
        return fresh

    @property
    def admission(self) -> Admission:
        return Admission(self.jobs, self._revalidate, self.spawn, verify_import=self.verify_import)

    def approve(self, review: Review, submission_id: str) -> Receipt | Review:
        return self.admission.approve(review, submission_id)

    def inspect_submission(self, submission_id: str) -> Receipt | None:
        return self.jobs.inspect_submission(submission_id)

    def inspect_job(self, job_id: str) -> Job:
        job = self.jobs.inspect_job(job_id)
        if job.review.store != self.store:
            raise Problem(Reason.CHANGED, "Job belongs to a different store")
        return job

    def cancel(self, job_id: str, revision: int) -> Job:
        self.inspect_job(job_id)
        return self.jobs.cancel(job_id, revision)

    def resume(self, job_id: str, revision: int) -> Job:
        job = self.inspect_job(job_id)
        if job.review.operation == IMPORT and job.state == JobState.BLOCKED:
            revision = self.jobs.queue_import(job_id, revision).revision
        return self.admission.resume(job_id, revision)

    def _docker_job(self, expected: Job) -> Job:
        if expected.review.store != self.store:
            raise Problem(Reason.CHANGED, "Job belongs to a different store")
        latest = self.inspect_job(expected.id)
        if latest.review.digest != expected.review.digest:
            raise Problem(Reason.CHANGED, "Approved job changed", remedy="Inspect job")
        if latest.revision != expected.revision:
            return latest
        if not can_run_docker_job_here(latest, self.offline):
            raise Problem(Reason.BLOCKED, "Job is not eligible to run in this session")
        return latest

    def check_docker_job_access(self, expected: Job) -> Job:
        """Inspect the unchanged review without spawning or reserving a worker."""
        latest = self._docker_job(expected)
        if latest != expected:
            return latest
        try:
            self._revalidate(latest.review, latest).require(
                latest.review.store, latest.review.digest
            )
        except Problem:
            current = self._docker_job(expected)
            if current != expected:
                return current
            raise
        return self._docker_job(expected)

    def resume_docker_job(self, expected: Job) -> Job:
        latest = self._docker_job(expected)
        if latest != expected:
            return latest
        return self.admission.resume(latest.id, latest.revision)

    def retry_failed(self, job_id: str, revision: int) -> Review:
        job = self.inspect_job(job_id)
        if job.revision != revision or job.state != JobState.FAILED:
            raise Problem(Reason.CHANGED, "Confirmed failed attempt required")
        if job.review.operation == CLEANUP:
            raise Problem(Reason.BLOCKED, "Select exact remaining items for a new cleanup review")
        request = self._original(job.review)
        # Only the failed subset needs dispatch. Completed upstream work remains evidence.
        request = replace(request, offline=self.offline or request.offline)
        failed = tuple(
            step
            for step, progress in zip(job.review.steps, job.progress, strict=True)
            if progress.state == "failed"
        )
        if request.operation in INTENTS:
            fresh = self._planner().plan(request, failed_job=job)
        else:
            fresh = self.plan(request)
        selected = tuple(step for step in fresh.steps if step in failed)
        if not selected:
            raise Problem(Reason.CHANGED, "Failed target changed; review the full operation")
        return replace(
            fresh,
            steps=selected,
            facts=(*fresh.facts, ("retry_job", job_id), ("retry_revision", revision)),
        )

    def reconcile(self, job_id: str, revision: int) -> Job:
        job = self.inspect_job(job_id)

        def probe(step: Step, intent: str) -> Progress | None:
            if job.cancel_requested and (
                step.kind == "materialize-bundle" or job.review.operation in INTENTS
            ):
                proof = (
                    no_effect(step, intent)
                    if job.review.operation in INTENTS
                    else unpublished_bundle(step, intent)
                )
                for approved, progress in zip(job.review.steps, job.progress, strict=True):
                    if (
                        approved == step
                        and progress.state == "uncertain"
                        and (
                            progress.outputs == proof
                            or (
                                job.review.operation in INTENTS
                                and step.allow_reuse
                                and dict(progress.outputs).get("reused_by") == intent
                                and dict(progress.outputs).get("slot") == step.target
                            )
                        )
                    ):
                        return Progress(
                            "cancelled", "No outstanding effect", outputs=progress.outputs
                        )
            try:
                if job.review.operation in INTENTS:
                    evidence = self._planner().perform(job, step, intent, recover=True)
                else:
                    evidence = self.recover_effect(step, intent)
            except Problem as exc:
                if step.kind == "build-image" and exc.reason == Reason.UNCERTAIN:
                    previous = job.progress[job.review.steps.index(step)]
                    return _unverified_build(previous, exc.detail)
                if job.review.operation == IMPORT and exc.reason == Reason.MISSING:
                    if job.cancel_requested:
                        return Progress("cancelled", exc.detail)
                    return Progress("unstarted")
                if (
                    job.review.operation in (*INTENTS, *OPERATIONS, *CLIENTS, *BENCHMARKS, CLEANUP)
                    and exc.reason == Reason.FAILED
                ):
                    return Progress("cancelled" if job.cancel_requested else "failed", exc.detail)
                if (
                    job.review.operation == "models.acquire"
                    and exc.reason == Reason.MISSING
                    and step.kind in ("download", "register-cache")
                ):
                    return Progress("cancelled" if job.cancel_requested else "failed", exc.detail)
                return None
            if job.review.operation == IMPORT and "capture" in dict(evidence):
                return None if job.cancel_requested else Progress("unstarted", outputs=evidence)
            cancelled = job.cancel_requested and job.review.operation not in (
                IMPORT,
                START,
                STOP,
                *CLIENTS,
                INSTALL,
                CLEANUP,
            )
            if cancelled:
                return Progress("cancelled", outputs=evidence)
            return completed(step, evidence)

        return self.jobs.reconcile(job_id, revision, probe)

    def run(
        self,
        job_id: str,
        revision: int,
        *,
        record_access_refusal: Callable[[Job], None] | None = None,
    ) -> Job:
        def revalidate(approved: Review) -> Review:
            job = self.inspect_job(job_id)
            if approved.operation == IMPORT:
                if job.state != JobState.QUEUED:
                    # Approved source paths may have moved. Each effect checks its own evidence.
                    return approved
                if job.started_at is not None:
                    verify_resumed_import(job, self.verify_import)
                    return approved
            if job.state == JobState.QUEUED or approved.operation not in (
                "models.acquire",
                CLEANUP,
            ):
                return self._revalidate(approved, job)
            remaining = tuple(
                step
                for step, progress in zip(approved.steps, job.progress, strict=True)
                if progress.state != "succeeded"
            )
            if approved.operation == CLEANUP:
                value = cleanup_request(approved.target, tuple(step.target for step in remaining))
                value = replace(value, offline=approved.offline)
                expected = cleanup_review(self.store, value, remaining)
                fresh = self.plan(value)
                return approved if fresh.digest == expected.digest else fresh
            fresh = self._revalidate(approved, job)
            if fresh.digest == replace(approved, steps=remaining).digest:
                return approved
            return fresh

        def perform(step: Step, intent: str) -> Options:
            job = self.inspect_job(job_id)
            if job.review.operation in INTENTS:
                return self._planner().perform(job, step, intent)
            return self.perform(step, intent)

        return Worker(self.jobs, revalidate, perform, record_access_refusal).run(job_id, revision)
