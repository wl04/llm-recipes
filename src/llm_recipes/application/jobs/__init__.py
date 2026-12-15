"""Run a single admitted operation. No external work inside database transactions."""

from collections.abc import Callable
from dataclasses import dataclass
from typing import Protocol
from uuid import uuid4

from llm_recipes.application.contracts import Job, JobState, Progress
from llm_recipes.domain.contracts import Options, Problem, Reason, Review, Step


class Journal(Protocol):
    def inspect_job(self, job_id: str) -> Job: ...
    def claim(self, job_id: str, revision: int, owner: str, digest: str) -> bool: ...
    def begin(self, job_id: str, owner: str, position: int) -> str | None: ...
    def finish(self, job_id: str, owner: str, intent: str, progress: Progress) -> Job: ...
    def block(self, job_id: str, owner: str, position: int, detail: str) -> Job: ...


@dataclass(frozen=True)
class Worker:
    journal: Journal
    revalidate: Callable[[Review], Review]
    perform: Callable[[Step, str], Options]

    def run(self, job_id: str, revision: int) -> Job:
        job = self.journal.inspect_job(job_id)
        if job.state != JobState.QUEUED or job.revision != revision:
            return job
        approved = job.review
        self.revalidate(approved).require(approved.store, approved.digest)
        owner = str(uuid4())
        if not self.journal.claim(job_id, revision, owner, approved.digest):
            return self.journal.inspect_job(job_id)
        for position, step in enumerate(approved.steps):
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
                progress = Progress(state, exc.detail)
            except Exception:  # noqa: BLE001 - no untrusted exception text in durable state
                progress = Progress("uncertain", "Execution interrupted; inspect effect")
            else:
                progress = Progress("succeeded", outputs=outputs)
            job = self.journal.finish(job_id, owner, intent, progress)
            if job.state != JobState.RUNNING:
                break
        return job
