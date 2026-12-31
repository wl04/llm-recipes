"""Atomic admission, claim and effect receipts for one resource authority."""

import json
import re
import sqlite3
import time
from collections.abc import Callable
from contextlib import AbstractContextManager
from dataclasses import asdict, dataclass
from uuid import uuid4

from llm_recipes.application.contracts import Job, JobState, Progress, Receipt
from llm_recipes.application.jobs import (
    SESSION_OPERATIONS,
    WORKER_ACCESS_REFUSAL,
    can_run_docker_job_here,
)
from llm_recipes.application.jobs.recovery import Cursor, JobPage, WrongStore, valid_submission_key
from llm_recipes.application.models.importing import IMPORT, REGISTER, TRANSFER, Stamp, read_stamp
from llm_recipes.application.removal import CLEANUP, INSTALLATION, STORAGE, dispatched
from llm_recipes.domain.contracts import (
    Options,
    Problem,
    Reason,
    Review,
    Step,
    canonical,
    validate_options,
)
from llm_recipes.domain.json_input import document
from llm_recipes.infrastructure.database import Store
from llm_recipes.infrastructure.database.handoff import (
    LIFECYCLE,
    check_claims,
    reserve_stop,
    transfer,
)
from llm_recipes.infrastructure.database.removal import check_admission, clear_history, require_item

HISTORY_LIMIT = 512


def _decode(text: str, store: str, digest: str) -> Review:
    raw = document(text.encode())
    try:
        encoded = raw.pop("steps")
        if not isinstance(encoded, list):
            raise TypeError
        steps = tuple(
            Step(
                item["kind"],
                item["target"],
                tuple(map(tuple, item["inputs"])),
                tuple(item["requires"]),
                item["size"],
                tuple(item["access"]),
                item["allow_reuse"],
            )
            for item in encoded
        )
        # Restore only arrays owned by our versioned, canonical record.
        decoded = json.loads(text)
        review = Review(
            decoded["store"],
            decoded["operation"],
            decoded["target"],
            steps,
            tuple(map(tuple, decoded["facts"])),
            tuple(decoded["claims"]),
            decoded["offline"],
            tuple(decoded["blockers"]),
            tuple(decoded["warnings"]),
            decoded["schema"],
        )
    except (KeyError, TypeError, ValueError) as exc:
        raise Problem(Reason.INVALID, "Invalid saved approval") from exc
    if canonical(asdict(review)) != text:
        raise Problem(Reason.CHANGED, "Approval encoding changed")
    review.require(store, digest)
    return review


def _store(db: sqlite3.Connection) -> str:
    return str(db.execute("SELECT uuid FROM store").fetchone()[0])


def _receipt(db: sqlite3.Connection, submission: str) -> Receipt | None:
    row = db.execute("SELECT * FROM receipts WHERE submission=?", (submission,)).fetchone()
    if row is None:
        return None
    return Receipt(
        _store(db),
        submission,
        row["digest"],
        row["job"],
        row["admitted"],
        row["disposition"],
        bool(row["cleared"]),
    )


def _live_effects(db: sqlite3.Connection, job_id: str) -> tuple[tuple[Step, str], ...]:
    row = db.execute(
        "SELECT review,digest FROM jobs JOIN receipts ON job=id WHERE id=?", (job_id,)
    ).fetchone()
    review = _decode(row["review"], _store(db), row["digest"])
    rows = db.execute(
        "SELECT position,intent,outputs FROM steps WHERE job=? AND state='succeeded' "
        "ORDER BY position DESC",
        (job_id,),
    )
    effects = []
    for position, intent, outputs in rows:
        step = review.steps[position]
        try:
            receipt = dict(json.loads(outputs))
        except (TypeError, ValueError, RecursionError) as exc:
            raise Problem(Reason.UNCERTAIN, "Unreadable effect receipt") from exc
        if step.kind in ("start", "serve", "create") or "container" in receipt:
            effects.append((step, intent))
    return tuple(effects)


def _state(
    db: sqlite3.Connection, job_id: str, state: JobState, *, effects_accounted: bool = False
) -> None:
    pending = None
    if state.terminal and not effects_accounted and _live_effects(db, job_id):
        pending, state = state, JobState.UNCERTAIN
    db.execute(
        "UPDATE jobs SET state=?,pending_terminal=?,revision=revision+1,ended=? WHERE id=?",
        (state, pending, time.time() if state.terminal else None, job_id),
    )
    db.execute("UPDATE receipts SET disposition=? WHERE job=?", (state, job_id))
    if state in (JobState.RUNNING, JobState.CANCELLED):
        db.execute(
            "UPDATE steps SET detail='' WHERE job=? AND position=0 "
            "AND state='unstarted' AND detail=?",
            (job_id, WORKER_ACCESS_REFUSAL),
        )
    if state.terminal:
        db.execute("DELETE FROM claims WHERE job=?", (job_id,))
        expired = db.execute(
            "SELECT id FROM jobs WHERE ended IS NOT NULL AND id<>? AND id NOT IN "
            "(SELECT parent FROM jobs WHERE parent IS NOT NULL AND ended IS NULL) "
            "ORDER BY ended DESC,id LIMIT -1 OFFSET ?",
            (job_id, HISTORY_LIMIT - 1),
        ).fetchall()
        for (key,) in expired:
            _load(db, key)
            clear_history(db, key)


def _validate_progress(step: Progress) -> None:
    validate_options(step.outputs)
    for count in (step.completed, step.total):
        if count is not None and (type(count) is not int or not 0 <= count < 2**63):
            raise Problem(Reason.INVALID, "Invalid progress count")
    if step.completed is not None and step.total is not None and step.completed > step.total:
        raise Problem(Reason.INVALID, "Progress exceeds total")


def _validate_execution(
    row: sqlite3.Row, steps: list[sqlite3.Row], state: JobState, operation: str
) -> None:
    if row["pending_terminal"] is not None:
        pending = JobState(row["pending_terminal"])
        if state != JobState.UNCERTAIN or not pending.terminal or row["active_intent"] is not None:
            raise Problem(Reason.UNCERTAIN, "Inconsistent pending termination")
        state = pending
    verified = row["verified"]
    if not 0 <= verified <= len(steps):
        raise Problem(Reason.UNCERTAIN, "Invalid verified step count")
    expected = ["succeeded"] * verified
    intent = row["active_intent"]
    if intent is not None:
        if (
            state not in (JobState.RUNNING, JobState.CANCELLING, JobState.UNCERTAIN)
            or verified == len(steps)
            or not intent
            or steps[verified]["intent"] != intent
        ):
            raise Problem(Reason.UNCERTAIN, "Effect identity mismatch")
        expected.append("uncertain" if state == JobState.UNCERTAIN else "running")
    elif state == JobState.UNCERTAIN:
        raise Problem(Reason.UNCERTAIN, "Missing execution intent")
    elif state == JobState.FAILED:
        expected.append("failed")
    elif state == JobState.CANCELLED and verified < len(steps) and steps[verified]["intent"]:
        expected.append("cancelled")
    expected.extend(["unstarted"] * (len(steps) - len(expected)))
    if (
        expected != [s["state"] for s in steps]
        or (verified == len(steps)) != (state == JobState.SUCCEEDED)
        or (
            state == JobState.QUEUED
            and verified != 0
            and (operation != IMPORT or row["started"] is None)
        )
        or (
            not state.terminal
            and state != JobState.QUEUED
            and (not row["owner"] or row["started"] is None)
        )
        or (state == JobState.CANCELLING and not row["cancel_requested"])
        or (state == JobState.RUNNING and row["cancel_requested"])
    ):
        raise Problem(Reason.UNCERTAIN, "Inconsistent job and step outcomes")


def _record_outcome(db: sqlite3.Connection, job_id: str, result: str) -> None:
    if result != "uncertain":
        db.execute(
            "UPDATE jobs SET active_intent=NULL,verified=verified+? WHERE id=?",
            (int(result == "succeeded"), job_id),
        )


def _move_capture(step: Step, evidence: Options) -> bool:
    fields = dict(evidence)
    raw, directory = fields.get("capture"), fields.get("directory")
    inputs = dict(step.inputs)
    if (
        step.kind != TRANSFER
        or inputs.get("mode") != "move"
        or not isinstance(raw, str)
        or not isinstance(directory, str)
        or evidence != (("capture", raw), ("directory", directory))
        or re.fullmatch(r"\[[0-9]+,[1-9][0-9]*\]", directory) is None
    ):
        return False
    try:
        captured, expected = read_stamp(raw), read_stamp(inputs.get("stamp"))
    except Problem:
        return False
    return canonical(captured) == raw and captured[:4] == expected[:4]


def _import_reset(step: Step, previous: Options, outcome: Progress) -> bool:
    if outcome != Progress("unstarted", outputs=outcome.outputs):
        return False
    if not outcome.outputs:
        return True
    return _move_capture(step, outcome.outputs) and previous == outcome.outputs


def _load(db: sqlite3.Connection, job_id: str) -> Job:
    row = db.execute(
        "SELECT j.*,r.digest,r.disposition,r.cleared FROM jobs j "
        "JOIN receipts r ON r.job=j.id WHERE id=?",
        (job_id,),
    ).fetchone()
    if row is None:
        receipt = db.execute("SELECT cleared FROM receipts WHERE job=?", (job_id,)).fetchone()
        if receipt and not receipt[0]:
            raise Problem(Reason.UNCERTAIN, "Admitted job detail unavailable")
        raise Problem(Reason.MISSING, "History cleared" if receipt else "Job not found", job_id)
    review = _decode(row["review"], _store(db), row["digest"])
    steps = db.execute("SELECT * FROM steps WHERE job=? ORDER BY position", (job_id,)).fetchall()
    if [s["position"] for s in steps] != list(range(len(review.steps))):
        raise Problem(Reason.UNCERTAIN, "Incomplete step journal")
    try:
        progress = tuple(
            Progress(
                s["state"],
                s["detail"],
                s["completed"],
                s["total"],
                tuple(map(tuple, json.loads(s["outputs"]))),
            )
            for s in steps
        )
        state = JobState(row["state"])
        for step in progress:
            _validate_progress(step)
        _validate_execution(row, steps, state, review.operation)
    except (TypeError, ValueError, RecursionError) as exc:
        raise Problem(Reason.UNCERTAIN, "Invalid step evidence") from exc
    claims = {r[0] for r in db.execute("SELECT key FROM claims WHERE job=?", (job_id,))}
    if (
        row["cleared"]
        or row["disposition"] != state
        or state.terminal != (row["ended"] is not None)
    ):
        raise Problem(Reason.UNCERTAIN, "Contradictory submission status")
    if state != JobState.QUEUED and not state.terminal and claims != set(review.claims):
        raise Problem(Reason.UNCERTAIN, "Missing reservations for active work")
    captured = False
    for position, item in enumerate(steps):
        unstarted = item["state"] == "unstarted"
        capture = (
            review.operation == IMPORT
            and position == row["verified"]
            and _move_capture(review.steps[position], progress[position].outputs)
        )
        captured |= capture
        if unstarted != (item["intent"] is None) or (
            unstarted
            and (
                (item["outputs"] != "[]" and not capture)
                or item["completed"] is not None
                or item["total"] is not None
            )
        ):
            raise Problem(Reason.UNCERTAIN, "Contradictory execution evidence")
    actions: tuple[str, ...] = ()
    if state == JobState.QUEUED:
        eligible = (
            row["owner"] is None
            and (row["started"] is None or review.operation == IMPORT)
            and not row["cancel_requested"]
            and claims == set(review.claims)
        )
        actions = ("resume_queued", "cancel") if eligible else ()
    elif state == JobState.RUNNING:
        actions = ("cancel", "reconcile")
    elif state in (JobState.UNCERTAIN, JobState.CANCELLING):
        actions = ("reconcile",)
    elif state == JobState.BLOCKED:
        actions = (
            ("resume_queued", "cancel")
            if review.operation == IMPORT and not row["cancel_requested"]
            else ("cancel",)
        )
    elif state == JobState.FAILED and review.operation != CLEANUP:
        actions = ("retry_failed",)
    if captured:
        actions = tuple(action for action in actions if action != "cancel")
    return Job(
        job_id,
        review,
        state,
        row["revision"],
        progress,
        actions,
        row["attempt"],
        row["started"],
        row["ended"],
        bool(row["cancel_requested"]),
    )


def _lineage(db: sqlite3.Connection, review: Review) -> tuple[str | None, int]:
    facts = dict(review.facts)
    if "retry_job" not in facts and "retry_revision" not in facts:
        return None, 1
    key, revision = facts.get("retry_job"), facts.get("retry_revision")
    if not isinstance(key, str) or type(revision) is not int:
        raise Problem(Reason.INVALID, "Invalid retry lineage")
    parent = _load(db, key)
    failed = tuple(
        asdict(step)
        for step, progress in zip(parent.review.steps, parent.progress, strict=True)
        if progress.state == "failed"
    )
    if (
        parent.state != JobState.FAILED
        or parent.revision != revision
        or parent.review.operation != review.operation
        or parent.review.target != review.target
        or canonical(failed) != canonical(tuple(asdict(step) for step in review.steps))
    ):
        raise Problem(Reason.CHANGED, "Retry must match the confirmed failed steps", key)
    return key, parent.attempt + 1


def _owned(db: sqlite3.Connection, job_id: str, owner: str) -> Job:
    job = _load(db, job_id)
    row = db.execute("SELECT owner FROM jobs WHERE id=?", (job_id,)).fetchone()
    claims = {r[0] for r in db.execute("SELECT key FROM claims WHERE job=?", (job_id,))}
    if (
        not owner
        or owner != row[0]
        or claims != set(job.review.claims)
        or job.state not in (JobState.RUNNING, JobState.CANCELLING)
    ):
        raise Problem(Reason.CONFLICT, "Worker no longer owns this operation")
    return job


@dataclass(frozen=True)
class Jobs:
    store: Store

    def worker_lock(self, job_id: str) -> AbstractContextManager[bool]:
        self.inspect_job(job_id)
        return self.store.worker_lock(job_id)

    def reconcile(
        self, job_id: str, revision: int, probe: Callable[[Step, str], Progress | None]
    ) -> Job:
        """The probe must verify the exact effect and termination of external writers."""
        with self.worker_lock(job_id) as acquired:
            if not acquired:
                raise Problem(Reason.BLOCKED, "Worker still owns this operation")
            with self.store.read() as db:
                job = _load(db, job_id)
                if job.revision != revision or job.state not in (
                    JobState.RUNNING,
                    JobState.CANCELLING,
                    JobState.UNCERTAIN,
                ):
                    raise Problem(Reason.CHANGED, "Reconciliation is not available")
                intents = db.execute(
                    "SELECT position,intent FROM steps WHERE job=? "
                    "AND state IN ('running','uncertain')",
                    (job_id,),
                ).fetchall()
                pending = db.execute(
                    "SELECT pending_terminal FROM jobs WHERE id=?", (job_id,)
                ).fetchone()[0]
                if not intents and job.state == JobState.CANCELLING:
                    pending = JobState.CANCELLED
                effects = _live_effects(db, job_id) if pending else ()
            if pending:
                verified = all(
                    (proof := probe(step, token)) is not None and proof.state == "cancelled"
                    for step, token in effects
                )
                with self.store.transaction(journal=True) as db:
                    if (
                        _load(db, job_id) != job
                        or _live_effects(db, job_id) != effects
                        or (job.state == JobState.UNCERTAIN and not effects)
                    ):
                        raise Problem(Reason.CHANGED, "Live effects changed during inspection")
                    _state(db, job_id, JobState(pending), effects_accounted=verified)
                    return _load(db, job_id)
            evidence = None
            if intents:
                if len(intents) != 1 or not intents[0][1]:
                    raise Problem(Reason.UNCERTAIN, "Ambiguous execution journal")
                position, token = intents[0]
                evidence = probe(job.review.steps[position], token)
            with self.store.transaction(journal=True) as db:
                if _load(db, job_id).revision != revision:
                    raise Problem(Reason.CHANGED, "Job changed during inspection")
                state = JobState.BLOCKED
                if intents:
                    position, token = intents[0]
                    previous = job.progress[position]
                    build = job.review.steps[position].kind == "build-image"
                    detail = previous.detail if build and previous.state == "uncertain" else ""
                    outcome = evidence or Progress(
                        "uncertain", detail or "External outcome unknown"
                    )
                    if outcome.state == "unstarted":
                        if (
                            job.review.operation != IMPORT
                            or job.cancel_requested
                            or not _import_reset(
                                job.review.steps[position], previous.outputs, outcome
                            )
                        ):
                            raise Problem(Reason.INVALID, "Invalid import reset evidence")
                        db.execute(
                            "UPDATE steps SET state='unstarted',intent=NULL,outputs=?,detail='',"
                            "completed=NULL,total=NULL WHERE intent=? AND job=?",
                            (canonical(outcome.outputs), token, job_id),
                        )
                        _record_outcome(db, job_id, outcome.state)
                        _state(db, job_id, JobState.BLOCKED)
                        return _load(db, job_id)
                    _validate_progress(outcome)
                    outcome = transfer(db, job, token, outcome)
                    transferred = job.review.operation in LIFECYCLE and outcome.state == "succeeded"
                    import_proven = job.review.operation == IMPORT and outcome.state == "succeeded"
                    if (
                        job.cancel_requested
                        and outcome.state != "cancelled"
                        and not (transferred or import_proven)
                    ):
                        outcome = Progress(
                            "uncertain",
                            "Confirm termination before cancellation",
                            outcome.completed,
                            outcome.total,
                            outcome.outputs,
                        )
                    outputs = outcome.outputs or previous.outputs
                    validate_options(outputs)
                    if outcome.state not in ("succeeded", "failed", "cancelled", "uncertain"):
                        raise Problem(Reason.INVALID, "Invalid recovery evidence")
                    db.execute(
                        "UPDATE steps SET state=?,outputs=?,detail=?,"
                        "completed=COALESCE(?,completed),"
                        "total=COALESCE(?,total) WHERE intent=? AND job=?",
                        (
                            outcome.state,
                            canonical(outputs),
                            outcome.detail,
                            outcome.completed,
                            outcome.total,
                            token,
                            job_id,
                        ),
                    )
                    _record_outcome(db, job_id, outcome.state)
                    if outcome.state == "uncertain":
                        state = JobState.UNCERTAIN
                    elif outcome.state != "succeeded" or position == len(job.progress) - 1:
                        state = JobState(outcome.state)
                    elif job.cancel_requested:
                        state = JobState.CANCELLED
                elif job.state == JobState.UNCERTAIN:
                    raise Problem(Reason.UNCERTAIN, "Missing external intent")
                _state(
                    db,
                    job_id,
                    state,
                    effects_accounted=(
                        job.review.operation in LIFECYCLE and state == JobState.SUCCEEDED
                    ),
                )
                return _load(db, job_id)

    def inspect_submission(self, submission_id: str) -> Receipt | None:
        with self.store.read() as db:
            return _receipt(db, submission_id)

    def submission_evidence(self, store: str, key: str) -> tuple[Receipt | None, Job | None]:
        if not valid_submission_key(key):
            raise Problem(Reason.INVALID, "Invalid submission key")
        with self.store.read() as db:
            if _store(db) != store:
                raise WrongStore()
            receipt = _receipt(db, key)
            if receipt is None or receipt.history_cleared:
                return receipt, None
            if not db.execute("SELECT 1 FROM jobs WHERE id=?", (receipt.job_id,)).fetchone():
                return receipt, None
            return receipt, _load(db, receipt.job_id)

    def search_history(
        self, store: str, text: str, *, after: Cursor | None = None, limit: int = 25
    ) -> JobPage:
        if len(text) > 128 or not 1 <= limit <= 50:
            raise Problem(Reason.INVALID, "Invalid history search or page size")
        return self._job_page(store, text.casefold().strip(), after, limit, attention=False)

    def attention(self, store: str, *, after: Cursor | None = None) -> JobPage:
        return self._job_page(store, "", after, 25, attention=True)

    def _job_page(
        self, store: str, text: str, after: Cursor | None, limit: int, *, attention: bool
    ) -> JobPage:
        with self.store.read() as db:
            if _store(db) != store:
                raise WrongStore()
            db.create_function("fold", 1, str.casefold, deterministic=True)
            before, admitted, key = after or (None, None, None)
            rows = db.execute(
                "WITH candidates AS ("
                " SELECT j.id, coalesce(j.ended,r.admitted) AS instant, r.admitted,"
                " j.state, j.review FROM jobs j JOIN receipts r ON r.job=j.id"
                " WHERE (? AND j.state IN ('queued','blocked','needs_reconciliation',"
                " 'cancel_requested','failed')) OR (NOT ? AND j.ended IS NOT NULL)"
                ") SELECT id, instant, admitted FROM candidates"
                " WHERE (? IS NULL OR (instant,admitted,id)<(?,?,?))"
                " AND (?='' OR instr(fold(id || ' ' || state || ' ' ||"
                " json_extract(review,'$.operation') || ' ' ||"
                " json_extract(review,'$.target')),?)>0)"
                " ORDER BY instant DESC, admitted DESC, id DESC LIMIT ?",
                (attention, attention, before, before, admitted, key, text, text, limit + 1),
            ).fetchall()
            page = rows[:limit]
            return JobPage(
                tuple(_load(db, row["id"]) for row in page),
                (page[-1]["instant"], page[-1]["admitted"], page[-1]["id"])
                if len(rows) > limit
                else None,
            )

    def inspect_job(self, job_id: str) -> Job:
        with self.store.read() as db:
            return _load(db, job_id)

    def successful_import(self, destination: str) -> Job | None:
        """Find the last completed local import registered at this destination."""
        with self.store.read() as db:
            row = db.execute(
                "SELECT id FROM jobs WHERE state=? AND json_extract(review,'$.operation')=? "
                "AND json_extract(review,'$.steps[#-1].kind')=? "
                "AND json_extract(review,'$.steps[#-1].target')=? "
                "ORDER BY ended DESC,id LIMIT 1",
                (JobState.SUCCEEDED, IMPORT, REGISTER, destination),
            ).fetchone()
            return _load(db, row[0]) if row else None

    def history(self) -> tuple[Job, ...]:
        with self.store.read() as db:
            rows = db.execute("SELECT id FROM jobs WHERE ended IS NOT NULL ORDER BY ended DESC,id")
            return tuple(_load(db, key) for (key,) in rows)

    def recent(self) -> tuple[Job, ...]:
        with self.store.read() as db:
            rows = db.execute(
                "SELECT job FROM receipts JOIN jobs ON job=id "
                "WHERE ended IS NULL ORDER BY admitted DESC, job"
            )
            active = tuple(_load(db, row[0]) for row in rows)
            rows = db.execute(
                "SELECT job FROM receipts JOIN jobs ON job=id "
                "WHERE ended IS NOT NULL ORDER BY ended DESC, admitted DESC, job LIMIT 100"
            )
            return active + tuple(_load(db, row[0]) for row in rows)

    def admit(self, review: Review, submission_id: str) -> Receipt:
        receipt, _ = self.submit(review, submission_id)
        return receipt

    def submit(self, review: Review, submission_id: str) -> tuple[Receipt, bool]:
        """Only the admission winner may request the initial worker."""
        if not valid_submission_key(submission_id):
            raise Problem(Reason.INVALID, "Invalid submission key")
        with self.store.transaction(journal=True) as db:
            previous = _receipt(db, submission_id)
            if previous:
                if previous.digest != review.digest:
                    raise Problem(Reason.CONFLICT, "Submission already used for another approval")
                return previous, False
            review.require(_store(db), review.digest)
            parent, attempt = _lineage(db, review)
            check_admission(db, review)
            check_claims(db, review)
            active = db.execute(
                "SELECT r.job FROM receipts r LEFT JOIN jobs j ON j.id=r.job "
                "WHERE r.disposition NOT IN ('succeeded','cancelled','failed') "
                "OR (r.cleared=0 AND j.id IS NULL) OR (j.id IS NOT NULL AND "
                "(j.ended IS NULL OR r.disposition!=j.state OR r.cleared!=0))"
            )
            for row in active:
                job = _load(db, row[0])
                if job.state == JobState.QUEUED and "resume_queued" not in job.actions:
                    raise Problem(Reason.UNCERTAIN, "Inconsistent queued reservation")
            encoded = canonical(asdict(review))
            _decode(encoded, review.store, review.digest)
            job_id = str(uuid4())
            admitted = time.time()
            db.execute(
                "INSERT INTO receipts VALUES (?,?,?,?,?,0)",
                (submission_id, review.digest, job_id, admitted, JobState.QUEUED),
            )
            db.execute(
                "INSERT INTO jobs(id,review,state,parent,attempt) VALUES (?,?,?,?,?)",
                (job_id, encoded, JobState.QUEUED, parent, attempt),
            )
            db.executemany(
                "INSERT INTO steps(job,position) VALUES (?,?)",
                ((job_id, i) for i in range(len(review.steps))),
            )
            db.executemany(
                "INSERT INTO claims VALUES (?,?)", ((key, job_id) for key in sorted(review.claims))
            )
            receipt = Receipt(
                review.store, submission_id, review.digest, job_id, admitted, "queued"
            )
            return receipt, True

    def queue_import(self, job_id: str, revision: int) -> Job:
        with self.worker_lock(job_id) as acquired:
            if not acquired:
                raise Problem(Reason.BLOCKED, "Worker still owns this operation")
            with self.store.transaction(journal=True) as db:
                job = _load(db, job_id)
                if (
                    job.revision != revision
                    or job.state != JobState.BLOCKED
                    or job.review.operation != IMPORT
                    or "resume_queued" not in job.actions
                ):
                    raise Problem(Reason.CHANGED, "Blocked import no longer eligible")
                db.execute("UPDATE jobs SET owner=NULL WHERE id=?", (job_id,))
                _state(db, job_id, JobState.QUEUED)
                return _load(db, job_id)

    def record_worker_access_refusal(self, expected: Job) -> None:
        """Record a preclaim observation only while the same approval is resumable."""
        with self.store.transaction(journal=True) as db:
            job = _load(db, expected.id)
            if (
                job.review.operation not in SESSION_OPERATIONS
                or job.review.store != expected.review.store
                or job.review.digest != expected.review.digest
                or job.revision != expected.revision
                or not can_run_docker_job_here(job, offline=False)
            ):
                return
            db.execute(
                "UPDATE steps SET detail=? WHERE job=? AND position=0 "
                "AND state='unstarted' AND detail=''",
                (WORKER_ACCESS_REFUSAL, job.id),
            )

    def claim(self, job_id: str, revision: int, owner: str, digest: str) -> bool:
        with self.store.transaction(journal=True) as db:
            job = _load(db, job_id)
            if job.state != JobState.QUEUED or job.revision != revision:
                return False
            if not owner or "resume_queued" not in job.actions or digest != job.review.digest:
                raise Problem(Reason.UNCERTAIN, "Approval, owner or claims changed")
            db.execute(
                "UPDATE jobs SET owner=?, started=COALESCE(started,?) WHERE id=?",
                (owner, time.time(), job_id),
            )
            _state(db, job_id, JobState.RUNNING)
            return True

    def begin(self, job_id: str, owner: str, position: int) -> str | None:
        with self.store.transaction(journal=True) as db:
            job = _owned(db, job_id, owner)
            if (
                not 0 <= position < len(job.progress)
                or any(p.state != "succeeded" for p in job.progress[:position])
                or any(p.state != "unstarted" for p in job.progress[position:])
            ):
                raise Problem(Reason.CONFLICT, "Step not eligible")
            if job.state == JobState.CANCELLING:
                _state(db, job_id, JobState.CANCELLED)
                return None
            intent = str(uuid4())
            try:
                reserve_stop(db, job.review, intent)
            except Problem as exc:
                db.execute(
                    "UPDATE steps SET detail=? WHERE job=? AND position=?",
                    (exc.detail, job_id, position),
                )
                _state(db, job_id, JobState.BLOCKED)
                return None
            db.execute(
                "UPDATE steps SET intent=?,state='running' WHERE job=? AND position=?",
                (intent, job_id, position),
            )
            db.execute("UPDATE jobs SET active_intent=? WHERE id=?", (intent, job_id))
            _state(db, job_id, JobState.RUNNING)
            return intent

    def guard_removal(self, intent: str, step: Step, *, dispatch: bool = False) -> None:
        """Authorize at most one quarantine or image removal, then guard that exact effect."""
        context = self.store.transaction(journal=True) if dispatch else self.store.read()
        with context as db:
            row = db.execute(
                "SELECT job,position FROM steps WHERE intent=? "
                "AND state IN ('running','uncertain')",
                (intent,),
            ).fetchone()
            if not row:
                raise Problem(Reason.UNCERTAIN, "Missing active cleanup intent")
            job = _load(db, row["job"])
            position = row["position"]
            if (
                job.review.operation != CLEANUP
                or job.review.target not in (STORAGE, INSTALLATION)
                or job.review.steps[position] != step
            ):
                raise Problem(Reason.UNCERTAIN, "Cleanup intent or approval changed")
            require_item(db, job.review.target, step)
            previous = job.progress[position].outputs
            evidence = dispatched(step, intent)
            if dispatch:
                if previous or job.state != JobState.RUNNING:
                    raise Problem(Reason.CONFLICT, "Cleanup cancelled or previously dispatched")
                db.execute(
                    "UPDATE steps SET outputs=? WHERE intent=?", (canonical(evidence), intent)
                )
                _state(db, job.id, job.state)
            elif not previous:
                raise Problem(Reason.FAILED, "Removal was not dispatched")
            elif previous != evidence:
                raise Problem(Reason.UNCERTAIN, "Removal dispatch evidence changed")

    def record_launch(self, intent: str, step: Step, launch: Options) -> None:
        if step.kind not in ("convert", "verify", "start", "benchmark"):
            raise Problem(Reason.INVALID, "Unexpected preparation launch")
        self._bind(intent, step.kind, step.target, launch)

    def record_creation(self, intent: str, step: Step, launch: Options, container: str) -> None:
        if (
            step.kind not in ("convert", "benchmark", "verify")
            or not launch
            or "created" in dict(launch)
        ):
            raise Problem(Reason.INVALID, "Expected the original launch")
        receipt: Options = (*launch, ("created", container))
        if step.kind in ("benchmark", "verify"):
            receipt = (*receipt, ("start_authorized", False))
        self._bind(
            intent,
            step.kind,
            step.target,
            receipt,
            previous=launch,
            allow_cancelling=step.kind in ("benchmark", "verify"),
        )

    def authorize_temporary_start(
        self, intent: str, step: Step, launch: Options, container: str
    ) -> None:
        """Commit dispatch authority only if cancellation has not won the transaction."""
        if step.kind not in ("benchmark", "verify"):
            raise Problem(Reason.INVALID, "Not a temporary service")
        receipt: Options = (*launch, ("created", container))
        self._bind(
            intent,
            step.kind,
            step.target,
            (*receipt, ("start_authorized", True)),
            previous=(*receipt, ("start_authorized", False)),
        )

    def require_verification(self, intent: str, step: Step) -> None:
        """Reject further probes once the exact verification has been cancelled."""
        with self.store.read() as db:
            row = db.execute(
                "SELECT job,position FROM steps WHERE intent=? AND state='running'", (intent,)
            ).fetchone()
            if not row or step.kind not in ("verify", "verify-live"):
                raise Problem(Reason.UNCERTAIN, "Missing active verification")
            job = _load(db, row["job"])
            if job.review.steps[row["position"]] != step or job.state != JobState.RUNNING:
                raise Problem(Reason.CHANGED, "Verification no longer authorized")

    def launch(self, intent: str) -> Options:
        return self._pending(intent)

    def record_installation_stage(self, intent: str, step: Step, proof: str) -> None:
        if step.kind != "benchmark.install" or not re.fullmatch("[a-f0-9]{64}", proof):
            raise Problem(Reason.INVALID, "Invalid installation stage")
        self._bind(intent, step.kind, step.target, (("stage", proof),))

    def installation_stage(self, intent: str) -> str | None:
        evidence = self._pending(intent)
        if not evidence:
            return None
        proof = dict(evidence).get("stage")
        if (
            not isinstance(proof, str)
            or evidence != (("stage", proof),)
            or not re.fullmatch("[a-f0-9]{64}", proof)
        ):
            raise Problem(Reason.UNCERTAIN, "Contradictory installation stage evidence")
        return proof

    def record_staging(self, intent: str, sha256: str, device: int, inode: int) -> None:
        """Bind a verified staging inode before publication, not ownership of the destination."""
        evidence: Options = (("sha256", sha256), ("device", device), ("inode", inode))
        self._bind(intent, "download", sha256, evidence)

    def record_import_stage(
        self, intent: str, step: Step, stamp: Stamp, directory: tuple[int, int]
    ) -> None:
        if step.kind != TRANSFER:
            raise Problem(Reason.INVALID, "Not a local import transfer")
        self._bind(
            intent,
            step.kind,
            step.target,
            (
                ("stage", canonical(stamp)),
                ("directory", canonical(directory)),
            ),
        )

    def record_import_capture(
        self, intent: str, step: Step, stamp: Stamp, directory: tuple[int, int]
    ) -> None:
        """Seal the exact stamp of an approved file in durable Move quarantine."""
        identity = canonical(directory)
        captured = (("capture", canonical(stamp)), ("directory", identity))
        if not _move_capture(step, captured):
            raise Problem(Reason.CHANGED, "Move capture differs from the approved file")
        self._bind(
            intent,
            step.kind,
            step.target,
            captured,
            previous=(("stage", dict(step.inputs)["stamp"]), ("directory", identity)),
            allow_cancelling=True,
        )

    def record_import_publication(self, intent: str, step: Step, stamp: Stamp) -> None:
        """Extend the active stage only after its file was published."""
        with self.store.transaction(journal=True) as db:
            row = db.execute(
                "SELECT job,position FROM steps WHERE intent=? AND state='running'", (intent,)
            ).fetchone()
            if not row:
                raise Problem(Reason.CONFLICT, "Missing active import intent")
            job = _load(db, row["job"])
            position = row["position"]
            if (
                job.review.operation != IMPORT
                or step.kind != TRANSFER
                or job.review.steps[position] != step
                or job.state not in (JobState.RUNNING, JobState.CANCELLING)
            ):
                raise Problem(Reason.CHANGED, "Import publication no longer authorized")
            previous = job.progress[position].outputs
            fields = dict(previous)
            raw, directory = fields.get("stage"), fields.get("directory")
            if _move_capture(step, previous):
                raw = fields.get("capture")
            elif dict(step.inputs).get("mode") == "move":
                raise Problem(Reason.CONFLICT, "Move capture receipt is missing")
            elif not isinstance(directory, str) or previous != (
                ("stage", raw),
                ("directory", directory),
            ):
                raise Problem(Reason.CONFLICT, "Missing or reused import stage")
            if not isinstance(raw, str):
                raise Problem(Reason.CONFLICT, "Missing or reused import stage")
            staged = read_stamp(raw)
            # Publication can update ctime without changing the staged file identity.
            if raw != canonical(staged) or staged[:4] != stamp[:4]:
                raise Problem(Reason.CHANGED, "Import publication differs from the staged file")
            db.execute(
                "UPDATE steps SET outputs=? WHERE intent=?",
                (canonical((*previous, ("published", canonical(stamp)))), intent),
            )
            _state(db, job.id, job.state)

    def import_job(self, intent: str) -> Job:
        with self.store.read() as db:
            row = db.execute("SELECT job FROM steps WHERE intent=?", (intent,)).fetchone()
            if row is None:
                raise Problem(Reason.UNCERTAIN, "Import intent unavailable")
            return _load(db, row["job"])

    def import_evidence(self, intent: str) -> Options:
        return self._pending(intent)

    def report_import(self, intent: str, step: Step, count: int) -> None:
        if step.kind != TRANSFER or step.size is None or not 0 <= count <= step.size:
            raise Problem(Reason.INVALID, "Invalid local import progress")
        with self.store.transaction(journal=True) as db:
            db.execute(
                "UPDATE steps SET completed=?,total=? WHERE intent=? AND state='running'",
                (count, step.size, intent),
            )

    def record_registration(self, intent: str, step: Step, key: str, fingerprint: str) -> None:
        if step.kind not in ("register-cache", REGISTER):
            raise Problem(Reason.INVALID, "Not a model registration")
        self._bind(intent, step.kind, step.target, (("model", key), ("proof", fingerprint)))

    def _bind(
        self,
        intent: str,
        kind: str,
        target: str,
        evidence: Options,
        *,
        previous: Options = (),
        allow_cancelling: bool = False,
    ) -> None:
        validate_options(evidence)
        with self.store.transaction(journal=True) as db:
            row = db.execute(
                "SELECT job,position,outputs FROM steps WHERE intent=? AND state='running'",
                (intent,),
            ).fetchone()
            if not row or row["outputs"] != canonical(previous):
                raise Problem(Reason.CONFLICT, "Missing or reused staging intent")
            job = _load(db, row["job"])
            step = job.review.steps[row["position"]]
            authorized = job.state == JobState.RUNNING or (
                allow_cancelling and job.state == JobState.CANCELLING
            )
            if not authorized or step.kind != kind or step.target != target:
                raise Problem(Reason.CHANGED, "Staging no longer authorized")
            db.execute("UPDATE steps SET outputs=? WHERE intent=?", (canonical(evidence), intent))
            _state(db, job.id, job.state)

    def _pending(self, intent: str) -> Options:
        with self.store.read() as db:
            row = db.execute("SELECT job,position FROM steps WHERE intent=?", (intent,)).fetchone()
            if not row:
                raise Problem(Reason.UNCERTAIN, "Staging journal unavailable")
            job = _load(db, row["job"])
            progress = job.progress[int(row["position"])]
            if progress.state not in ("running", "uncertain"):
                raise Problem(Reason.CHANGED, "Inactive publication intent")
            return progress.outputs

    def staging(self, intent: str, sha256: str) -> tuple[int, int] | None:
        fields = dict(self._pending(intent))
        if not fields or fields.get("reused") is True:
            return None
        device, inode = fields.get("device"), fields.get("inode")
        if fields.get("sha256") != sha256 or type(device) is not int or type(inode) is not int:
            raise Problem(Reason.UNCERTAIN, "Contradictory staging evidence")
        return device, inode

    def registration(self, intent: str) -> tuple[str, str]:
        fields = dict(self._pending(intent))
        if not fields:
            raise Problem(Reason.MISSING, "Registration did not reach publication", intent)
        key, proof = fields.get("model"), fields.get("proof")
        if not isinstance(key, str) or not isinstance(proof, str):
            raise Problem(Reason.UNCERTAIN, "Registration evidence incomplete")
        return key, proof

    def finish(self, job_id: str, owner: str, intent: str, progress: Progress) -> Job:
        _validate_progress(progress)
        with self.store.transaction(journal=True) as db:
            job = _owned(db, job_id, owner)
            if progress.state not in ("succeeded", "failed", "uncertain", "cancelled"):
                raise Problem(Reason.INVALID, "Unsupported step outcome")
            progress = transfer(db, job, intent, progress)
            transferred = job.review.operation in LIFECYCLE and progress.state == "succeeded"
            if job.cancel_requested and progress.state != "cancelled" and not transferred:
                progress = Progress(
                    "uncertain",
                    "Confirm termination before cancellation",
                    progress.completed,
                    progress.total,
                    # Import recovery needs the bound evidence until it can verify the effect.
                    () if job.review.operation == IMPORT else progress.outputs,
                )
            changed = db.execute(
                "UPDATE steps SET state=?,detail=?,outputs=COALESCE(?,outputs),completed=?,total=? "
                "WHERE job=? AND intent=? AND state='running'",
                (
                    progress.state,
                    progress.detail,
                    canonical(progress.outputs) if progress.outputs else None,
                    progress.completed,
                    progress.total,
                    job_id,
                    intent,
                ),
            )
            if changed.rowcount != 1:
                raise Problem(Reason.CONFLICT, "Mismatched effect receipt")
            _record_outcome(db, job_id, progress.state)
            if progress.state == "uncertain":
                state = JobState.UNCERTAIN
            elif progress.state == "failed":
                state = JobState.FAILED
            elif progress.state == "cancelled" or (
                job.state == JobState.CANCELLING and not transferred
            ):
                state = JobState.CANCELLED
            elif any(step.state == "unstarted" for step in job.progress):
                state = JobState.CANCELLED if job.cancel_requested else JobState.RUNNING
            else:
                state = JobState.SUCCEEDED
            _state(db, job_id, state, effects_accounted=transferred)
            return _load(db, job_id)

    def block(self, job_id: str, owner: str, position: int, detail: str) -> Job:
        with self.store.transaction(journal=True) as db:
            job = _owned(db, job_id, owner)
            if any(step.state == "running" for step in job.progress):
                raise Problem(Reason.UNCERTAIN, "Cannot block an active effect")
            db.execute(
                "UPDATE steps SET detail=? WHERE job=? AND position=?", (detail, job_id, position)
            )
            _state(db, job_id, JobState.CANCELLED if job.cancel_requested else JobState.BLOCKED)
            return _load(db, job_id)

    def cancel(self, job_id: str, revision: int) -> Job:
        with self.store.transaction(journal=True) as db:
            job = _load(db, job_id)
            if job.revision != revision or "cancel" not in job.actions:
                raise Problem(Reason.CHANGED, "Cancellation not available")
            db.execute("UPDATE jobs SET cancel_requested=1 WHERE id=?", (job_id,))
            _state(
                db,
                job_id,
                JobState.CANCELLING if job.state == JobState.RUNNING else JobState.CANCELLED,
            )
            return _load(db, job_id)

    def clear(self, job_id: str, revision: int) -> None:
        with self.store.transaction() as db:
            job = _load(db, job_id)
            if not job.state.terminal or job.revision != revision:
                raise Problem(Reason.BLOCKED, "Cannot clear active or changed job")
            clear_history(db, job_id)
