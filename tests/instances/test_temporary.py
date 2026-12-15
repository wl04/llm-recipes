import json
from dataclasses import replace
from pathlib import Path

import pytest

from llm_recipes.application.catalog import Kind, Resource
from llm_recipes.application.contracts import JobState, Request
from llm_recipes.application.verification import Verifier
from llm_recipes.bootstrap import Launcher, launcher
from llm_recipes.domain.contracts import Problem, Reason
from llm_recipes.infrastructure.database.catalog import Catalog
from llm_recipes.infrastructure.database.endpoints import Endpoints
from llm_recipes.infrastructure.processes import Result
from tests.instances.external import DEVICE, External, Hardware
from tests.instances.test_lifecycle import prepared
from tests.instances.test_prepare import selected
from tests.instances.test_runtime import approve, preview
from tests.instances.test_verification import API


class TwoPorts(Hardware):
    def check_port(self, port: int) -> str:
        assert port in (5190, 5201)
        return "No listener detected"


def verify(target: str, *profiles: str) -> Request:
    return Request("prepare", target, tuple(("verify:" + key, True) for key in profiles))


def results(app: Launcher) -> list[dict[str, object]]:
    records = app.profiles().catalog.list(Kind.VERIFICATION)
    return [row for record in records if "checks" in (row := json.loads(record.payload))]


def test_prepare_verifies_only_requested_profile_with_its_own_settings(tmp_path: Path) -> None:
    run = External()
    app, base = selected(tmp_path, run)
    other = app.profiles().create(
        replace(
            base.draft, name="Other", port=5201, served_id="model-id", settings=(("context", 4096),)
        )
    )
    api = API()
    app = replace(app, verifier=Verifier(api), host=TwoPorts(tmp_path))
    review = preview(app, verify(base.id, other.id))
    assert [step.kind for step in review.steps] == ["pull-base", "build-image", "convert", "verify"]
    step = review.steps[-1]
    assert dict(step.inputs)["profile"] == other.id
    assert dict(step.inputs)["lifecycle"] == "temporary"
    assert not step.allow_reuse
    assert {"gpu", "docker", "loopback-publish", "egress-unrestricted"} <= set(step.access)
    assert {DEVICE.claim, "port:5201"} <= set(review.claims)
    assert "port:5190" not in review.claims
    assert not run.effects

    job = app.run_worker(approve(app, review, "verify"), 1)

    assert job.state == JobState.SUCCEEDED, job.progress
    assert run.effects == ["pull", "build", "create", "start", "create", "start", "stop"]
    assert {port for port, _, _ in api.requests} == {5201}
    (request,) = [json.loads(body) for _, _, body in api.requests if body]
    assert request["model"] == "model-id"
    _, service = run.processes.values()
    assert "4096" in service.args
    assert service.status == "exited"
    assert not Endpoints(app.store).list()
    assert not app.profiles().catalog.list(Kind.INSTANCE)
    (evidence,) = results(app)
    assert evidence["container"] == service.id
    assert evidence["profile"] == other.id
    assert evidence["work"] == dict(job.progress[-1].outputs)["producer"]
    assert evidence["checks"] == {"model": "passed", "inference": "passed"}


def test_prepare_runs_selected_tests_sequentially_on_one_image(tmp_path: Path) -> None:
    run = External()
    app, base = selected(tmp_path, run)
    other = app.profiles().create(replace(base.draft, name="Other", port=5201))
    api = API(listing=b'{"data":[{"id":"local-api"}]}', model="local-api")
    app = replace(app, verifier=Verifier(api), host=TwoPorts(tmp_path))
    review = preview(app, verify(base.id, other.id, base.id))

    job = app.run_worker(approve(app, review, "both"), 1)

    assert job.state == JobState.SUCCEEDED, job.progress
    assert run.effects.count("build") == 1
    assert run.effects[-6:] == ["create", "start", "stop"] * 2
    assert sorted(port for port, _, body in api.requests if body) == [5190, 5201]
    assert {row["profile"] for row in results(app)} == {base.id, other.id}


@pytest.mark.parametrize("failure", ["model", "inference"])
def test_prepare_fails_and_records_checks_when_verification_fails(
    tmp_path: Path, failure: str
) -> None:
    run = External()
    app, profile = prepared(tmp_path, run)
    api = API(model="local-api", content="")
    expected = {"model": "failed"}
    if failure == "inference":
        api.listing = b'{"data":[{"id":"local-api"}]}'
        expected = {"model": "passed", "inference": "failed"}
    app = replace(app, verifier=Verifier(api))
    review = preview(app, verify(profile.id, profile.id))

    job = app.run_worker(approve(app, review, "failure"), 1)

    assert job.state == JobState.FAILED, job.progress
    assert run.effects[-3:] == ["create", "start", "stop"]
    assert sum(bool(body) for _, _, body in api.requests) == (failure == "inference")
    (record,) = results(app)
    assert record["checks"] == expected


@pytest.mark.parametrize("fault", ["create", "start", "stop"])
def test_reconcile_never_replays_temporary_launch_or_inference_after_loss(
    tmp_path: Path, fault: str
) -> None:
    run = External()
    app, profile = prepared(tmp_path, run)
    api = API(listing=b'{"data":[{"id":"local-api"}]}', model="local-api")
    app = replace(app, verifier=Verifier(api))
    review = preview(app, verify(profile.id, profile.id))
    run.lost = fault
    key = approve(app, review, "lost")
    pending = app.run_worker(key, 1)
    assert pending.state == JobState.UNCERTAIN, pending.progress
    requests = list(api.requests)
    before = list(run.effects)
    app.profiles().edit(profile.id, 1, replace(profile.draft, port=5210))

    job = app.operations().reconcile(key, pending.revision)

    assert api.requests == requests
    assert run.effects == before + (["stop"] if fault == "start" else [])
    if fault == "create":
        assert job.state == JobState.UNCERTAIN
        with pytest.raises(Problem) as error:
            approve(app, preview(app, verify(profile.id, profile.id)), "conflict")
        assert error.value.reason == Reason.CONFLICT
    else:
        assert all(process.status == "exited" for process in run.processes.values())
        assert job.state == (JobState.SUCCEEDED if fault == "stop" else JobState.FAILED)


def test_reconcile_rejects_previous_success_when_another_attempt_is_interrupted(
    tmp_path: Path,
) -> None:
    run = External()
    app, profile = prepared(tmp_path, run)
    api = API(listing=b'{"data":[{"id":"local-api"}]}', model="local-api")
    app = replace(app, verifier=Verifier(api))
    review = preview(app, verify(profile.id, profile.id))
    assert app.run_worker(approve(app, review, "first"), 1).state == JobState.SUCCEEDED
    run.lost = "start"
    key = approve(app, review, "second")
    pending = app.run_worker(key, 1)

    job = app.operations().reconcile(key, pending.revision)

    assert job.state == JobState.FAILED, job.progress
    assert run.effects[-6:] == ["create", "start", "stop"] * 2
    assert sum(bool(body) for _, _, body in api.requests) == 1


def test_reconcile_never_stops_a_replacement_with_the_same_operation_label(tmp_path: Path) -> None:
    run = External()
    app, profile = prepared(tmp_path, run)
    run.lost = "start"
    key = approve(app, preview(app, verify(profile.id, profile.id)), "lost")
    pending = app.run_worker(key, 1)
    assert pending.state == JobState.UNCERTAIN
    _, service = run.processes.values()
    replacement = replace(service, id="b" * 64)
    run.processes[service.id] = replacement

    job = app.operations().reconcile(key, pending.revision)

    assert job.state == JobState.UNCERTAIN
    assert replacement.status == "running"
    assert "stop" not in run.effects


def test_prepare_bounds_readiness_without_inference_when_api_unavailable(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    run = External()
    app, profile = prepared(tmp_path, run)
    requests = []

    def unavailable(port: int, path: str, body: bytes) -> bytes:
        requests.append((port, path, body))
        raise Problem(Reason.UNAVAILABLE, "Loading")

    monkeypatch.setattr("llm_recipes.infrastructure.temporary._READY_SECONDS", 0)
    app = replace(app, verifier=Verifier(unavailable))
    review = preview(app, verify(profile.id, profile.id))

    job = app.run_worker(approve(app, review, "timeout"), 1)

    assert job.state == JobState.FAILED
    assert requests == [(5190, "/v1/models", b"")]
    assert run.effects[-1] == "stop"
    (record,) = results(app)
    assert record["checks"] == {"model": "timeout"}


def test_prepare_does_not_retry_inference_when_the_response_is_lost(tmp_path: Path) -> None:
    run = External()
    app, profile = prepared(tmp_path, run)
    calls = []

    def lost(port: int, path: str, body: bytes) -> bytes:
        calls.append((port, path))
        if body:
            raise Problem(Reason.UNAVAILABLE, "Response lost")
        return b'{"data":[{"id":"local-api"}]}'

    app = replace(app, verifier=Verifier(lost))
    review = preview(app, verify(profile.id, profile.id))

    job = app.run_worker(approve(app, review, "response"), 1)

    assert job.state == JobState.FAILED
    assert calls.count((5190, "/v1/chat/completions")) == 1
    assert run.effects[-1] == "stop"
    (record,) = results(app)
    assert record["checks"] == {"model": "passed", "inference": "unconfirmed"}


def test_reconcile_confirms_termination_when_cancellation_races_inference(tmp_path: Path) -> None:
    run = External()
    app, profile = prepared(tmp_path, run)
    api = API(listing=b'{"data":[{"id":"local-api"}]}', model="local-api")

    def cancel(port: int, path: str, body: bytes) -> bytes:
        if body:
            active = app.jobs.inspect_job(key)
            app.jobs.cancel(key, active.revision)
        return api(port, path, body)

    app = replace(app, verifier=Verifier(cancel))
    review = preview(app, verify(profile.id, profile.id))
    key = approve(app, review, "cancel")
    pending = app.run_worker(key, 1)
    assert pending.state == JobState.UNCERTAIN

    result = app.operations().reconcile(key, pending.revision)

    assert result.state == JobState.CANCELLED
    assert run.effects[-3:] == ["create", "start", "stop"]
    assert sum(bool(body) for _, _, body in api.requests) == 1
    assert approve(app, review, "new") != key


@pytest.mark.parametrize("phase", ["create", "ready", "before-inference"])
def test_verify_suppresses_remaining_dispatch_after_cancellation(
    tmp_path: Path, phase: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    run = External()
    app, profile = prepared(tmp_path, run)
    api = API(listing=b'{"data":[{"id":"local-api"}]}', model="local-api")

    def cancel() -> None:
        app.jobs.cancel(key, app.jobs.inspect_job(key).revision)

    def answer(port: int, path: str, body: bytes) -> bytes:
        reply = api(port, path, body)
        if phase != "create" and len(api.requests) == (1 if phase == "ready" else 2):
            cancel()
        return reply

    app = replace(app, verifier=Verifier(answer))
    review = preview(app, verify(profile.id, profile.id))
    key = approve(app, review, "cancel")
    run.effects.clear()
    command = External.__call__

    def intercept(self: External, argv: tuple[str, ...], *, foreground: bool = False) -> Result:
        result = command(self, argv, foreground=foreground)
        if phase == "create" and argv[5:7] == ("container", "create"):
            cancel()
        return result

    monkeypatch.setattr(External, "__call__", intercept)

    pending = app.run_worker(key, 1)

    assert pending.state == JobState.UNCERTAIN
    assert not any(body for _, _, body in api.requests)
    assert len(api.requests) == {"create": 0, "ready": 1, "before-inference": 2}[phase]
    effects = ["create"] if phase == "create" else ["create", "start", "stop"]
    assert run.effects == effects
    if phase == "create":
        assert dict(pending.progress[0].outputs)["start_authorized"] is False
    with pytest.raises(Problem) as conflict:
        app.jobs.submit(review, "concurrent")
    assert conflict.value.reason == Reason.CONFLICT
    final = app.operations().reconcile(key, pending.revision)
    assert final.state == JobState.CANCELLED
    assert run.effects == effects
    assert not any(p.status == "running" for p in run.processes.values())
    assert not results(app)
    assert approve(app, review, "new") != key


@pytest.mark.parametrize("condition", ["created", "cancelled", "substituted", "running", "exited"])
def test_reconcile_proves_withheld_start_after_interrupted_creation_publication(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, condition: str
) -> None:
    run = External()
    app, profile = prepared(tmp_path, run)
    api = API()
    app = replace(app, verifier=Verifier(api))
    review = preview(app, verify(profile.id, profile.id))
    key = approve(app, review, "interrupted")
    run.effects.clear()
    publish = Catalog.publish

    def interrupt(catalog: Catalog, records: tuple[Resource, ...]) -> None:
        if records[0].kind == Kind.VERIFICATION:
            if condition == "cancelled":
                app.jobs.cancel(key, app.jobs.inspect_job(key).revision)
            raise Problem(Reason.UNAVAILABLE, "Publication interrupted")
        publish(catalog, records)

    with monkeypatch.context() as patch:
        patch.setattr(Catalog, "publish", interrupt)
        pending = app.run_worker(key, 1)
    assert pending.state == JobState.UNCERTAIN
    journal = dict(pending.progress[0].outputs)
    assert journal["start_authorized"] is False
    assert not app.profiles().catalog.list(Kind.VERIFICATION)
    created = run.processes[str(journal["created"])]
    if condition == "substituted":
        created.id = "e" * 64
    elif condition in ("running", "exited"):
        created.status = condition
    reopened = launcher(
        None, False, authority=app.store.authority, host=Hardware(tmp_path), run=run
    )
    reopened = replace(reopened, verifier=Verifier(api))

    job = reopened.operations().reconcile(key, pending.revision)

    assert run.effects == ["create"]
    assert not api.requests
    if condition in ("created", "cancelled"):
        assert job.state == (JobState.FAILED if condition == "created" else JobState.CANCELLED)
        assert approve(reopened, review, "new") != key
    else:
        assert job.state == JobState.UNCERTAIN
        with pytest.raises(Problem) as conflict:
            reopened.jobs.submit(review, "concurrent")
        assert conflict.value.reason == Reason.CONFLICT
