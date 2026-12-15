"""Execute one approved workload. A temporary launch never becomes a managed instance."""

from collections.abc import Callable
from dataclasses import asdict, dataclass, replace
from hashlib import sha256
from pathlib import Path
from time import monotonic, sleep, time_ns
from typing import Protocol
from uuid import UUID

from llm_recipes.application.benchmarking import RUN, Evidence, Plan, Provider
from llm_recipes.application.benchmarking.review import Selection, review
from llm_recipes.application.catalog import Kind, Resource
from llm_recipes.application.contracts import Connection, InstanceKey, Request
from llm_recipes.application.verification import Verifier
from llm_recipes.domain.contracts import Options, Problem, Reason, Review, Step, digest
from llm_recipes.domain.json_input import document
from llm_recipes.infrastructure.docker.receipt import Creation, restore_launch
from llm_recipes.infrastructure.reports import Reports
from llm_recipes.infrastructure.serving import Serving, connection
from llm_recipes.infrastructure.telemetry import Monitor
from llm_recipes.infrastructure.temporary import stop_temporary


class Process(Protocol):
    def run(
        self,
        argv: tuple[str, ...],
        root: Path,
        cancelled: Callable[[], bool],
        guard: Callable[[], None],
    ) -> int: ...
    def require_idle(self) -> None: ...


@dataclass(frozen=True)
class Workload:
    selection: Selection
    plan: Plan
    approval: Review
    borrowed: Creation | None = None


def _receipt(report: Resource, step: Step) -> Options:
    envelope = document(report.payload.encode())
    identity, result = envelope.get("identity"), envelope.get("result")
    if (
        not isinstance(identity, dict)
        or identity.get("step_sha256") != digest(asdict(step))
        or not isinstance(result, dict)
        or result.get("outcome")
        not in ("complete", "partial", "unsupported", "failed", "cancelled")
    ):
        raise Problem(Reason.UNCERTAIN, "Benchmark receipt differs from approval")
    return (("report", report.id), ("outcome", result["outcome"]), ("proof", report.fingerprint))


@dataclass(frozen=True)
class Benchmarks:
    store: str
    serving: Serving
    providers: tuple[Provider, ...]
    process: Process
    monitor: Monitor
    reports: Reports
    cancelled: Callable[[], bool]

    def plan(self, request: Request) -> Review:
        return self._resolve(request).approval

    def _resolve(self, request: Request) -> Workload:
        runtime = self.serving.preparation
        resource = runtime.profiles.catalog.get(request.target)
        selected = Selection.resolve(request, resource.kind, self.providers)
        if selected.instance:
            active = self.serving.active(selected.instance)
            if active.state != "running" or active.busy:
                raise Problem(Reason.BLOCKED, "Select an idle running instance")
            if resource.kind == Kind.PROFILE and (
                active.profile != resource.id or active.profile_revision != resource.revision
            ):
                raise Problem(Reason.CHANGED, "Running instance does not match the saved profile")
            creation = self.serving.creation(selected.instance)
            if creation.launch.gpu is None or creation.instance != active.connection.instance:
                raise Problem(Reason.CHANGED, "Instance binding changed")
            plan = selected.plan(active.connection)
            runtime.verifier.ready(active.connection)
            if self.serving.active(selected.instance) != active:
                raise Problem(Reason.CHANGED, "Benchmark service changed during observation")
            inputs: Options = (
                *active.binding,
                ("profile", active.profile),
                ("profile_revision", active.profile_revision),
                ("image", active.image),
                ("device", creation.launch.gpu.claim),
                ("serving_snapshot", digest(asdict(creation))),
            )
            approval = review(
                self.store, request, plan, selected.instance, inputs, ("docker", active.route)
            )
            return Workload(selected, plan, approval, creation)
        start = self.serving.resolve(request.target)
        fields = dict(start.inputs)
        engine, launch = restore_launch(str(fields["engine"]), str(fields["launch"]), "0" * 32)
        if not launch.host_port or not launch.gpu:
            raise Problem(Reason.INVALID, "Missing temporary launch scope")
        pending = InstanceKey(engine.endpoint, engine.daemon, "0" * 64)
        plan = selected.plan(connection(pending, launch.host_port, launch))
        approval = review(self.store, request, plan, "", start.inputs, start.access)
        return Workload(selected, plan, approval)

    def _engage(self, step: Step, work: Workload, intent: str) -> Creation:
        if work.borrowed:
            self.serving.endpoints.borrow(
                int(str(dict(step.inputs)["port"])),
                work.borrowed.instance,
                "benchmark",
                intent=intent,
            )
            return work.borrowed
        native = self.serving.preparation.native
        fields = dict(step.inputs)
        engine, launch = restore_launch(
            str(fields["engine"]), str(fields["launch"]), UUID(intent).hex
        )
        journal = launch.step(engine).inputs
        native.jobs.record_launch(intent, step, journal)
        try:
            creation = native.images.docker.create(engine, launch)
        except Problem as exc:
            if exc.reason == Reason.UNCERTAIN:
                raise
            raise Problem(Reason.FAILED, "Temporary launch refused before creation") from exc
        try:
            native.jobs.record_creation(intent, step, journal, creation.container)
            native.jobs.authorize_temporary_start(intent, step, journal, creation.container)
            native.images.docker.start(creation)
        except Problem as exc:
            raise Problem(Reason.UNCERTAIN, "Reconcile the temporary benchmark instance") from exc
        return creation

    def _idle(self) -> None:
        try:
            self.process.require_idle()
        except Problem as exc:
            raise Problem(Reason.UNCERTAIN, "Benchmark process exit not confirmed") from exc

    def _end(self, step: Step, intent: str, *, recovering: bool) -> None:
        try:
            self._release(step, intent, recovering=recovering)
        except Problem as exc:
            raise Problem(Reason.UNCERTAIN, "Cannot confirm benchmark teardown") from exc

    def _release(self, step: Step, intent: str, *, recovering: bool) -> None:
        # Worker exclusion and the durable consumer claim prevent a second dispatch.
        # The inherited process lock also covers a child that outlives its worker.
        self._idle()
        fields = dict(step.inputs)
        if fields["instance"]:
            self.serving.finish(str(fields["instance"]), intent)
            return
        native = self.serving.preparation.native
        evidence = native.jobs.launch(intent)
        if not evidence and recovering:
            return  # Creation is forbidden before the durable launch journal.
        docker = native.images.docker
        engine, launch = str(fields["engine"]), str(fields["launch"])
        operation = UUID(intent).hex
        created = dict(evidence).get("created")
        authorized = dict(evidence).get("start_authorized")
        if isinstance(created, str) and type(authorized) is bool:
            creation = Creation.restore(engine, launch, operation, created)
            expected = (*creation.launch.step(creation.engine).inputs, ("created", created))
            if evidence != (*expected, ("start_authorized", authorized)):
                raise Problem(Reason.UNCERTAIN, "Temporary creation differs from approval")
            if recovering:
                current = docker.reconnect(creation.engine, creation.launch)
                creation = replace(creation, engine=current)
        else:
            # No Start authorization exists. Only one exact never-started match is safe.
            original, command = restore_launch(engine, launch, operation)
            if not recovering or evidence != command.step(original).inputs:
                raise Problem(Reason.UNCERTAIN, "Temporary creation not confirmed")
            creation = docker.recover(docker.reconnect(original, command), command)
            authorized = False
        if not authorized:
            state = docker.inspect(creation.engine, creation.container, creation.launch)
            if not recovering or state.running or state.status != "created":
                raise Problem(Reason.UNCERTAIN, "Unexpected state before temporary start")
            return
        stop_temporary(docker, creation)

    def _guard(self, creation: Creation) -> None:
        if self.cancelled():
            raise Problem(Reason.FAILED, "Benchmark cancelled")
        docker = self.serving.preparation.native.images.docker
        if docker.access() != creation.engine:
            raise Problem(Reason.CHANGED, "Benchmark engine access changed")
        state = docker.inspect(creation.engine, creation.container, creation.launch)
        if not state.running or state.status != "running":
            raise Problem(Reason.CHANGED, "Benchmark instance not running")
        if self.cancelled():
            raise Problem(Reason.FAILED, "Benchmark cancelled")

    def _ready(self, creation: Creation, service: Connection, *, wait: bool = False) -> None:
        deadline = monotonic() + 600
        while True:
            self._guard(creation)
            try:
                self.serving.preparation.verifier.ready(service)
            except Problem as exc:
                if not wait or exc.reason not in (Reason.FAILED, Reason.UNAVAILABLE):
                    raise
                remaining = deadline - monotonic()
                if remaining <= 0:
                    raise Problem(Reason.FAILED, "Temporary readiness timed out") from exc
                sleep(min(1, remaining))
            else:
                self._guard(creation)
                return

    def _measure(self, work: Workload, plan: Plan, creation: Creation, root: Path) -> int:
        self._ready(creation, plan.service, wait=not work.borrowed)
        dispatched = False

        def run(argv: tuple[str, ...]) -> int:
            nonlocal dispatched
            if dispatched or argv != plan.argv or work.selection.plan(plan.service) != plan:
                raise Problem(Reason.CHANGED, "Benchmark invocation changed")
            self._ready(creation, plan.service)
            dispatched = True
            return self.process.run(argv, root, self.cancelled, lambda: self._guard(creation))

        def probe(port: int, path: str, body: bytes) -> bytes:
            if port != creation.launch.host_port:
                raise Problem(Reason.CHANGED, "Unexpected benchmark probe endpoint")
            self._ready(creation, plan.service)
            return self.serving.preparation.verifier.request(port, path, body)

        execute = work.selection.provider.execute
        code = execute(plan, Verifier(probe), run)
        if not dispatched or type(code) is not int:
            raise Problem(Reason.FAILED, "No benchmark dispatch receipt")
        self._ready(creation, plan.service)
        return code

    def _record(
        self, work: Workload, creation: Creation, root: Path, step: Step, intent: str
    ) -> Resource:
        gpu, port = creation.launch.gpu, creation.launch.host_port
        if not gpu or not port:
            raise Problem(Reason.CHANGED, "Incomplete benchmark target")
        service = connection(creation.instance, port, creation.launch)
        plan = replace(work.plan, service=service)
        if replace(service, instance=work.plan.service.instance) != work.plan.service:
            raise Problem(Reason.CHANGED, "Benchmark service differs from approval")
        code = None
        outcome = "failed"
        started = time_ns()
        with self.monitor.record(root / "telemetry.jsonl", gpu) as recording:
            try:
                code = self._measure(work, plan, creation, root)
            except Problem as exc:
                if exc.reason == Reason.UNCERTAIN:
                    raise
                if exc.reason == Reason.UNSUPPORTED:
                    outcome = "unsupported"
        self._idle()
        raw = None
        try:
            raw = self.reports.native(intent)
        except Problem as exc:
            if exc.reason != Reason.MISSING:
                raise
        if self.cancelled():
            evidence = Evidence("cancelled")
        elif code is None or raw is None:
            evidence = Evidence(outcome, warnings=("No confirmed benchmark result",))
        else:
            evidence = work.selection.provider.read_result(plan, raw, code)
        fields = dict(step.inputs)
        identity: Options = (
            ("native_sha256", sha256(raw).hexdigest() if raw is not None else None),
            ("step_sha256", digest(asdict(step))),
            ("tool_sha256", plan.tool),
            ("scope", fields["scope"]),
            ("instance", creation.instance.key),
            ("image", creation.launch.image),
            ("device", gpu.claim),
            ("service", fields["service"]),
            ("endpoint", service.url),
            ("model", service.served_id),
            ("context", service.context),
            ("measurement_started_unix_ns", started),
            ("telemetry_samples", recording.samples),
            ("telemetry_warning", recording.warning or None),
        )
        references: tuple[tuple[str, str], ...] = (("instance", creation.instance.key),)
        if not work.borrowed:
            refs = document(str(fields["references"]).encode())
            references = tuple((k, v) for k, v in refs.items() if isinstance(v, str))
            if len(refs) != len(references):
                raise Problem(Reason.CHANGED, "Invalid benchmark references")
        return self.reports.publish(intent, plan, evidence, identity, references, code)

    def perform(self, step: Step, intent: str, *, recover: bool) -> Options:
        if recover:
            return self._recover(step, intent)
        try:
            options = document(str(dict(step.inputs)["request"]).encode())
            requested: Options = tuple(
                (k, v) for k, v in options.items() if isinstance(v, str | bool)
            )
            if len(requested) != len(options):
                raise Problem(Reason.INVALID, "Invalid benchmark options")
            work = self._resolve(Request(RUN, step.target, requested))
            if work.approval.steps != (step,) or self.cancelled():
                raise Problem(Reason.CHANGED, "Benchmark approval changed")
            self._idle()
            root = self.reports.create(intent)
        except Problem as exc:
            raise Problem(Reason.FAILED, "Benchmark precondition failed") from exc
        creation = self._engage(step, work, intent)
        try:
            report = self._record(work, creation, root, step, intent)
        finally:
            self._end(step, intent, recovering=False)
        return _receipt(report, step)

    def _recover(self, step: Step, intent: str) -> Options:
        try:
            journal = self.serving.preparation.native.jobs.launch(intent)
            if "report" not in dict(journal):
                self._end(step, intent, recovering=True)
            else:
                self._idle()
        except Problem as exc:
            raise Problem(Reason.UNCERTAIN, "Cannot confirm benchmark teardown") from exc
        try:
            result = _receipt(self.reports.recover(intent), step)
        except Problem as exc:
            if exc.reason == Reason.MISSING and "report" not in dict(journal):
                raise Problem(Reason.FAILED, "Benchmark interrupted before publication") from exc
            raise
        if "report" in dict(journal) and result != journal:
            raise Problem(Reason.UNCERTAIN, "Benchmark receipt changed")
        return result
