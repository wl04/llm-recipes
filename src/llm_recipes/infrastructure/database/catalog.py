"""Commit resource identities and references together under the registered authority."""

import sqlite3
from dataclasses import dataclass

from llm_recipes.application.catalog import Kind, Resource
from llm_recipes.domain.contracts import Problem, Reason

from . import Store


def _load(db: sqlite3.Connection, row: sqlite3.Row) -> Resource:
    links = db.execute(
        "SELECT role,input FROM edges WHERE consumer=? ORDER BY role,input", (row["id"],)
    )
    try:
        record = Resource(
            row["id"],
            Kind(row["kind"]),
            row["label"],
            row["payload"],
            tuple((role, key) for role, key in links),
            row["ownership"],
            row["revision"],
        )
    except ValueError as exc:
        raise Problem(Reason.UNSUPPORTED, "Unknown resource type") from exc
    if record.fingerprint != row["digest"]:
        raise Problem(Reason.CHANGED, "Resource or its references changed", record.id)
    return record


@dataclass(frozen=True)
class Catalog:
    store: Store
    identity: str

    def _require(self, db: sqlite3.Connection) -> None:
        if db.execute("SELECT uuid FROM store").fetchone()[0] != self.identity:
            raise Problem(Reason.CHANGED, "Resource store changed")

    def get(self, key: str) -> Resource:
        with self.store.read() as db:
            self._require(db)
            row = db.execute("SELECT * FROM resources WHERE id=?", (key,)).fetchone()
            if not row:
                raise Problem(Reason.MISSING, "Unknown resource", key)
            return _load(db, row)

    def consumers(self, key: str) -> tuple[Resource, ...]:
        with self.store.read() as db:
            self._require(db)
            rows = db.execute(
                "SELECT * FROM resources WHERE id IN "
                "(SELECT consumer FROM edges WHERE input=?) ORDER BY id",
                (key,),
            )
            return tuple(_load(db, row) for row in rows)

    def list(self, kind: Kind) -> tuple[Resource, ...]:
        with self.store.read() as db:
            self._require(db)
            rows = db.execute("SELECT * FROM resources WHERE kind=? ORDER BY label,id", (kind,))
            return tuple(_load(db, row) for row in rows)

    def publish(self, records: tuple[Resource, ...]) -> None:
        if not records or len({record.id for record in records}) != len(records):
            raise Problem(Reason.INVALID, "Expected distinct resources")
        with self.store.transaction() as db:
            self._require(db)
            for record in records:
                self._save(db, record)
            db.executemany(
                "INSERT INTO edges(consumer,role,input) VALUES (?,?,?)",
                ((record.id, role, key) for record in records for role, key in record.inputs),
            )

    @staticmethod
    def _save(db: sqlite3.Connection, record: Resource) -> None:
        if record.revision == 1:
            db.execute(
                "INSERT INTO resources(id,kind,revision,label,payload,ownership,digest) "
                "VALUES (?,?,1,?,?,?,?)",
                (
                    record.id,
                    record.kind,
                    record.label,
                    record.payload,
                    record.ownership,
                    record.fingerprint,
                ),
            )
            return
        row = db.execute("SELECT * FROM resources WHERE id=?", (record.id,)).fetchone()
        if not row or record.kind != Kind.PROFILE:
            raise Problem(Reason.CHANGED, "Cannot revise absent or immutable resource", record.id)
        current = _load(db, row)
        if (
            current.kind != record.kind
            or current.revision + 1 != record.revision
            or current.ownership != record.ownership
        ):
            raise Problem(Reason.CHANGED, "Resource revision or ownership changed", record.id)
        db.execute(
            "UPDATE resources SET revision=?,label=?,payload=?,digest=? WHERE id=?",
            (record.revision, record.label, record.payload, record.fingerprint, record.id),
        )
        db.execute("DELETE FROM edges WHERE consumer=?", (record.id,))
