"""Validate cleanup under the same write lock as admission or retirement."""

import sqlite3

from llm_recipes.application.catalog import Kind, Resource
from llm_recipes.application.contracts import Job, Progress
from llm_recipes.application.models.pins import projector_pin
from llm_recipes.application.removal import (
    CLEANUP,
    FORGET,
    HISTORY,
    MAX_ITEMS,
    MODES,
    RESERVATION,
    category,
    dispatched,
    removed,
)
from llm_recipes.domain.contracts import Problem, Reason, Review, Step
from llm_recipes.domain.json_input import document

from .catalog import _load
from .reservations import require_available


def protect(db: sqlite3.Connection, record: Resource) -> tuple[str, ...]:
    users = {row[0] for row in db.execute("SELECT consumer FROM edges WHERE input=?", (record.id,))}
    if record.kind == Kind.ARTIFACT and record.ownership:
        # A source pin can precede the blob and survive an interrupted conversion.
        sha256 = document(record.payload.encode()).get("sha256")
        pins = db.execute(
            "SELECT * FROM resources WHERE kind=? AND id IN (SELECT input FROM edges)",
            (Kind.PROJECTOR_PIN,),
        )
        for row in pins:
            pin = _load(db, row)
            if projector_pin(pin).sha256 == sha256:
                users.add(pin.id)
    # A registered variant needs its discovery source. An unpinned profile can
    # also consume an installation or a conversion through a shared input.
    role = {Kind.MODEL: "variant", Kind.INSTALLATION: "release", Kind.CONVERSION: "source"}
    for name, key in record.inputs:
        if role.get(record.kind) != name:
            continue
        users.update(
            row[0]
            for row in db.execute(
                "SELECT id FROM resources JOIN edges ON consumer=id "
                "WHERE input=? AND (kind IN ('profile','instance') OR (kind='conversion' AND ?))",
                (key, record.kind == Kind.MODEL),
            )
        )
    if (
        record.kind == Kind.INSTANCE
        and db.execute(
            "SELECT 1 FROM endpoints WHERE instance=? "
            "UNION ALL SELECT 1 FROM leases WHERE instance=?",
            (record.id, record.id),
        ).fetchone()
    ):
        users.add("managed endpoint")
    return tuple(sorted(users))


def require_item(db: sqlite3.Connection, mode: str, step: Step) -> None:
    fields = dict(step.inputs)
    if step.kind != CLEANUP or step.requires or step.allow_reuse:
        raise Problem(Reason.INVALID, "Invalid cleanup step")
    if mode == HISTORY:
        row = db.execute(
            "SELECT revision,digest FROM jobs JOIN receipts ON id=job WHERE id=? "
            "AND ended IS NOT NULL AND cleared=0 AND disposition=state "
            "AND state IN ('succeeded','failed','cancelled')",
            (step.target,),
        ).fetchone()
        revision = fields.get("revision")
        if (
            not row
            or type(revision) is not int
            or tuple(row) != (revision, fields.get("fingerprint"))
        ):
            raise Problem(Reason.CHANGED, "Terminal job changed", step.target)
        return
    row = db.execute("SELECT * FROM resources WHERE id=?", (step.target,)).fetchone()
    if row is None:
        raise Problem(Reason.CHANGED, "Removal target missing", step.target)
    record = _load(db, row)
    if (
        category(record) != mode
        or record.kind != fields.get("kind")
        or record.fingerprint != fields.get("fingerprint")
        or protect(db, record)
    ):
        raise Problem(Reason.CHANGED, "Removal target or its consumers changed", step.target)


def check_admission(db: sqlite3.Connection, review: Review) -> None:
    require_available(db)
    if review.operation != CLEANUP:
        if RESERVATION in review.claims or any(step.kind == CLEANUP for step in review.steps):
            raise Problem(Reason.INVALID, "Unexpected cleanup reservation")
        return
    if (
        review.target not in MODES
        or review.claims != (RESERVATION,)
        or len(review.steps) > MAX_ITEMS
        or len({step.target for step in review.steps}) != len(review.steps)
    ):
        raise Problem(Reason.INVALID, "Invalid cleanup scope")
    if db.execute(
        "SELECT 1 FROM jobs WHERE ended IS NULL UNION ALL SELECT 1 FROM claims "
        "UNION ALL SELECT 1 FROM leases UNION ALL SELECT 1 FROM endpoints WHERE intent IS NOT NULL "
        "UNION ALL SELECT 1 FROM clients WHERE pending IS NOT NULL LIMIT 1"
    ).fetchone():
        raise Problem(Reason.CONFLICT, "Finish active work and reconcile pending effects first")
    for step in review.steps:
        require_item(db, review.target, step)


def clear_history(db: sqlite3.Connection, key: str) -> None:
    if db.execute("SELECT 1 FROM jobs WHERE parent=? AND ended IS NULL", (key,)).fetchone():
        raise Problem(Reason.BLOCKED, "An active retry needs the original job", key)
    if (
        db.execute(
            "UPDATE receipts SET cleared=1 WHERE job=? AND cleared=0 "
            "AND disposition IN ('succeeded','failed','cancelled')",
            (key,),
        ).rowcount
        != 1
    ):
        raise Problem(Reason.UNCERTAIN, "Cannot verify terminal receipt", key)
    if db.execute("DELETE FROM jobs WHERE id=? AND ended IS NOT NULL", (key,)).rowcount != 1:
        raise Problem(Reason.CHANGED, "Cannot clear active or missing job", key)


def retire(db: sqlite3.Connection, job: Job, intent: str, outcome: Progress) -> Progress:
    row = db.execute(
        "SELECT position FROM steps WHERE job=? AND intent=? AND state IN ('running','uncertain')",
        (job.id, intent),
    ).fetchone()
    if not row:
        raise Problem(Reason.CHANGED, "No matching removal in progress")
    step = job.review.steps[row[0]]
    mode = job.review.target
    if outcome.outputs != removed(step, intent):
        return Progress("uncertain", "Missing exact removal evidence")
    if mode not in (HISTORY, FORGET):
        if job.progress[row[0]].outputs != dispatched(step, intent):
            return Progress("uncertain", "Physical removal not dispatched")
    elif job.cancel_requested:
        return Progress("cancelled", "No record removed")
    require_item(db, mode, step)
    if mode == HISTORY:
        clear_history(db, step.target)
    else:
        db.execute("DELETE FROM resources WHERE id=?", (step.target,))
    return outcome
