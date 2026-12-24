"""Plan service changes and query exact running snapshots independently of saved profiles."""

import time
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Protocol

from llm_recipes.application.catalog import Kind, Resource, Resources
from llm_recipes.application.contracts import Connection, InstanceKey, Request, Row
from llm_recipes.application.models.registration import publish_missing
from llm_recipes.application.verification import Verifier, require_capabilities
from llm_recipes.domain.contracts import (
    Options,
    Problem,
    Reason,
    Review,
    Step,
    canonical,
    digest,
    validate_options,
)
from llm_recipes.domain.json_input import document

START = "instances.start"
STOP = "instances.stop"
VERIFY = "instances.verify"
OPERATIONS = (START, STOP, VERIFY)


@dataclass(frozen=True)
class Active:
    connection: Connection
    profile: str
    name: str
    profile_revision: int
    image: str
    started: float
    port: int
    service: str
    revision: str
    state: str
    busy: bool
    route: str
    engine_version: str
    managed: bool = False
    settings: str = field(default="{}", repr=False)

    @property
    def binding(self) -> Options:
        return (("port", self.port), ("service", self.service), ("revision", self.revision))


class Runtime(Protocol):
    def inventory(self) -> tuple[str, ...]: ...
    def active(self, key: str) -> Active: ...
    def logs(self, instance: InstanceKey, limit: int) -> tuple[str, ...]: ...
    def resolve(self, profile: str) -> Step: ...
    def transition(self, step: Step, intent: str, *, recover: bool) -> Options: ...
    def borrow(self, active: Active, intent: str) -> None: ...
    def finish(self, key: str, intent: str) -> None: ...


def _launch_settings(active: Active) -> Options:
    settings = document(active.settings.encode())
    return tuple(
        (key, value)
        for key, value in settings.items()
        if (key in ("vision", "mtp", "compat_bf16", "draft") and type(value) is bool)
        or (key == "cache_bits" and type(value) is int)
        or (key == "draft_bits" and settings.get("draft") is True and type(value) is int)
    )


def _checks(options: Options) -> tuple[str, ...]:
    if any(value is not True for _, value in options):
        raise Problem(Reason.INVALID, "Select explicit verification checks")
    return tuple(sorted(key for key, _ in options))


@dataclass(frozen=True)
class Instances:
    store: str
    catalog: Resources
    runtime: Runtime
    verifier: Verifier
    require_verification: Callable[[str, Step], None]

    def _running(self, key: str) -> Active:
        active = self.runtime.active(key)
        if active.state != "running":
            raise Problem(Reason.CHANGED, "Instance is not running", key)
        return active

    def _require(self, active: Active) -> None:
        current = self._running(active.connection.instance.key)
        if (
            current.connection.instance != active.connection.instance
            or current.service != active.service
        ):
            raise Problem(Reason.CHANGED, "Service changed during inspection")

    def describe_connection(self, instance: InstanceKey) -> Connection:
        active = self._running(instance.key)
        if active.connection.instance != instance:
            raise Problem(Reason.CHANGED, "Different instance")
        self.verifier.ready(active.connection)
        self._require(active)
        return active.connection

    def logs(self, instance: InstanceKey, limit: int) -> tuple[str, ...]:
        return self.runtime.logs(instance, limit)

    def rows(self) -> tuple[Row, ...]:
        keys = self.runtime.inventory()
        if not keys:
            return ()
        inference = self._inference(set(keys))
        return tuple(self._row(self.runtime.active(key), inference.get(key)) for key in keys)

    def _inference(self, keys: set[str]) -> dict[str, str]:
        outcomes: dict[str, str] = {}
        for record in self.catalog.list(Kind.VERIFICATION):
            if len(record.inputs) != 1 or not record.ownership:
                continue
            role, key = record.inputs[0]
            if role != "instance" or key not in keys:
                continue
            try:
                owner = document(record.ownership.encode())
            except Problem:
                # Other owners may use non-JSON identifiers for verification resources.
                continue
            intent = owner.get("intent")
            if (
                not isinstance(intent, str)
                or not intent
                or record.ownership != canonical({"store": self.store, "intent": intent})
                or record.id != digest(("verify", self.store, key, intent))
            ):
                continue
            observed = document(record.payload.encode())
            result = observed.get("inference")
            if observed.get("model") != "passed" or result not in ("passed", "failed"):
                continue
            # Receipts have no chronological order. Never imply which result was latest.
            outcomes[key] = result if outcomes.get(key, result) == result else "mixed"
        return outcomes

    def _row(self, active: Active, inference: str | None) -> Row:
        connection = active.connection
        instance = connection.instance
        actions = ["logs"]
        state = active.state.title()
        inference_fact = "historical_inference"
        if active.state == "running":
            try:
                self.verifier.ready(connection)
            except Problem as exc:
                if exc.reason == Reason.CHANGED:
                    state = "Model mismatch"
                elif exc.reason == Reason.UNAVAILABLE:
                    state = "Startup timeout" if time.time() - active.started > 600 else "Starting"
                else:
                    state = "API not ready"
            else:
                state = "Ready"
                inference_fact = "inference"
                actions.append("connect")
                if not active.busy and not active.managed:
                    actions.append("pi")
            self._require(active)
        if not active.busy and active.state in ("running", "exited"):
            actions.append("stop")
        return Row(
            instance.key,
            active.revision,
            active.name,
            state,
            connection.url,
            (
                *active.binding[:2],
                ("endpoint", instance.endpoint),
                ("daemon", instance.daemon),
                ("container", instance.container),
                ("profile", active.profile),
                ("profile_revision", active.profile_revision),
                ("image", active.image),
                ("served_id", connection.served_id),
                ("context", connection.context),
                *((("output_limit", connection.output_limit),) if connection.output_limit else ()),
                *_launch_settings(active),
                *(((inference_fact, inference),) if inference else ()),
                ("busy", active.busy),
                ("pi_managed", active.managed),
                ("started_at", active.started),
            ),
            tuple(actions),
        )

    def plan(self, request: Request) -> Review:
        validate_options(request.options)
        operation, key = request.operation, request.target
        claims: tuple[str, ...]
        if operation == START:
            if request.options:
                raise Problem(Reason.INVALID, "Unexpected launch options")
            step = self.runtime.resolve(key)
            inputs = dict(step.inputs)
            claims = (str(inputs["device"]), f"port:{inputs['port']}")
            facts = step.inputs
        else:
            active = self.runtime.active(key)
            facts = active.binding
            if operation == STOP:
                if request.options and request.options != (("revision", active.revision),):
                    raise Problem(Reason.CHANGED, "Select the current launch again")
                if active.busy or active.state not in ("running", "exited"):
                    raise Problem(Reason.BLOCKED, "Cannot stop a busy or transitioning instance")
                facts += (("route", active.route), ("engine_version", active.engine_version))
                step = Step("stop", key, facts, access=("docker", active.route))
                claims = ("instance:" + key,)
            elif operation == VERIFY:
                if active.busy or active.state != "running":
                    raise Problem(Reason.BLOCKED, "A running, idle instance is required")
                checks = _checks(request.options)
                require_capabilities(active.connection, checks)
                step = Step(
                    "verify-live",
                    key,
                    (*facts, *sorted(request.options)),
                    access=("docker", "loopback", "gpu"),
                )
                claims = ("verify:" + key,)
                facts = (
                    *facts,
                    ("served_id", active.connection.served_id),
                    ("checks", canonical(checks)),
                )
            else:
                raise Problem(Reason.UNSUPPORTED, "Unknown instance action")
        return Review(
            self.store,
            operation,
            key,
            (step,),
            (*facts, ("request", canonical(dict(request.options)))),
            claims,
            request.offline,
        )

    def perform(self, step: Step, intent: str, *, recover: bool) -> Options:
        if step.kind != "verify-live":
            return self.runtime.transition(step, intent, recover=recover)
        key = digest(("verify", self.store, step.target, intent))
        if recover:
            # The worker lock proves the synchronous borrower has stopped. Never replay inference.
            if self.catalog.get(step.target).kind != Kind.INSTANCE:
                raise Problem(Reason.UNCERTAIN, "Missing original launch snapshot")
            self.runtime.finish(step.target, intent)
            try:
                record = self.catalog.get(key)
            except Problem as exc:
                if exc.reason == Reason.MISSING:
                    raise Problem(Reason.FAILED, "Verification interrupted; no result") from exc
                raise
            if (
                record.kind != Kind.VERIFICATION
                or record.inputs != (("instance", step.target),)
                or record.ownership != canonical({"store": self.store, "intent": intent})
            ):
                raise Problem(Reason.UNCERTAIN, "Unrelated verification evidence")
            observed = document(record.payload.encode())
            expected: tuple[str, ...] = ("model",)
            if observed.get("model") == "passed":
                expected += ("inference",)
                if observed.get("inference") == "passed":
                    expected += _checks(step.inputs[3:])
            if observed.keys() != set(expected) or any(
                outcome not in ("passed", "failed") for outcome in observed.values()
            ):
                raise Problem(Reason.UNCERTAIN, "Incomplete verification evidence")
            results: Options = tuple((name, str(observed[name])) for name in expected)
        else:
            try:
                live = self._running(step.target)
                if live.binding != step.inputs[:3]:
                    raise Problem(Reason.CHANGED, "Verification target changed")
                self.runtime.borrow(live, intent)
            except Problem as exc:
                raise Problem(Reason.FAILED, "Cannot borrow the selected instance") from exc

            def require_live() -> None:
                self._require(live)
                self.require_verification(intent, step)

            try:
                results = self.verifier.verify(
                    live.connection, _checks(step.inputs[3:]), require_live
                )
                record = Resource(
                    key,
                    Kind.VERIFICATION,
                    "Functional verification",
                    canonical(dict(results)),
                    (("instance", step.target),),
                    canonical({"store": self.store, "intent": intent}),
                )
                publish_missing(self.catalog, (record,))
            except Problem as exc:
                raise Problem(Reason.FAILED, "Verification interrupted or target changed") from exc
            finally:
                self.runtime.finish(step.target, intent)
        if any(value != "passed" for _, value in results):
            raise Problem(Reason.FAILED, "Verification failed: " + canonical(dict(results)), key)
        return (("verification", key), *results)
