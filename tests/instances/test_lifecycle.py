from dataclasses import replace
from pathlib import Path

import pytest

from llm_recipes.application.catalog import Kind
from llm_recipes.application.contracts import InstanceKey, JobState, Request, Workspace
from llm_recipes.application.profiles import Profile
from llm_recipes.application.verification import Verifier
from llm_recipes.bootstrap import Launcher
from llm_recipes.domain.contracts import Problem, Reason, canonical
from llm_recipes.infrastructure.database.endpoints import Endpoints
from tests.instances.external import IMAGE, External
from tests.instances.test_prepare import selected
from tests.instances.test_runtime import approve, preview
from tests.instances.test_verification import API


def ready(port: int, path: str, body: bytes) -> bytes:
    assert port == 5190
    assert path == "/v1/models"
    assert body == b""
    return b'{"data":[{"id":"local-api"}]}'


def prepared(tmp_path: Path, run: External) -> tuple[Launcher, Profile]:
    app, profile = selected(tmp_path, run)
    key = approve(app, preview(app, Request("prepare", profile.id)), "prepare")
    assert app.run_worker(key, 1).state == JobState.SUCCEEDED
    return replace(app, verifier=Verifier(ready)), profile


def start(app: Launcher, profile: Profile) -> InstanceKey:
    plan = preview(app, Request("instances.start", profile.id))
    assert not plan.blockers
    key = approve(app, plan, "start")
    job = app.run_worker(key, 1)
    assert job.state == JobState.SUCCEEDED, job.progress
    app.jobs.clear(key, job.revision)
    (endpoint,) = Endpoints(app.store).list()
    assert endpoint.identity
    return endpoint.identity


def test_start_pins_reviewed_snapshot_and_stops_exact_instance_after_profile_edit(
    tmp_path: Path,
) -> None:
    run = External()
    app, profile = prepared(tmp_path, run)
    review = preview(app, Request("instances.start", profile.id))
    assert "local-api" in str(review.steps[0].inputs)
    assert "127.0.0.1:5190:8000/tcp" in str(review.steps[0].inputs)
    assert IMAGE in str(review.steps[0].inputs)
    assert "egress-unrestricted" in review.steps[0].access
    assert run.effects == ["pull", "build", "create", "start"]

    instance = start(app, profile)
    app.profiles().edit(profile.id, 1, replace(profile.draft, served_id="new-id"))

    assert [p.status for p in run.processes.values()] == ["exited", "running"]
    (row,) = app.observe(Workspace.INSTANCES).rows
    assert row.key == instance.key
    assert row.state == "Ready"
    assert {"logs", "stop", "connect"}.issubset(row.actions)
    assert dict(row.details)["profile_revision"] == 1
    assert dict(row.details)["served_id"] == "local-api"
    assert app.instances().describe_connection(instance).served_id == "local-api"
    assert app.instances().logs(instance, 2) == ("loading", "ready")
    stop = Request("instances.stop", row.key, (("revision", row.revision),))
    key = approve(app, preview(app, stop), "stop")
    result = app.run_worker(key, 1)
    assert result.state == JobState.SUCCEEDED, result.progress
    assert run.processes[instance.container].status == "exited"
    assert not Endpoints(app.store).list()
    assert not app.observe(Workspace.INSTANCES).rows
    with pytest.raises(Problem):
        app.instances().logs(instance, 1)


@pytest.mark.parametrize("fault", ["create", "start", "stop"])
def test_reconcile_never_repeats_lost_container_operation(tmp_path: Path, fault: str) -> None:
    run = External()
    app, profile = prepared(tmp_path, run)
    request = Request("instances.start", profile.id)
    if fault == "stop":
        instance = start(app, profile)
        request = Request("instances.stop", instance.key)
    run.lost = fault
    key = approve(app, preview(app, request), "lost")
    pending = app.run_worker(key, 1)
    assert pending.state == JobState.UNCERTAIN
    effects = list(run.effects)

    result = app.operations().reconcile(key, pending.revision)

    assert run.effects == effects
    if fault == "create":
        assert result.state == JobState.FAILED
        assert not Endpoints(app.store).list()
    else:
        assert result.state == JobState.SUCCEEDED, result.progress
        assert len(Endpoints(app.store).list()) == int(fault == "start")


def test_observe_distinguishes_missing_api_and_wrong_model_from_running(tmp_path: Path) -> None:
    run = External()
    app, profile = prepared(tmp_path, run)
    instance = start(app, profile)

    def waiting(_port: int, _path: str, _body: bytes) -> bytes:
        raise Problem(Reason.UNAVAILABLE, "Starting")

    delayed = replace(app, verifier=Verifier(waiting))
    wrong = replace(app, verifier=Verifier(lambda *_: b'{"data":[{"id":"foreign"}]}'))

    assert delayed.observe(Workspace.INSTANCES).rows[0].state == "Starting"
    mismatch = wrong.observe(Workspace.INSTANCES).rows[0]
    assert mismatch.state == "Model mismatch"
    assert "connect" not in mismatch.actions
    with pytest.raises(Problem):
        wrong.instances().describe_connection(instance)
    run.processes[instance.container].id = "f" * 64
    with pytest.raises(Problem):
        app.instances().logs(instance, 1)
    with pytest.raises(Problem):
        preview(app, Request("instances.stop", instance.key))
    assert "stop" not in run.effects


def test_reconcile_keeps_claims_when_start_dispatched_but_container_still_created(
    tmp_path: Path,
) -> None:
    run = External()
    app, profile = prepared(tmp_path, run)
    run.lost = "start"
    key = approve(app, preview(app, Request("instances.start", profile.id)), "lost")
    pending = app.run_worker(key, 1)
    assert pending.state == JobState.UNCERTAIN
    process = list(run.processes.values())[-1]
    process.status = "created"

    unresolved = app.operations().reconcile(key, pending.revision)

    assert unresolved.state == JobState.UNCERTAIN
    process.status = "running"
    assert app.operations().reconcile(key, unresolved.revision).state == JobState.SUCCEEDED
    assert run.effects.count("start") == 2


def test_reconcile_refuses_unowned_running_container_without_creation_receipt(
    tmp_path: Path,
) -> None:
    run = External()
    app, profile = prepared(tmp_path, run)
    run.lost = "create"
    key = approve(app, preview(app, Request("instances.start", profile.id)), "lost")
    pending = app.run_worker(key, 1)
    assert pending.state == JobState.UNCERTAIN
    list(run.processes.values())[-1].status = "running"

    unresolved = app.operations().reconcile(key, pending.revision)

    assert unresolved.state == JobState.UNCERTAIN
    assert not Endpoints(app.store).list()
    assert "stop" not in run.effects


def test_verify_holds_exact_lease_and_persists_inference_result_without_stopping_borrower(
    tmp_path: Path,
) -> None:
    run = External()
    app, profile = prepared(tmp_path, run)
    instance = start(app, profile)
    ports = Endpoints(app.store)
    requests = []

    def api(port: int, path: str, body: bytes) -> bytes:
        if not body:
            return ready(port, path, body)
        requests.append(path)
        assert ports.list()[0].consumers == ("verify",)
        with pytest.raises(Problem):
            ports.begin_stop(port, instance)
        message = {"role": "assistant", "content": "ready"}
        return canonical({"model": "local-api", "choices": [{"message": message}]}).encode()

    app = replace(app, verifier=Verifier(api))
    plan = preview(app, Request("instances.verify", instance.key))
    assert not requests
    job = app.run_worker(approve(app, plan, "verify"), 1)

    assert job.state == JobState.SUCCEEDED, job.progress
    assert requests == ["/v1/chat/completions"]
    assert dict(job.progress[0].outputs)["inference"] == "passed"
    assert not ports.list()[0].leases
    assert run.processes[instance.container].status == "running"
    with pytest.raises(Problem):
        preview(app, Request("instances.verify", instance.key, (("images", True),)))


@pytest.mark.parametrize("cancel_after", [1, 2])
def test_verify_stops_probes_and_releases_borrower_after_live_cancellation(
    tmp_path: Path, cancel_after: int
) -> None:
    run = External()
    app, profile = prepared(tmp_path, run)
    instance = start(app, profile)
    api = API(listing=b'{"data":[{"id":"local-api"}]}', model="local-api")

    def cancel(port: int, path: str, body: bytes) -> bytes:
        reply = api(port, path, body)
        if len(api.requests) == cancel_after:
            assert Endpoints(app.store).list()[0].consumers == ("verify",)
            app.jobs.cancel(key, app.jobs.inspect_job(key).revision)
        return reply

    app = replace(app, verifier=Verifier(cancel))
    request = Request("instances.verify", instance.key, (("streaming", True),))
    key = approve(app, preview(app, request), "verify-live")
    effects = run.effects.copy()

    job = app.run_worker(key, 1)
    if job.state == JobState.UNCERTAIN:
        job = app.operations().reconcile(key, job.revision)

    assert len(api.requests) == cancel_after
    assert job.state == JobState.CANCELLED
    assert not app.profiles().catalog.list(Kind.VERIFICATION)
    assert not Endpoints(app.store).list()[0].leases
    assert run.processes[instance.container].status == "running"
    assert run.effects == effects
