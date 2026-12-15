"""Serialize catalog changes with durable removal, including across restarts."""

import sqlite3

from llm_recipes.application.removal import CLEANUP, RESERVATION
from llm_recipes.domain.contracts import Problem, Reason
from llm_recipes.domain.json_input import document


def require_available(db: sqlite3.Connection) -> None:
    row = db.execute("SELECT job FROM claims WHERE key=?", (RESERVATION,)).fetchone()
    if row:
        raise Problem(Reason.CONFLICT, "Finish or reconcile cleanup first", row[0])
    for key, raw in db.execute("SELECT id,review FROM jobs WHERE ended IS NULL"):
        if document(raw.encode()).get("operation") == CLEANUP:
            raise Problem(Reason.UNCERTAIN, "Missing cleanup reservation", key)
