"""Resolve exact maintenance targets separately from normal inventory."""

from dataclasses import dataclass

from llm_recipes.application.catalog import Kind, Resource
from llm_recipes.application.contracts import Job, Request, Row
from llm_recipes.application.removal import (
    CLEANUP,
    FORGET,
    HISTORY,
    MODES,
    category,
    removed,
    review,
    selection,
)
from llm_recipes.domain.contracts import Options, Problem, Reason, Review, Step, canonical
from llm_recipes.infrastructure.database.catalog import Catalog
from llm_recipes.infrastructure.database.jobs import Jobs
from llm_recipes.infrastructure.database.removal import protect

from .physical import Physical


def _history(job: Job) -> Step:
    if not job.state.terminal:
        raise Problem(Reason.BLOCKED, "Job is not complete", job.id)
    return Step(
        CLEANUP,
        job.id,
        (
            ("kind", "job"),
            ("label", job.review.operation),
            ("revision", job.revision),
            ("fingerprint", job.review.digest),
            ("outcome", job.state.value),
        ),
        size=0,
    )


@dataclass(frozen=True)
class Cleanup:
    catalog: Catalog
    jobs: Jobs
    physical: Physical

    @property
    def store(self) -> str:
        return self.catalog.identity

    def _users(self, record: Resource) -> tuple[str, ...]:
        with self.catalog.store.read() as db:
            return protect(db, record)

    def list(self, mode: str) -> tuple[Row, ...]:
        if mode not in MODES:
            raise Problem(Reason.INVALID, "Choose a cleanup category")
        if self.jobs.store.identity() != self.store:
            raise Problem(Reason.CHANGED, "Cleanup authority changed")
        if mode == HISTORY:
            return tuple(
                Row(
                    job.id,
                    str(job.revision),
                    job.review.operation,
                    job.state.value,
                    job.review.target,
                    actions=("select",),
                )
                for job in self.jobs.history()
            )
        rows = []
        for kind in Kind:
            if kind == Kind.PROFILE:
                continue
            for record in self.catalog.list(kind):
                if category(record) == mode:
                    users = self._users(record)
                    rows.append(
                        Row(
                            record.id,
                            record.fingerprint,
                            record.label,
                            "Protected" if users else "Review required",
                            str(kind) + (": used by " + ", ".join(users) if users else ""),
                            (("kind", str(kind)), ("consumers", canonical(users))),
                            actions=() if users else ("select",),
                        )
                    )
        return tuple(rows)

    def _step(self, mode: str, key: str) -> Step:
        if mode == HISTORY:
            return _history(self.jobs.inspect_job(key))
        record = self.catalog.get(key)
        if category(record) != mode:
            raise Problem(Reason.BLOCKED, "Not eligible for this cleanup category", key)
        if users := self._users(record):
            raise Problem(Reason.BLOCKED, "Used by " + ", ".join(users), key)
        fields: Options = (
            ("kind", str(record.kind)),
            ("label", record.label),
            ("fingerprint", record.fingerprint),
            ("references", canonical(record.inputs)),
        )
        if mode != FORGET or record.kind == Kind.INSTANCE:
            return self.physical.plan(record, fields)
        return Step(CLEANUP, key, fields, size=0)

    def plan(self, value: Request) -> Review:
        keys = selection(value)
        if self.jobs.store.identity() != self.store:
            raise Problem(Reason.CHANGED, "Cleanup authority changed")
        steps = []
        blockers = [
            f"Finish active Job {job.id} first"
            for job in self.jobs.recent()
            if not job.state.terminal and job.review.operation != CLEANUP
        ]
        for key in keys:
            try:
                steps.append(self._step(value.target, key))
            except Problem as error:
                if error.reason == Reason.INTERACTIVE:
                    raise
                blockers.append(f"{key}: {error.detail}")
        return review(self.store, value, tuple(steps), tuple(blockers))

    def perform(self, step: Step, intent: str, *, recover: bool) -> Options:
        # SQLite retires these records in the same transaction as the step outcome.
        if dict(step.inputs).get("kind") == "job":
            mode = HISTORY
        else:
            mode = category(self.catalog.get(step.target))
            if mode != FORGET:
                self.physical.remove(step, intent, recover=recover)
                return removed(step, intent)
        if step != self._step(mode, step.target):
            reason = Reason.UNCERTAIN if recover else Reason.FAILED
            raise Problem(reason, "Cleanup target changed")
        return removed(step, intent)
