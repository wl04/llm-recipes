"""Coordinate reviewed Pi edits with durable service reservations and Job recovery."""

from collections.abc import Callable
from dataclasses import dataclass
from functools import partial

from llm_recipes.application.clients.pi import Change, Entry
from llm_recipes.application.contracts import Job, Request, Row
from llm_recipes.application.instances import Instances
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
from llm_recipes.infrastructure.clients.pi import PiFile
from llm_recipes.infrastructure.database.bindings import Bindings
from llm_recipes.infrastructure.database.endpoints import Endpoint, Endpoints


def _actions(endpoint: Endpoint) -> tuple[str, ...]:
    if endpoint.intent:
        return ("reconcile",) if endpoint.intent.startswith("pi:") else ()
    if endpoint.leases or endpoint.instance or not endpoint.clients:
        return ()
    return ("release", "rebind")


@dataclass(frozen=True)
class Clients:
    instances: Instances
    bindings: Bindings
    file: PiFile
    reconcile: Callable[[str, int], Job]

    def rows(self) -> tuple[Row, ...]:
        return tuple(
            Row(
                f"port:{e.port}",
                str(e.revision),
                f"127.0.0.1:{e.port}",
                "Pending" if e.intent else "Active" if e.instance else "Reserved",
                "Stop before reassignment" if e.instance else "Managed loopback binding",
                (
                    ("port", e.port),
                    ("service", e.service),
                    ("clients", ", ".join(e.clients)),
                    ("leases", len(e.leases)),
                ),
                _actions(e),
            )
            for e in Endpoints(self.bindings.jobs.store).list()
        )

    def _entry(
        self, operation: str, endpoint: Endpoint, options: dict[str, str]
    ) -> tuple[Entry | None, Options]:
        port = endpoint.port
        if operation == "clients.pi":
            if not endpoint.identity or endpoint.clients or endpoint.intent or endpoint.leases:
                raise Problem(Reason.BLOCKED, "Expected an unbound, running instance")
            service = self.instances.describe_connection(endpoint.identity)
            images = dict(service.capabilities).get("images") in (
                "configured",
                "advertised",
                "verified",
            )
            return Entry(port, service.served_id, service.context, service.output_limit, images), ()
        if operation == "endpoints.release":
            return None, ()
        profile = options.get("profile", "")
        revision = options.get("profile_revision", "")
        proposed = dict(self.instances.runtime.resolve(profile).inputs)
        if (
            str(proposed["profile_revision"]) != revision
            or proposed["port"] != port
            or proposed["service"] == endpoint.service
        ):
            raise Problem(Reason.CHANGED, "Select a different prepared service on the same port")
        settings = document(str(proposed["settings"]).encode())
        context = settings.get("context")
        if type(context) is not int:
            raise Problem(Reason.BLOCKED, "Missing replacement context")
        entry = Entry(
            port, str(proposed["served_id"]), context, None, settings.get("vision") is True
        )
        return entry, (
            ("replacement", proposed["service"]),
            ("profile", profile),
            ("profile_revision", revision),
        )

    def _resolve(self, request: Request) -> tuple[Step, Entry | None, Change | None]:
        validate_options(request.options)
        options = {k: v for k, v in request.options if isinstance(v, str)}
        op = request.operation
        allowed = {"revision"}
        if op == "endpoints.rebind":
            allowed.update(("profile", "profile_revision"))
            if not {"profile", "profile_revision"}.issubset(options):
                raise Problem(Reason.INVALID, "Choose an exact replacement profile")
        if set(options) - allowed or len(options) != len(request.options):
            raise Problem(Reason.INVALID, "Unexpected client option")
        endpoint = self.bindings.find(request.target)
        revision = str(endpoint.revision)
        if options.get("revision", revision) != revision:
            raise Problem(Reason.CHANGED, "Select the current binding again")
        if op == "clients.pi":
            if request.target != endpoint.instance:
                raise Problem(Reason.CHANGED, "Expected the exact instance")
        elif request.target != f"port:{endpoint.port}" or op.removeprefix(
            "endpoints."
        ) not in _actions(endpoint):
            raise Problem(Reason.BLOCKED, "Endpoint action is not available")
        fields: Options = (
            ("port", endpoint.port),
            ("service", endpoint.service),
            ("revision", revision),
            ("request", canonical(options)),
        )
        key = f"llm-recipes-{endpoint.port}"
        if op == "endpoints.reconcile":
            job, number = self.bindings.pending(endpoint)
            fields += (
                ("job", job),
                ("job_revision", number),
                ("changes", f"Inspect {key} without rewriting Pi"),
            )
            return Step(op, request.target, fields, access=("client-read",)), None, None
        entry, replacement = self._entry(op, endpoint, options)
        before = self.bindings.fingerprint(endpoint, key)
        edit = self.file.preview(key, before, entry)
        action = f"Remove Pi provider {key} and release port {endpoint.port}"
        if entry:
            action = (
                f"Set Pi provider {key} to http://127.0.0.1:{entry.port}/v1, "
                f"model {entry.served_id}, context {entry.context}, images {entry.images}"
            )
        fields += (
            *replacement,
            ("changes", action),
            ("provider", key),
            ("before", before),
            ("after", edit.after),
            ("file_revision", edit.revision),
            ("file_change", edit.changes),
        )
        access: tuple[str, ...] = ("private-backup", "client-write")
        if op == "clients.pi":
            access = ("docker", "loopback", *access)
        elif op == "endpoints.rebind":
            access = ("docker", *access)
        return Step(op, request.target, fields, access=access), entry, edit

    def plan(self, request: Request) -> Review:
        step, _, _ = self._resolve(request)
        prefix = "inspect" if step.kind == "endpoints.reconcile" else "edit"
        claim = f"{prefix}-client:{dict(step.inputs)['port']}"
        return Review(
            self.instances.store,
            step.kind,
            step.target,
            (step,),
            step.inputs,
            (claim,),
            request.offline,
        )

    def perform(self, step: Step, intent: str, *, recover: bool) -> Options:
        fields = dict(step.inputs)
        if step.kind == "endpoints.reconcile":
            key = str(fields["job"])
            job = self.bindings.jobs.inspect_job(key)
            if not job.state.terminal and not recover:
                job = self.reconcile(key, job.revision)
            if not job.state.terminal:
                raise Problem(Reason.FAILED, "Pi edit remains uncertain; review the original Job")
            return (("job", key), ("outcome", job.state.value))
        if recover:
            change = Change(
                *(
                    str(fields[k])
                    for k in ("provider", "before", "after", "file_revision", "file_change")
                )
            )
            if not self.bindings.jobs.launch(intent):
                binding = self.bindings.find(step.target)
                if binding.intent != "pi:" + intent:
                    raise Problem(Reason.FAILED, "No Pi reservation made")
                self.file.reconcile(
                    change.key, partial(self.bindings.confirm, intent, step, change)
                )
        else:
            raw = document(str(fields["request"]).encode())
            options = tuple((key, str(value)) for key, value in raw.items())
            try:
                request = Request(step.kind, step.target, options)
                approved, entry, edit = self._resolve(request)
                if approved != step or not edit:
                    raise Problem(Reason.CHANGED, "Reviewed provider changed")

                def reserve() -> None:
                    current, _, change = self._resolve(request)
                    if current != step or change is None:
                        raise Problem(Reason.CHANGED, "Binding changed while acquiring client lock")
                    self.bindings.reserve(intent, step, change)

                self.file.apply(
                    edit,
                    entry,
                    reserve,
                    partial(self.bindings.confirm, intent, step, edit),
                )
            except Problem as exc:
                if exc.reason == Reason.UNCERTAIN:
                    raise
                raise Problem(Reason.FAILED, "Pi change refused before publication") from exc
        evidence = self.bindings.jobs.launch(intent)
        if dict(evidence).get("client_edit") != intent:
            raise Problem(Reason.UNCERTAIN, "Missing client confirmation")
        if dict(evidence).get("applied") is not True:
            raise Problem(Reason.FAILED, "Pi entry was not changed")
        return evidence
