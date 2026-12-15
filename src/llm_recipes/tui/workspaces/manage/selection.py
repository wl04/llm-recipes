"""Bind removal reviews to the exact inventory selection, including replacement plans."""

from llm_recipes.application.contracts import Request, Row, Snapshot, Workspace
from llm_recipes.application.removal import CLEANUP, HISTORY, Inventory
from llm_recipes.domain.contracts import Problem, Reason, Review, canonical


def candidates(inventory: Inventory, snapshot: Snapshot, mode: str) -> tuple[Row, ...]:
    if (
        snapshot.scope != Workspace.JOBS
        or not snapshot.store
        or snapshot.store != inventory.store
        or not snapshot.fresh
        or snapshot.problem
    ):
        raise Problem(Reason.CHANGED, "Jobs unavailable. Return and refresh.")
    rows = inventory.list(mode)
    if len({row.key for row in rows}) != len(rows) or any(
        not row.key or not row.key.isprintable() or not row.revision for row in rows
    ):
        raise Problem(Reason.CHANGED, "Ambiguous inventory. Return and refresh.")
    return rows


def guard(store: str, request: Request, rows: tuple[Row, ...], review: Review) -> None:
    facts = dict(review.facts)
    if (
        (review.store, review.operation, review.target) != (store, CLEANUP, request.target)
        or facts.get("request") != canonical(dict(request.options))
        or facts.get("count") != len(rows)
    ):
        raise Problem(Reason.CHANGED, "Cleanup scope changed. Return and refresh.")
    # A blocked preview can omit protected targets, but it must not add new ones.
    revisions = {row.key: row.revision for row in rows}
    targets = tuple(step.target for step in review.steps)
    if not review.blockers and targets != tuple(sorted(revisions)):
        raise Problem(Reason.CHANGED, "Cleanup selection changed. Return and refresh.")
    for step in review.steps:
        fields = dict(step.inputs)
        revision = fields.get("fingerprint")
        if request.target == HISTORY:
            number = fields.get("revision")
            revision = str(number) if type(number) is int else None
        if step.kind != CLEANUP or not revision or revisions.get(step.target) != revision:
            raise Problem(Reason.CHANGED, "Selected record changed. Return and refresh.")
