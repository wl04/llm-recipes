from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path

import pytest

from llm_recipes.application.contracts import JobState
from llm_recipes.domain.contracts import Problem, Reason
from llm_recipes.infrastructure.processes import Result
from tests.benchmarks.test_workflow import Child, install, workload
from tests.instances.external import DEVICE
from tests.instances.test_lifecycle import prepared
from tests.instances.test_reuse import EngineHost
from tests.instances.test_runtime import approve, preview


@dataclass
class Boundary(EngineHost):
    on_create: Callable[[], None] | None = None

    def __call__(self, argv: tuple[str, ...], *, foreground: bool = False) -> Result:
        result = super().__call__(argv, foreground=foreground)
        if argv[5:7] == ("container", "create") and self.on_create:
            self.on_create()
        return result


@pytest.mark.parametrize("failure", ["identity", "elevation", "lost-stop"])
def test_benchmark_retains_claims_until_exact_temporary_exit_is_confirmed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, failure: str
) -> None:
    run, child = Boundary(), Child()
    app, profile = prepared(tmp_path, run)
    install(monkeypatch, child)
    review = preview(app, workload(profile.id, temporary=True))
    key = approve(app, review, "temporary")
    reports = app.benchmarks().reports
    original = Boundary.__call__

    def interrupt(self: Boundary, argv: tuple[str, ...], *, foreground: bool = False) -> Result:
        if argv[5] == "info" and reports.list():
            if failure == "identity":
                return Result(0, "malformed")
            if failure == "elevation":
                self.cached = True
        return original(self, argv, foreground=foreground)

    if failure == "lost-stop":
        run.lost = "stop"
    monkeypatch.setattr(Boundary, "__call__", interrupt)

    pending = app.run_worker(key, 1)

    assert pending.state == JobState.UNCERTAIN
    assert run.effects.count("stop") == int(failure == "lost-stop")
    assert len(reports.list()) == 1
    assert {DEVICE.claim, "port:5190"} <= set(review.claims)
    with pytest.raises(Problem) as blocked:
        app.jobs.submit(review, "second")
    assert blocked.value.reason == Reason.CONFLICT
    monkeypatch.setattr(Boundary, "__call__", original)
    result = app.operations().reconcile(key, pending.revision)
    assert result.state == JobState.SUCCEEDED
    assert run.effects.count("stop") == 1
    assert len(child.calls) == 1
    assert not any(p.status == "running" for p in run.processes.values())


def test_benchmark_captures_create_receipt_without_start_after_cancellation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    run, child = Boundary(), Child()
    app, profile = prepared(tmp_path, run)
    install(monkeypatch, child)
    review = preview(app, workload(profile.id, temporary=True))
    key = approve(app, review, "temporary")
    run.effects.clear()

    def cancel() -> None:
        app.jobs.cancel(key, app.jobs.inspect_job(key).revision)

    run.on_create = cancel

    pending = app.run_worker(key, 1)

    assert pending.state == JobState.UNCERTAIN
    assert run.effects == ["create"]
    (container,) = (p.id for p in run.processes.values() if p.status == "created")
    assert dict(pending.progress[0].outputs).get("created") == container
    result = app.operations().reconcile(key, pending.revision)
    assert result.state == JobState.CANCELLED
    assert run.effects == ["create"]
    assert not child.calls
    assert approve(app, review, "retry") != key


def test_reconcile_retains_claims_when_created_contradicts_start_dispatch(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    run, child = Boundary(), Child()
    app, profile = prepared(tmp_path, run)
    install(monkeypatch, child)
    review = preview(app, workload(profile.id, temporary=True))
    key = approve(app, review, "temporary")
    run.lost = "start"
    pending = app.run_worker(key, 1)
    assert pending.state == JobState.UNCERTAIN
    (process,) = (p for p in run.processes.values() if p.status == "running")
    process.status = "created"

    unchanged = app.operations().reconcile(key, pending.revision)

    assert unchanged.state == JobState.UNCERTAIN
    assert "stop" not in run.effects
    process.status = "running"
    result = app.operations().reconcile(key, unchanged.revision)
    assert result.state == JobState.FAILED
    assert run.effects.count("stop") == 1
    assert not child.calls


@pytest.mark.parametrize("observation", ["created", "running", "exited", "ambiguous", "absent"])
def test_reconcile_releases_lost_creation_only_for_unique_never_started_container(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, observation: str
) -> None:
    run, child = Boundary(), Child()
    app, profile = prepared(tmp_path, run)
    install(monkeypatch, child)
    review = preview(app, workload(profile.id, temporary=True))
    key = approve(app, review, "temporary")
    run.effects.clear()
    run.lost = "create"
    pending = app.run_worker(key, 1)
    assert pending.state == JobState.UNCERTAIN
    (process,) = (p for p in run.processes.values() if p.status == "created")
    if observation == "ambiguous":
        run.processes["duplicate"] = process
    elif observation == "absent":
        del run.processes[process.id]
    else:
        process.status = observation

    result = app.operations().reconcile(key, pending.revision)

    if observation == "created":
        assert result.state == JobState.FAILED
        assert approve(app, review, "retry") != key
    else:
        assert result.state == JobState.UNCERTAIN
        with pytest.raises(Problem) as blocked:
            app.jobs.submit(review, "retry")
        assert blocked.value.reason == Reason.CONFLICT
    assert run.effects == ["create"]
    assert not child.calls
