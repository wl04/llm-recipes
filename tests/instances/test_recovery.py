from dataclasses import replace
from pathlib import Path

import pytest

from llm_recipes.application.catalog import Kind
from llm_recipes.application.contracts import JobState, Progress, Request
from llm_recipes.application.verification import Verifier
from llm_recipes.domain.contracts import Options, Problem, Reason, Step
from llm_recipes.infrastructure.database.endpoints import Endpoints
from llm_recipes.infrastructure.database.jobs import Jobs
from llm_recipes.infrastructure.processes import Result
from tests.instances.external import External, Process
from tests.instances.test_lifecycle import prepared, start
from tests.instances.test_prepare import selected
from tests.instances.test_reuse import EngineHost
from tests.instances.test_runtime import approve, preview
from tests.instances.test_temporary import verify
from tests.instances.test_verification import API


@pytest.mark.parametrize("fault", ["invalid", "duplicate", "nonfinite"])
def test_start_keeps_claims_when_inspection_fails_after_dispatch_and_during_recovery(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    fault: str,
) -> None:
    run = External()
    app, profile = prepared(tmp_path, run)
    plan = preview(app, Request("instances.start", profile.id))
    key = approve(app, plan, "start")
    original = Process.inspect
    reads = 0

    def malformed(proc: Process) -> Result:
        nonlocal reads
        if proc.status == "running":
            reads += 1
            if reads > 1:
                if fault != "invalid":
                    field = '"Running":false,' if fault == "duplicate" else '"extra":NaN,'
                    raw = original(proc).out.replace('"Running":', field + '"Running":')
                    return Result(0, raw)
                return Result(0, "not-json")
        return original(proc)

    with monkeypatch.context() as patch:
        patch.setattr(Process, "inspect", malformed)
        pending = app.run_worker(key, 1)
        assert pending.state == JobState.UNCERTAIN
        unresolved = app.operations().reconcile(key, pending.revision)

    assert unresolved.state == JobState.UNCERTAIN
    with pytest.raises(Problem) as refusal:
        approve(app, plan, "other")
    assert refusal.value.reason == Reason.CONFLICT
    assert app.operations().reconcile(key, unresolved.revision).state == JobState.SUCCEEDED
    assert run.effects.count("start") == 2
    assert Endpoints(app.store).list()[0].identity


def test_start_retains_claims_when_cancelled_during_contradictory_created_observation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    run = External()
    app, profile = prepared(tmp_path, run)
    plan = preview(app, Request("instances.start", profile.id))
    key = approve(app, plan, "start")
    inspect = Process.inspect
    seen_running = False

    def stale(process: Process) -> Result:
        nonlocal seen_running
        if process.status == "running":
            if seen_running:
                app.jobs.cancel(key, app.jobs.inspect_job(key).revision)
                return inspect(replace(process, status="created"))
            seen_running = True
        return inspect(process)

    with monkeypatch.context() as patch:
        patch.setattr(Process, "inspect", stale)
        pending = app.run_worker(key, 1)

    assert pending.cancel_requested
    assert pending.state == JobState.UNCERTAIN
    (running,) = [proc for proc in run.processes.values() if proc.status == "running"]
    with pytest.raises(Problem) as refusal:
        approve(app, plan, "competing")
    assert refusal.value.reason == Reason.CONFLICT
    assert app.operations().reconcile(key, pending.revision).state == JobState.SUCCEEDED
    (endpoint,) = Endpoints(app.store).list()
    assert endpoint.identity
    assert endpoint.identity.container == running.id
    assert run.effects.count("start") == 2  # Conversion and serving.


@pytest.mark.parametrize("change", ["cached", "version"])
def test_stop_requires_fresh_review_when_access_changes_after_approval(
    tmp_path: Path, change: str
) -> None:
    run = EngineHost()
    app, profile = prepared(tmp_path, run)
    instance = start(app, profile)
    request = Request("instances.stop", instance.key)
    original = preview(app, request)
    key = approve(app, original, "original")
    if change == "cached":
        run.cached = True
    else:
        run.version = "28.1.1"

    with pytest.raises(Problem) as refusal:
        app.run_worker(key, 1)

    assert refusal.value.reason == Reason.CHANGED
    assert "stop" not in run.effects
    assert run.processes[instance.container].status == "running"
    assert app.jobs.cancel(key, 1).state == JobState.CANCELLED
    current = preview(app, request)
    assert current.digest != original.digest
    assert ("cached" if run.cached else "direct") in current.steps[0].access
    assert app.run_worker(approve(app, current, "fresh"), 1).state == JobState.SUCCEEDED
    assert run.processes[instance.container].status == "exited"
    assert run.effects.count("stop") == 1


@pytest.mark.parametrize("fault", ["unavailable", "interactive", "cached"])
@pytest.mark.parametrize("cancel", [False, True])
def test_stop_clears_intent_when_access_fails_after_reservation_before_dispatch(
    tmp_path: Path, fault: str, cancel: bool
) -> None:
    run = EngineHost()
    app, profile = prepared(tmp_path, run)
    instance = start(app, profile)
    ports = Endpoints(app.store)
    request = Request("instances.stop", instance.key)
    key = approve(app, preview(app, request), "original")

    def runner(argv: tuple[str, ...], *, foreground: bool = False) -> Result:
        if "info" in argv and ports.list()[0].intent:
            job = app.jobs.inspect_job(key)
            if cancel and not job.cancel_requested:
                app.jobs.cancel(key, job.revision)
            if fault == "unavailable":
                return Result(1, err="daemon unavailable")
            if fault == "interactive" and argv[0] == "/usr/bin/sudo":
                return Result(1, err="sudo: a password is required")
            run.cached = True
        return run(argv, foreground=foreground)

    interrupted = replace(app, docker=replace(app.docker, run=runner))
    job = interrupted.run_worker(key, 1)

    assert job.state == (JobState.CANCELLED if cancel else JobState.FAILED)
    assert "stop" not in run.effects
    (endpoint,) = ports.list()
    assert not endpoint.intent
    assert endpoint.identity == instance
    assert run.processes[instance.container].status == "running"
    fresh = approve(app, preview(app, request), "fresh")
    assert app.run_worker(fresh, 1).state == JobState.SUCCEEDED
    assert run.effects.count("stop") == 1


def test_stop_keeps_reservation_when_inspection_fails_during_reconciliation(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    run = EngineHost()
    app, profile = prepared(tmp_path, run)
    instance = start(app, profile)
    key = approve(app, preview(app, Request("instances.stop", instance.key)), "stop")
    run.lost = "stop"
    pending = app.run_worker(key, 1)
    assert pending.state == JobState.UNCERTAIN
    run.cached = True
    run.version = "28.1.1"

    with monkeypatch.context() as patch:
        patch.setattr(Process, "inspect", lambda _: Result(0, "not-json"))
        unresolved = app.operations().reconcile(key, pending.revision)

    assert unresolved.state == JobState.UNCERTAIN
    assert Endpoints(app.store).list()[0].intent
    assert app.operations().reconcile(key, unresolved.revision).state == JobState.SUCCEEDED
    assert run.effects.count("stop") == 1
    assert not Endpoints(app.store).list()


def test_convert_rejects_substituted_container_when_wait_receipt_lost(tmp_path: Path) -> None:
    run = External(lost="wait")
    app, profile = selected(tmp_path, run)
    key = approve(app, preview(app, Request("prepare", profile.id)), "prepare")
    pending = app.run_worker(key, 1)
    assert pending.state == JobState.UNCERTAIN
    (original,) = run.processes.values()
    replacement = replace(original, id="a" * 64)
    run.processes = {replacement.id: replacement}

    result = app.operations().reconcile(key, pending.revision)

    assert result.state == JobState.UNCERTAIN
    assert not app.profiles().catalog.list(Kind.CONVERSION)
    assert run.effects.count("start") == 1


def test_prepare_releases_claims_when_cancelled_before_temporary_launch_reservation(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    run = External()
    app, profile = prepared(tmp_path, run)
    plan = preview(app, verify(profile.id, profile.id))
    key = approve(app, plan, "temporary")
    record = Jobs.record_launch
    effects = run.effects.copy()

    def cancel(jobs: Jobs, intent: str, step: Step, launch: Options) -> None:
        app.jobs.cancel(key, app.jobs.inspect_job(key).revision)
        record(jobs, intent, step, launch)

    monkeypatch.setattr(Jobs, "record_launch", cancel)
    pending = app.run_worker(key, 1)
    assert pending.cancel_requested
    if not pending.state.terminal:
        pending = app.operations().reconcile(key, pending.revision)

    assert pending.state == JobState.CANCELLED
    assert run.effects == effects
    assert approve(app, plan, "new") != key


def test_verify_does_not_certify_incomplete_attempt_receipt(tmp_path: Path) -> None:
    from llm_recipes.application.catalog import Resource
    from llm_recipes.domain.contracts import canonical, digest

    app, profile = prepared(tmp_path, External())
    instance = start(app, profile)
    service = app.instances()
    step = preview(app, Request("instances.verify", instance.key)).steps[0]
    intent = "5a74df67-9bc1-491f-b44e-eb16c907264a"
    incomplete = Resource(
        digest(("verify", service.store, instance.key, intent)),
        Kind.VERIFICATION,
        "Functional verification",
        canonical({"model": "passed"}),
        (("instance", instance.key),),
        canonical({"store": service.store, "intent": intent}),
    )
    service.catalog.publish((incomplete,))

    with pytest.raises(Problem) as refusal:
        service.perform(step, intent, recover=True)

    assert refusal.value.reason == Reason.UNCERTAIN


def test_verify_recovers_attempt_result_after_lease_release_and_stop(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    app, profile = prepared(tmp_path, External())
    instance = start(app, profile)
    api = API(listing=b'{"data":[{"id":"local-api"}]}', model="local-api")
    app = replace(app, verifier=Verifier(api))
    key = approve(app, preview(app, Request("instances.verify", instance.key)), "verify")

    def crash(jobs: Jobs, job_id: str, owner: str, intent: str, progress: Progress) -> None:
        assert progress.state == "succeeded"
        raise InterruptedError("Commit interrupted")

    with monkeypatch.context() as patch:
        patch.setattr(Jobs, "finish", crash)
        with pytest.raises(Problem, match="Cannot access launcher state"):
            app.run_worker(key, 1)
    stop = approve(app, preview(app, Request("instances.stop", instance.key)), "stop")
    assert app.run_worker(stop, 1).state == JobState.SUCCEEDED
    assert not Endpoints(app.store).list()
    attempts = api.requests.copy()

    result = app.operations().reconcile(key, app.jobs.inspect_job(key).revision)

    assert result.state == JobState.SUCCEEDED
    assert dict(result.progress[0].outputs)["inference"] == "passed"
    assert api.requests == attempts


@pytest.mark.parametrize(("version", "cached"), [("28.1.1", False), ("28.1.0", True)])
def test_lifecycle_keeps_exact_instance_after_access_change(
    tmp_path: Path,
    version: str,
    cached: bool,
) -> None:
    run = EngineHost()
    app, profile = prepared(tmp_path, run)
    identity = start(app, profile)
    run.version, run.cached = version, cached

    assert app.instances().logs(identity, 1) == ("ready",)
    assert app.instances().describe_connection(identity).instance == identity
    stop = approve(app, preview(app, Request("instances.stop", identity.key)), "stop")
    assert app.run_worker(stop, 1).state == JobState.SUCCEEDED
    assert run.effects.count("stop") == 1


def test_lifecycle_refuses_different_daemon_despite_identical_container(tmp_path: Path) -> None:
    run = EngineHost()
    app, profile = prepared(tmp_path, run)
    identity = start(app, profile)
    run.daemon = "other-daemon"

    with pytest.raises(Problem) as error:
        app.instances().logs(identity, 1)

    assert error.value.reason == Reason.CHANGED
    assert "stop" not in run.effects


@pytest.mark.parametrize("fault", ["start", "wait", "temporary"])
def test_reconcile_uses_current_access_without_repeating_dispatch(
    tmp_path: Path, fault: str
) -> None:
    run = EngineHost()
    if fault == "wait":
        app, profile = selected(tmp_path, run)
        request = Request("prepare", profile.id)
    else:
        app, profile = prepared(tmp_path, run)
        request = (
            verify(profile.id, profile.id)
            if fault == "temporary"
            else Request("instances.start", profile.id)
        )
    run.lost = "start" if fault == "temporary" else fault
    key = approve(app, preview(app, request), "lost-access")
    pending = app.run_worker(key, 1)
    assert pending.state == JobState.UNCERTAIN
    before = run.effects.copy()
    run.version = "28.1.1"
    run.cached = True

    result = app.operations().reconcile(key, pending.revision)

    assert result.state == (JobState.FAILED if fault == "temporary" else JobState.SUCCEEDED)
    assert run.effects == before + (["stop"] if fault == "temporary" else [])
