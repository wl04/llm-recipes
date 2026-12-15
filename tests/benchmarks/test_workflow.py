import json
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field, replace
from pathlib import Path
from threading import Barrier

import pytest

from llm_recipes.application.benchmarking import (
    Descriptor,
    Dispatch,
    Evidence,
    Metric,
    Plan,
    Preset,
    Provider,
)
from llm_recipes.application.catalog import Kind
from llm_recipes.application.contracts import Connection, JobState, Request
from llm_recipes.application.verification import Verifier
from llm_recipes.benchmarks.betterbench import BetterBench
from llm_recipes.bootstrap import Launcher
from llm_recipes.domain.contracts import Problem, Reason, Review
from llm_recipes.infrastructure.benchmarking import Benchmarks
from llm_recipes.infrastructure.database.endpoints import Endpoints
from llm_recipes.infrastructure.reports import Reports
from llm_recipes.infrastructure.serving import Serving
from llm_recipes.infrastructure.telemetry import Monitor
from tests.benchmarks.fixture import USAGE, native
from tests.instances.external import DEVICE, IMAGE, External
from tests.instances.test_lifecycle import prepared, ready, start
from tests.instances.test_runtime import approve, preview
from tests.instances.test_verification import CONTENT, DONE, STOP


class Latency:
    def describe(self) -> Descriptor:
        return Descriptor("probe", "3", (Preset("tiny", ("ping",), "One request"),))

    def plan(self, service: Connection, preset: str) -> Plan:
        assert preset == "tiny"
        return Plan(
            "probe", "3", self.describe().presets[0], service, ("/probe", service.url), "f" * 64
        )

    def execute(self, plan: Plan, verifier: Verifier, run: Dispatch) -> int:
        del verifier
        return run(plan.argv)

    def read_result(self, plan: Plan, raw: bytes, code: int) -> Evidence:
        assert plan.provider == "probe"
        assert raw == b'{"latency":2}'
        assert code == 0
        return Evidence(
            "complete", 1, completed=("ping",), metrics=(Metric("delay", 2, "ms", 1, "clock"),)
        )


@dataclass
class Child:
    payload: bytes | None = b'{"latency":2}'
    busy: bool = False
    during: Callable[[], None] = lambda: None
    calls: list[tuple[str, ...]] = field(default_factory=list)

    def run(
        self,
        argv: tuple[str, ...],
        root: Path,
        cancelled: Callable[[], bool],
        guard: Callable[[], None],
    ) -> int:
        guard()
        self.calls.append(argv)
        self.during()
        if cancelled():
            raise Problem(Reason.FAILED, "Interrupted")
        self.require_idle()
        if self.payload is not None:
            target = root / "results.json"
            target.write_bytes(self.payload)
            target.chmod(0o600)
        return 0

    def require_idle(self) -> None:
        if self.busy:
            raise Problem(Reason.UNCERTAIN, "Writer active")


def install(monkeypatch: pytest.MonkeyPatch, child: Child, *providers: Provider) -> None:
    def service(app: Launcher, job_id: str = "") -> Benchmarks:
        store = app.store.identity()
        runtime = app.runtime(app.materials(store))
        serving = Serving(runtime, Endpoints(app.store))
        return Benchmarks(
            store,
            serving,
            providers or (Latency(),),
            child,
            Monitor(app.host),
            Reports(app.store.roots.data, store, runtime.profiles.catalog),
            lambda: app.jobs.inspect_job(job_id).cancel_requested,
        )

    monkeypatch.setattr(Launcher, "benchmarks", service)


def workload(target: str, *, instance: str = "", temporary: bool = False) -> Request:
    return Request(
        "benchmark",
        target,
        (
            ("provider", "probe"),
            ("preset", "tiny"),
            *((("instance", instance),) if instance else ()),
            *((("temporary", True),) if temporary else ()),
        ),
    )


@pytest.mark.parametrize("scope", ["live", "matching", "temporary"])
def test_benchmark_protects_exact_endpoint_and_exports_durable_evidence(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, scope: str
) -> None:
    run, child = External(), Child()
    app, profile = prepared(tmp_path, run)
    install(monkeypatch, child)
    endpoints = Endpoints(app.store)
    temporary = scope == "temporary"
    instance = None if temporary else start(app, profile)
    if instance:

        def check() -> None:
            (active,) = endpoints.list()
            assert active.leases
            assert active.identity
            with pytest.raises(Problem):
                endpoints.begin_stop(active.port, active.identity)

        child.during = check
        request = (
            workload(instance.key)
            if scope == "live"
            else workload(profile.id, instance=instance.key)
        )
    else:
        request = workload(profile.id, temporary=True)
    review = preview(app, request)
    assert "One request" in str(review)
    assert (DEVICE.claim in review.claims) == temporary
    assert ("port:5190" in review.claims) == temporary
    assert ("teardown" in str(review)) == temporary
    assert not child.calls
    key = approve(app, review, "benchmark")
    monkeypatch.setattr(
        "llm_recipes.infrastructure.benchmarking.time_ns",
        lambda: 1788000000123456789,
        raising=False,
    )

    result = app.run_worker(key, 1)

    assert result.state == JobState.SUCCEEDED, result.progress
    assert child.calls == [("/probe", "http://127.0.0.1:5190/v1")]
    assert run.effects.count("stop") == int(temporary)
    if instance:
        assert run.processes[instance.container].status == "running"
        assert not endpoints.list()[0].leases
    else:
        assert not endpoints.list()
    assert app.profiles().get(profile.id) == profile
    report = str(dict(result.progress[0].outputs)["report"])
    app.jobs.clear(key, result.revision)
    reports = app.benchmarks().reports
    saved = json.loads(reports.show(report).payload)
    assert saved["identity"]["image"] == IMAGE
    assert saved["identity"]["device"] == DEVICE.claim
    assert saved["identity"]["telemetry_warning"]
    assert saved["result"]["metrics"] == [
        {"name": "delay", "value": 2, "unit": "ms", "samples": 1, "source": "clock"}
    ]
    assert "results.html" not in saved["artifacts"]
    reports.export(report, tmp_path / "export")
    assert (tmp_path / "export/results.json").read_bytes() == child.payload
    exported = json.loads((tmp_path / "export/benchmark.json").read_bytes())
    assert exported["identity"]["measurement_started_unix_ns"] == 1788000000123456789
    with pytest.raises(Problem):
        reports.export(report, tmp_path / "export")


def test_plan_requires_explicit_scope_and_exact_current_profile(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    child = Child()
    app, profile = prepared(tmp_path, External())
    install(monkeypatch, child)
    instance = start(app, profile)
    app.profiles().edit(profile.id, 1, replace(profile.draft, served_id="other"))

    for request in (
        workload(profile.id),
        workload(profile.id, instance=instance.key),
        workload(instance.key, temporary=True),
        workload(profile.id, instance=instance.key, temporary=True),
    ):
        with pytest.raises(Problem):
            preview(app, request)
    assert not child.calls


@pytest.mark.parametrize("event", ["cancel", "writer", "loss", "replaced"])
@pytest.mark.parametrize("temporary", [False, True])
def test_benchmark_never_replays_or_releases_unconfirmed_consumers(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, event: str, temporary: bool
) -> None:
    run, child = External(), Child()
    app, profile = prepared(tmp_path, run)
    install(monkeypatch, child)
    target = profile.id if temporary else start(app, profile).key
    review = preview(app, workload(target, temporary=temporary))
    key = approve(app, review, "test")
    endpoints = Endpoints(app.store)
    if event == "writer":
        child.during = lambda: setattr(child, "busy", True)
    if event == "cancel":

        def cancel() -> None:
            app.jobs.cancel(key, app.jobs.inspect_job(key).revision)

        child.during = cancel
    if event == "replaced":

        def change() -> None:
            for proc in run.processes.values():
                if proc.status == "running":
                    proc.id = "e" * 64

        child.during = change
    if event == "loss":
        publish = Reports.publish

        def lose(self: Reports, *args: object, **kwargs: object) -> None:
            publish(self, *args, **kwargs)  # type: ignore[arg-type]
            raise RuntimeError("lost acknowledgment")

        monkeypatch.setattr(Reports, "publish", lose)

    result = app.run_worker(key, 1)

    if event == "writer":
        assert result.state == JobState.UNCERTAIN
        result = app.operations().reconcile(key, result.revision)
        assert result.state == JobState.UNCERTAIN
        assert "stop" not in run.effects
        if not temporary:
            assert endpoints.list()[0].leases
        child.busy = False
    if event == "loss":
        assert result.state == JobState.UNCERTAIN
    if result.state == JobState.UNCERTAIN:
        result = app.operations().reconcile(key, result.revision)
    assert len(child.calls) == 1
    if event == "replaced" and temporary:
        assert result.state == JobState.UNCERTAIN
        assert "stop" not in run.effects
        return
    assert (
        result.state
        == {
            "loss": JobState.SUCCEEDED,
            "cancel": JobState.CANCELLED,
            "writer": JobState.FAILED,
            "replaced": JobState.FAILED,
        }[event]
    ), result.progress
    assert run.effects.count("stop") == int(temporary)
    assert not any(e.leases for e in endpoints.list())


@pytest.mark.parametrize(
    "outcome", ["complete", "partial", "unsupported", "failed", "no-usage", "missing"]
)
def test_benchmark_preserves_native_results_without_inventing_success(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, outcome: str
) -> None:
    child = Child()
    app, profile = prepared(tmp_path, External())
    instance = start(app, profile)

    def request(port: int, path: str, body: bytes) -> bytes:
        if not body:
            return ready(port, path, body)
        stream = CONTENT + STOP + (b"" if outcome == "no-usage" else USAGE) + DONE
        return stream.replace(b"model-id", b"local-api")

    app = replace(app, verifier=Verifier(request))
    install(monkeypatch, child, BetterBench(lambda: (("/tool",), "a" * 64)))
    raw = native("http://127.0.0.1:5190/v1", "local-api", 8192)
    child.payload = {
        "partial": raw.replace(b'"ok":true', b'"ok":false', 1),
        "unsupported": raw.replace(b'"schema":2', b'"schema":88'),
        "failed": b"{}",
        "missing": None,
    }.get(outcome, raw)
    review = preview(
        app, Request("benchmark", instance.key, (("provider", "betterbench"), ("preset", "quick")))
    )
    key = approve(app, review, "better")

    job = app.run_worker(key, 1)

    assert job.state == (JobState.SUCCEEDED if outcome == "complete" else JobState.FAILED), (
        job.progress
    )
    assert len(child.calls) == int(outcome != "no-usage")
    (report,) = app.instances().catalog.list(Kind.REPORT)
    result = json.loads(report.payload)["result"]
    assert result["outcome"] == {"missing": "failed", "no-usage": "unsupported"}.get(
        outcome, outcome
    )
    assert bool(result["metrics"]) == (outcome in ("complete", "partial"))
    assert not Endpoints(app.store).list()[0].leases


@pytest.mark.parametrize("change", ["cancel", "exit"])
def test_benchmark_prevents_probe_when_target_changes_during_tool_check(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, change: str
) -> None:
    run, child = External(), Child()
    app, profile = prepared(tmp_path, run)
    instance = start(app, profile)
    posts = []
    ready_seen = False

    def request(port: int, path: str, body: bytes) -> bytes:
        nonlocal ready_seen
        if not body:
            ready_seen = bool(Endpoints(app.store).list()[0].leases)
            return ready(port, path, body)
        posts.append(path)
        return (CONTENT + STOP + USAGE + DONE).replace(b"model-id", b"local-api")

    def inspect() -> tuple[tuple[str, ...], str]:
        if ready_seen:
            if change == "cancel":
                app.jobs.cancel(key, app.jobs.inspect_job(key).revision)
            else:
                run.processes[instance.container].status = "exited"
        return ("/tool",), "a" * 64

    app = replace(app, verifier=Verifier(request))
    install(monkeypatch, child, BetterBench(inspect))
    review = preview(
        app, Request("benchmark", instance.key, (("provider", "betterbench"), ("preset", "quick")))
    )
    key = approve(app, review, "probe")

    job = app.run_worker(key, 1)

    assert ready_seen
    assert not posts
    assert not child.calls
    assert job.state == (JobState.CANCELLED if change == "cancel" else JobState.FAILED)
    assert not Endpoints(app.store).list()[0].leases


def test_admission_allows_one_consumer_when_verify_races_benchmark(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    child = Child()
    app, profile = prepared(tmp_path, External())
    instance = start(app, profile)
    install(monkeypatch, child)
    requests = []

    def api(port: int, path: str, body: bytes) -> bytes:
        if not body:
            return ready(port, path, body)
        requests.append(path)
        return b'{"model":"local-api","choices":[{"message":{"role":"assistant","content":"ok"}}]}'

    app = replace(app, verifier=Verifier(api))
    reviews = (
        preview(app, workload(instance.key)),
        preview(app, Request("instances.verify", instance.key)),
    )
    barrier = Barrier(2, timeout=5)

    def admit(review: Review) -> str | None:
        barrier.wait()
        try:
            return approve(app, review, review.operation)
        except Problem as error:
            if error.reason != Reason.CONFLICT:
                raise
            return None

    with ThreadPoolExecutor(2) as pool:
        admitted = tuple(pool.map(admit, reviews, timeout=10))

    (winner,) = (key for key in admitted if key)
    assert app.run_worker(winner, 1).state == JobState.SUCCEEDED
    assert len(requests) + len(child.calls) == 1
    assert not Endpoints(app.store).list()[0].leases
