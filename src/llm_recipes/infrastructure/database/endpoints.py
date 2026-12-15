"""Durable reservations in the host's single IPv4 loopback TCP namespace."""

import re
import sqlite3
from collections.abc import Callable
from dataclasses import dataclass
from uuid import uuid4

from llm_recipes.application.contracts import InstanceKey
from llm_recipes.domain.contracts import Problem, Reason, digest

from . import Store


@dataclass(frozen=True)
class Endpoint:
    port: int
    service: str
    instance: str | None
    intent: str | None
    revision: int
    clients: tuple[str, ...]
    consumers: tuple[str, ...]
    leases: tuple[str, ...]
    identity: InstanceKey | None


def _endpoint(db: sqlite3.Connection, port: int) -> Endpoint:
    row = db.execute("SELECT * FROM endpoints WHERE port=?", (port,)).fetchone()
    if not row:
        raise Problem(Reason.MISSING, "Endpoint not registered")
    clients = db.execute("SELECT key FROM clients WHERE port=? ORDER BY key", (port,))
    leases = db.execute(
        "SELECT purpose,id FROM leases WHERE port=? ORDER BY id", (port,)
    ).fetchall()
    identity = None
    if row["instance"] is not None:
        identity = InstanceKey(row["uri"], row["daemon"], row["container"])
        if (
            _exact(identity) != row["instance"]
            or digest((identity.daemon, identity.container)) != row["docker_object"]
        ):
            raise Problem(Reason.UNCERTAIN, "Endpoint identity is inconsistent")
    elif any(row[key] is not None for key in ("uri", "daemon", "container", "docker_object")):
        raise Problem(Reason.UNCERTAIN, "Incomplete endpoint identity")
    return Endpoint(
        port,
        row["service"],
        row["instance"],
        row["intent"],
        row["revision"],
        tuple(c[0] for c in clients),
        tuple(c[0] for c in leases),
        tuple(c[1] for c in leases),
        identity,
    )


def _idle(db: sqlite3.Connection, port: int) -> Endpoint:
    endpoint = _endpoint(db, port)
    if db.execute("SELECT 1 FROM claims WHERE key=?", (f"port:{port}",)).fetchone():
        raise Problem(Reason.CONFLICT, "Port reserved by a Job")
    if endpoint.intent or endpoint.consumers:
        raise Problem(Reason.BLOCKED, "Endpoint has pending work or an active consumer")
    return endpoint


def _intent(db: sqlite3.Connection, port: int, operation: str) -> str:
    token = f"{operation}:{uuid4()}"
    db.execute("UPDATE endpoints SET intent=?,revision=revision+1 WHERE port=?", (token, port))
    return token


def _detach(db: sqlite3.Connection, endpoint: Endpoint) -> None:
    if endpoint.clients:
        db.execute(
            "UPDATE endpoints SET instance=NULL,docker_object=NULL,intent=NULL,"
            "uri=NULL,daemon=NULL,container=NULL,revision=revision+1 WHERE port=?",
            (endpoint.port,),
        )
    else:
        db.execute("DELETE FROM endpoints WHERE port=?", (endpoint.port,))


def _exact(instance: InstanceKey) -> str:
    if not (
        instance.endpoint
        and instance.daemon
        and instance.container
        and re.fullmatch("[0-9a-f]{64}", instance.container)
    ):
        raise Problem(Reason.INVALID, "Full container identity required")
    return instance.key


@dataclass(frozen=True)
class Endpoints:
    store: Store

    def list(self) -> tuple[Endpoint, ...]:
        with self.store.read() as db:
            ports = db.execute("SELECT port FROM endpoints ORDER BY port")
            return tuple(_endpoint(db, row[0]) for row in ports)

    def reserve(self, port: int, service: str) -> str:
        if (
            type(port) is not int
            or not 1 <= port <= 65535
            or not re.fullmatch("[0-9a-f]{64}", service)
        ):
            raise Problem(Reason.INVALID, "Invalid endpoint or service digest")
        with self.store.transaction() as db:
            if db.execute("SELECT 1 FROM claims WHERE key=?", (f"port:{port}",)).fetchone():
                raise Problem(Reason.CONFLICT, "Endpoint claimed by an active job")
            db.execute(
                "INSERT INTO endpoints(port,service) VALUES (?,?) ON CONFLICT DO NOTHING",
                (port, service),
            )
            endpoint = _idle(db, port)
            if endpoint.service != service or endpoint.instance:
                raise Problem(Reason.CONFLICT, "Endpoint reserved for another service or instance")
            return _intent(db, port, "start")

    def attach(self, port: int, service: str, instance: InstanceKey, token: str) -> None:
        with self.store.transaction() as db:
            endpoint = _endpoint(db, port)
            if (
                endpoint.service != service
                or endpoint.intent != token
                or not token.startswith("start:")
            ):
                raise Problem(Reason.CHANGED, "Start reservation changed")
            db.execute(
                "UPDATE endpoints SET instance=?,docker_object=?,uri=?,daemon=?,container=?,"
                "intent=NULL,revision=revision+1 WHERE port=?",
                (
                    _exact(instance),
                    digest((instance.daemon, instance.container)),
                    instance.endpoint,
                    instance.daemon,
                    instance.container,
                    port,
                ),
            )

    def begin_stop(self, port: int, instance: InstanceKey) -> str:
        with self.store.transaction() as db:
            if _idle(db, port).instance != _exact(instance):
                raise Problem(Reason.CHANGED, "Running instance changed")
            return _intent(db, port, "stop")

    def stopped(self, port: int, instance: InstanceKey, token: str) -> None:
        with self.store.transaction() as db:
            endpoint = _endpoint(db, port)
            if (
                endpoint.instance != _exact(instance)
                or endpoint.intent != token
                or not token.startswith("stop:")
            ):
                raise Problem(Reason.CHANGED, "Stop identity changed")
            _detach(db, endpoint)

    def borrow(self, port: int, instance: InstanceKey, purpose: str, *, intent: str = "") -> str:
        if purpose not in ("verify", "benchmark"):
            raise Problem(Reason.INVALID, "Unknown consumer")
        with self.store.transaction() as db:
            endpoint = _endpoint(db, port)
            if endpoint.instance != _exact(instance) or endpoint.intent:
                raise Problem(Reason.CHANGED, "Endpoint unavailable or changed")
            if endpoint.leases:
                raise Problem(Reason.CONFLICT, "Endpoint already has a consumer")
            lease = intent or str(uuid4())
            if db.execute("SELECT 1 FROM leases WHERE id=?", (lease,)).fetchone():
                raise Problem(Reason.CONFLICT, "Consumer already active")
            db.execute("INSERT INTO leases VALUES (?,?,?,?)", (lease, port, instance.key, purpose))
            return lease

    def finish(self, lease: str, instance: InstanceKey) -> None:
        with self.store.transaction() as db:
            changed = db.execute(
                "DELETE FROM leases WHERE id=? AND instance=?", (lease, _exact(instance))
            )
            if changed.rowcount != 1:
                raise Problem(Reason.CONFLICT, "Consumer lease not owned")

    def edit(self, port: int, service: str, key: str, before: str, after: str) -> str:
        """Record the exact expected client fingerprint before touching a client file."""
        if not key or before == after:
            raise Problem(Reason.INVALID, "Missing client or change")
        with self.store.transaction() as db:
            endpoint = _idle(db, port)
            if endpoint.service != service or (after and not endpoint.instance):
                raise Problem(Reason.CHANGED, "Service unavailable or changed")
            row = db.execute("SELECT port,fingerprint FROM clients WHERE key=?", (key,)).fetchone()
            if row is None and not before:
                db.execute("INSERT INTO clients VALUES (?,?,?,?)", (key, port, before, after))
            elif row and tuple(row) == (port, before):
                db.execute("UPDATE clients SET pending=? WHERE key=?", (after, key))
            else:
                raise Problem(Reason.CONFLICT, "Client fingerprint or endpoint changed")
            return _intent(db, port, "client")

    def confirm(self, port: int, token: str, observed: str) -> None:
        with self.store.transaction() as db:
            if _endpoint(db, port).intent != token or not token.startswith("client:"):
                raise Problem(Reason.CONFLICT, "Client change not owned")
            rows = db.execute(
                "SELECT key,pending,fingerprint FROM clients WHERE port=? AND pending IS NOT NULL",
                (port,),
            ).fetchall()
            if len(rows) != 1 or observed not in (rows[0][1], rows[0][2]):
                raise Problem(Reason.UNCERTAIN, "Client change requires reconciliation")
            if observed:
                db.execute(
                    "UPDATE clients SET fingerprint=?,pending=NULL WHERE key=?",
                    (observed, rows[0][0]),
                )
            else:
                db.execute("DELETE FROM clients WHERE key=?", (rows[0][0],))
            db.execute("UPDATE endpoints SET intent=NULL,revision=revision+1 WHERE port=?", (port,))

    def recover_lease(
        self, lease: str, instance: InstanceKey, stopped: Callable[[str, InstanceKey], bool]
    ) -> None:
        if stopped(lease, instance) is not True:
            raise Problem(Reason.UNCERTAIN, "Consumer termination unconfirmed")
        self.finish(lease, instance)

    def abort_start(self, port: int, token: str, absent: Callable[[int, str], bool]) -> None:
        if not token.startswith("start:") or absent(port, token) is not True:
            raise Problem(Reason.UNCERTAIN, "Creation or worker termination unconfirmed")
        with self.store.transaction() as db:
            endpoint = _endpoint(db, port)
            if endpoint.intent != token or endpoint.instance or endpoint.consumers:
                raise Problem(Reason.CHANGED, "Start intent changed")
            db.execute("UPDATE endpoints SET intent=NULL,revision=revision+1 WHERE port=?", (port,))

    def release(self, port: int, service: str) -> None:
        with self.store.transaction() as db:
            endpoint = _idle(db, port)
            if endpoint.service != service or endpoint.instance or endpoint.clients:
                raise Problem(Reason.BLOCKED, "Endpoint changed or still referenced")
            db.execute("DELETE FROM endpoints WHERE port=?", (port,))
