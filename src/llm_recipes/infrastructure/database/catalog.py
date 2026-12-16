"""Commit resource identities and references together under the registered authority."""

import sqlite3
from dataclasses import dataclass, replace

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

    def empty(self) -> bool:
        """Confirm first use in a single authoritative database snapshot."""
        with self.store.read() as db:
            self._require(db)
            return (
                db.execute(
                    "SELECT 1 FROM resources UNION ALL SELECT 1 FROM receipts "
                    "UNION ALL SELECT 1 FROM jobs UNION ALL SELECT 1 FROM endpoints LIMIT 1"
                ).fetchone()
                is None
            )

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

    def rename_model(self, key: str, name: str, *, expected: str) -> None:
        with self.store.transaction() as db:
            self._require(db)
            row = db.execute("SELECT * FROM resources WHERE id=?", (key,)).fetchone()
            if not row:
                raise Problem(Reason.MISSING, "Unknown model", key)
            model = _load(db, row)
            if model.kind != Kind.MODEL:
                raise Problem(Reason.INVALID, "Expected a model", key)
            if model.fingerprint != expected:
                raise Problem(Reason.CHANGED, "Model registration changed", key)
            if model.label != name:
                revised = replace(model, label=name, revision=model.revision + 1)
                db.execute(
                    "UPDATE resources SET label=?,revision=?,digest=? WHERE id=?",
                    (revised.label, revised.revision, revised.fingerprint, key),
                )

    def save_profile(self, record: Resource, source: Resource | None = None) -> None:
        if record.kind != Kind.PROFILE:
            raise Problem(Reason.INVALID, "Expected a profile")
        with self.store.transaction() as db:
            self._require(db)
            if source is not None:
                row = db.execute("SELECT * FROM resources WHERE id=?", (source.id,)).fetchone()
                if not row or source.kind != Kind.PROFILE or _load(db, row) != source:
                    raise Problem(Reason.CHANGED, "Source profile changed", source.id)
            names = db.execute(
                "SELECT label FROM resources WHERE kind=? AND id<>?", (Kind.PROFILE, record.id)
            )
            if any(name.casefold() == record.label.casefold() for (name,) in names):
                raise Problem(Reason.CONFLICT, "Choose a unique profile name")
            self._publish(db, (record,))

    def remove_profile(self, key: str, revision: int) -> None:
        with self.store.transaction() as db:
            self._require(db)
            row = db.execute("SELECT * FROM resources WHERE id=?", (key,)).fetchone()
            if not row or type(revision) is not int or row["revision"] != revision:
                raise Problem(Reason.CHANGED, "Profile revision changed", key)
            if _load(db, row).kind != Kind.PROFILE:
                raise Problem(Reason.INVALID, "Expected a profile")
            db.execute("DELETE FROM resources WHERE id=?", (key,))

    def publish(self, records: tuple[Resource, ...]) -> None:
        if not records or len({record.id for record in records}) != len(records):
            raise Problem(Reason.INVALID, "Expected distinct resources")
        with self.store.transaction() as db:
            self._require(db)
            self._publish(db, records)

    @staticmethod
    def _publish(db: sqlite3.Connection, records: tuple[Resource, ...]) -> None:
        for record in records:
            Catalog._save(db, record)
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
