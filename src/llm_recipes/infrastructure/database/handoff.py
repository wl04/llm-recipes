"""Transfer a Job's reservations to an immutable serving snapshot in its finish transaction."""

import re
import sqlite3
from dataclasses import dataclass, replace

from llm_recipes.application.benchmarking import INSTALL
from llm_recipes.application.catalog import Kind, Resource
from llm_recipes.application.clients.pi import OPERATIONS as CLIENTS
from llm_recipes.application.contracts import InstanceKey, Job, Progress
from llm_recipes.application.removal import CLEANUP
from llm_recipes.domain.contracts import Problem, Reason, Review, canonical, digest
from llm_recipes.domain.json_input import document

from . import removal
from .catalog import Catalog, _load
from .endpoints import Endpoint, _detach, _endpoint, _idle

START = "instances.start"
STOP = "instances.stop"
LIFECYCLE = (START, STOP, *CLIENTS, INSTALL, CLEANUP)


@dataclass(frozen=True)
class Binding:
    port: int
    service: str
    device: str
    references: tuple[tuple[str, str], ...]


def _binding(review: Review) -> Binding:
    step = review.steps[0]
    material = dict(step.inputs)
    port = material.get("port")
    service = material.get("service")
    device = material.get("device")
    refs = material.get("references")
    if (
        len(review.steps) != 1
        or step.kind != "start"
        or step.target != review.target
        or type(port) is not int
        or not 1 <= port <= 65535
        or not isinstance(service, str)
        or not re.fullmatch("[a-f0-9]{64}", service)
        or not isinstance(device, str)
        or not device.startswith("gpu:")
        or not isinstance(refs, str)
        or set(review.claims) != {device, f"port:{port}"}
    ):
        raise Problem(Reason.INVALID, "Missing reviewed endpoint, device or references")
    resources = document(refs.encode())
    if not resources or not all(isinstance(key, str) and key for key in resources.values()):
        raise Problem(Reason.INVALID, "Expected immutable resource pins")
    return Binding(port, service, device, tuple(sorted((k, str(v)) for k, v in resources.items())))


def _stop_target(db: sqlite3.Connection, review: Review, intent: str = "") -> Endpoint:
    step = review.steps[0]
    material = dict(step.inputs)
    port = material.get("port")
    if (
        type(port) is not int
        or not 1 <= port <= 65535
        or len(review.steps) != 1
        or step.kind != "stop"
        or step.target != review.target
        or review.claims != (f"instance:{review.target}",)
    ):
        raise Problem(Reason.INVALID, "Invalid stop request")
    endpoint = _endpoint(db, port) if intent else _idle(db, port)
    if (
        endpoint.instance != review.target
        or endpoint.service != material.get("service")
        or str(endpoint.revision - int(bool(intent))) != material.get("revision")
        or (intent and endpoint.intent != f"stop:{intent}")
        or endpoint.leases
    ):
        raise Problem(Reason.CHANGED, "Stop binding changed")
    return endpoint


def reserve_stop(db: sqlite3.Connection, review: Review, intent: str) -> None:
    if review.operation == STOP:
        endpoint = _stop_target(db, review)
        db.execute(
            "UPDATE endpoints SET intent=?,revision=revision+1 WHERE port=?",
            (f"stop:{intent}", endpoint.port),
        )


def check_claims(db: sqlite3.Connection, review: Review) -> None:
    if review.operation == STOP:
        _stop_target(db, review)
    binding = _binding(review) if review.operation == START else None
    if binding:
        for _, key in binding.references:
            row = db.execute("SELECT * FROM resources WHERE id=?", (key,)).fetchone()
            if not row or _load(db, row).kind == Kind.PROFILE:
                raise Problem(Reason.CHANGED, "Launch resource unavailable", key)
    for claim in review.claims:
        if not claim.startswith("port:"):
            continue
        number = claim.removeprefix("port:")
        if not re.fullmatch(r"[1-9][0-9]{0,4}", number) or int(number) > 65535:
            raise Problem(Reason.INVALID, "Expected a canonical host port")
        port = int(number)
        if db.execute("SELECT 1 FROM endpoints WHERE port=?", (port,)).fetchone():
            existing = _endpoint(db, port)
            if (
                not binding
                or binding.port != port
                or binding.service != existing.service
                or existing.identity
                or existing.intent
                or existing.leases
            ):
                raise Problem(Reason.CONFLICT, "Managed endpoint already reserved", claim)
    if not any(key.startswith("gpu:") for key in review.claims):
        return
    for (port,) in db.execute("SELECT port FROM endpoints WHERE instance IS NOT NULL"):
        active = _endpoint(db, port)
        row = db.execute("SELECT * FROM resources WHERE id=?", (active.instance,)).fetchone()
        if not row:
            raise Problem(Reason.UNCERTAIN, "Missing serving snapshot")
        record = _load(db, row)
        spec = document(record.payload.encode()).get("launch")
        if (
            record.kind != Kind.INSTANCE
            or not isinstance(spec, dict)
            or spec.get("service") != active.service
            or spec.get("port") != port
            or not isinstance(spec.get("device"), str)
        ):
            raise Problem(Reason.UNCERTAIN, "Inconsistent serving snapshot")
        if spec["device"] in review.claims:
            raise Problem(Reason.CONFLICT, "Device in use by a serving instance", record.id)


def transfer(db: sqlite3.Connection, job: Job, intent: str, progress: Progress) -> Progress:
    if job.review.operation == CLEANUP and progress.state == "succeeded":
        return removal.retire(db, job, intent, progress)
    if job.review.operation == INSTALL and progress.state == "succeeded":
        fingerprint = dict(progress.outputs).get("installation")
        if (
            not isinstance(fingerprint, str)
            or not re.fullmatch("[a-f0-9]{64}", fingerprint)
            or progress.outputs != (("installation", fingerprint), ("operation", intent))
        ):
            return Progress("uncertain", "Confirm the installation receipt")
    if (
        job.cancel_requested
        and job.review.operation in (START, STOP, CLEANUP)
        and progress.state == "failed"
    ):
        # A confirmed refusal or exit leaves no in-flight transition to reconcile.
        progress = replace(progress, state="cancelled")
    if job.review.operation == STOP:
        endpoint = _stop_target(db, job.review, intent)
        if progress.state == "succeeded":
            if progress.outputs != (("intent", intent), ("stopped", endpoint.instance)):
                return Progress("uncertain", "Verify termination of the exact instance")
            _detach(db, endpoint)
        elif progress.state in ("failed", "cancelled"):
            db.execute(
                "UPDATE endpoints SET intent=NULL,revision=revision+1 WHERE port=?",
                (endpoint.port,),
            )
        return progress
    if job.review.operation != START or progress.state != "succeeded":
        return progress
    check_claims(db, job.review)
    bound = _binding(job.review)
    launch = dict(job.review.steps[0].inputs)
    receipt = dict(progress.outputs)
    uri = receipt.get("endpoint")
    daemon = receipt.get("daemon")
    container = receipt.get("container")
    started = receipt.get("started_at")
    if (
        receipt.get("intent") != intent
        or not isinstance(uri, str)
        or not uri
        or uri != launch.get("endpoint")
        or not isinstance(daemon, str)
        or not daemon
        or daemon != launch.get("daemon")
        or not isinstance(container, str)
        or not re.fullmatch("[a-f0-9]{64}", container)
        or not isinstance(started, int | float)
        or isinstance(started, bool)
        or started <= 0
    ):
        return Progress(
            "uncertain", "Verify the original creation receipt", outputs=progress.outputs
        )
    instance = InstanceKey(uri, daemon, container)
    snapshot = Resource(
        instance.key,
        Kind.INSTANCE,
        str(launch["profile_name"]),
        canonical(
            {"schema": 1, "profile": job.review.target, "launch": launch, "receipt": receipt}
        ),
        bound.references,
        canonical({"store": job.review.store, "job": job.id, "intent": intent}),
    )
    Catalog._publish(db, (snapshot,))
    db.execute(
        "INSERT INTO endpoints(port,service,instance,docker_object,uri,daemon,container) "
        "VALUES (?,?,?,?,?,?,?) ON CONFLICT(port) DO UPDATE SET instance=excluded.instance,"
        "docker_object=excluded.docker_object,uri=excluded.uri,daemon=excluded.daemon,"
        "container=excluded.container,revision=revision+1",
        (
            bound.port,
            bound.service,
            instance.key,
            digest((daemon, container)),
            uri,
            daemon,
            container,
        ),
    )
    return progress
