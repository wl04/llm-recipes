import json
from dataclasses import replace
from pathlib import Path

import pytest

from llm_recipes.application.contracts import InstanceKey, Job, JobState, Request, Workspace
from llm_recipes.application.profiles import Profile
from llm_recipes.application.verification import Verifier
from llm_recipes.bootstrap import Launcher
from llm_recipes.domain.contracts import Problem, Reason, canonical
from llm_recipes.infrastructure.database.endpoints import Endpoints
from tests.instances.external import External
from tests.instances.test_lifecycle import prepared, start
from tests.instances.test_runtime import approve, preview
from tests.instances.test_verification import API


def execute(app: Launcher, request: Request, key: str) -> Job:
    job = app.run_worker(approve(app, preview(app, request), key), 1)
    assert job.state == JobState.SUCCEEDED, job.progress
    return job


def attach(app: Launcher, instance: InstanceKey, tmp_path: Path) -> Path:
    path = tmp_path / ".pi/agent/models.json"
    path.parent.mkdir(mode=0o700, parents=True)
    path.write_text(
        '{"$schema":"models.schema.json","providers":{"unrelated":{"apiKey":"private-example"}}}'
    )
    path.chmod(0o600)
    (row,) = app.observe(Workspace.INSTANCES).rows
    request = Request("clients.pi", instance.key, (("revision", row.revision),))
    plan = preview(app, request)
    assert "private-example" not in canonical(dict(plan.facts))
    changes = str(dict(plan.facts)["changes"])
    assert "llm-recipes-5190" in changes
    assert "http://127.0.0.1:5190/v1" in changes
    assert "local-api" in changes
    assert "llm-recipes" not in path.read_text()
    client = app.run_worker(approve(app, plan, "attach"), 1)
    assert client.state == JobState.SUCCEEDED, client.progress
    app.jobs.clear(client.id, client.revision)
    return path


def bound(tmp_path: Path) -> tuple[Launcher, Profile, Path]:
    app, profile = prepared(tmp_path, External())
    instance = start(app, profile)
    path = attach(app, instance, tmp_path)
    execute(app, Request("instances.stop", instance.key), "stop")
    return app, profile, path


def rebind(app: Launcher, profile: Profile) -> Request:
    (row,) = app.observe(Workspace.INSTANCES, "endpoints").rows
    assert "rebind" in row.actions
    assert "release" in row.actions
    return Request(
        "endpoints.rebind",
        row.key,
        (
            ("revision", row.revision),
            ("profile", profile.id),
            ("profile_revision", str(profile.revision)),
        ),
    )


def verify_inference(app: Launcher, instance: InstanceKey, key: str) -> None:
    api = API(listing=b'{"data":[{"id":"local-api"}]}', model="local-api")
    verifying = replace(app, verifier=Verifier(api))
    plan = preview(verifying, Request("instances.verify", instance.key))
    job_id = approve(verifying, plan, key)
    assert not api.requests

    job = verifying.run_worker(job_id, 1)

    assert job.state == JobState.SUCCEEDED, job.progress
    listing, inference = api.requests
    assert listing == (5190, "/v1/models", b"")
    port, path, body = inference
    assert (port, path) == (5190, "/v1/chat/completions")
    assert json.loads(body) == {
        "model": "local-api",
        "messages": [{"role": "user", "content": "Reply with one word: ready."}],
        "max_tokens": 128,
        "stream": False,
    }
    connection = app.instances().describe_connection(instance)
    assert connection.instance == instance
    assert connection.url == "http://127.0.0.1:5190/v1"
    assert connection.served_id == "local-api"
    assert dict(connection.capabilities)["tools"] == "unknown"


def assert_pi_binding(content: bytes, served_id: str) -> None:
    config = json.loads(content)
    assert config["$schema"] == "models.schema.json"
    providers = config["providers"]
    assert providers.keys() == {"unrelated", "llm-recipes-5190"}
    assert providers["unrelated"] == {"apiKey": "private-example"}
    provider = providers["llm-recipes-5190"]
    assert provider["baseUrl"] == "http://127.0.0.1:5190/v1"
    (model,) = provider["models"]
    assert model["id"] == served_id


def test_restart_preserves_one_pi_binding_when_instance_identity_changes(tmp_path: Path) -> None:
    run = External()
    app, profile = prepared(tmp_path, run)
    ports = Endpoints(app.store)
    first = start(app, profile)
    verify_inference(app, first, "verify-first")
    path = attach(app, first, tmp_path)
    attached = path.read_bytes()
    assert_pi_binding(attached, "local-api")
    (active,) = ports.list()
    assert active.identity == first
    assert active.clients == ("llm-recipes-5190",)

    execute(app, Request("instances.stop", first.key), "stop")

    assert run.processes[first.container].status == "exited"
    assert not app.observe(Workspace.INSTANCES).rows
    (reserved,) = ports.list()
    assert reserved.port == 5190
    assert reserved.identity is None
    assert reserved.service == active.service
    assert reserved.clients == active.clients
    assert path.read_bytes() == attached

    execute(app, Request("instances.start", profile.id), "restart")

    (restarted,) = ports.list()
    second = restarted.identity
    assert second is not None
    assert second.container != first.container
    assert run.processes[second.container].status == "running"
    assert restarted.service == active.service
    assert restarted.clients == active.clients
    (row,) = app.observe(Workspace.INSTANCES).rows
    assert row.key == second.key
    assert dict(row.details)["pi_managed"] is True
    assert "pi" not in row.actions
    verify_inference(app, second, "verify-second")
    assert path.read_bytes() == attached


@pytest.mark.parametrize("approved", [False, True])
def test_rebind_refuses_review_when_replacement_revision_changes(
    tmp_path: Path, approved: bool
) -> None:
    app, profile, path = bound(tmp_path)
    ports = Endpoints(app.store)
    reserved = ports.list()
    original = path.read_bytes()
    profiles = app.profiles()
    replacement = profiles.edit(profile.id, 1, replace(profile.draft, served_id="different"))
    review = preview(app, rebind(app, replacement))
    job_id = approve(app, review, "stale") if approved else None
    profiles.edit(replacement.id, replacement.revision, replace(replacement.draft, name="Renamed"))

    if job_id is None:
        with pytest.raises(Problem) as stale:
            approve(app, review, "stale")
        assert not app.jobs.inspect_submission("stale")
    else:
        with pytest.raises(Problem) as stale:
            app.run_worker(job_id, 1)

    assert stale.value.reason == Reason.CHANGED
    assert ports.list() == reserved
    assert path.read_bytes() == original


def test_rebind_requires_explicit_review_when_same_api_id_has_different_settings(
    tmp_path: Path,
) -> None:
    app, profile, path = bound(tmp_path)
    ports = Endpoints(app.store)
    assert ports.list()[0].clients == ("llm-recipes-5190",)
    new = app.profiles().edit(profile.id, 1, replace(profile.draft, settings=(("context", 4096),)))
    with pytest.raises(Problem) as conflict:
        approve(app, preview(app, Request("instances.start", new.id)), "other")
    assert conflict.value.reason == Reason.CONFLICT
    request = rebind(app, new)
    reviewed = preview(app, request)
    assert dict(reviewed.facts)["replacement"] != dict(reviewed.facts)["service"]

    execute(app, request, "rebind")

    provider = json.loads(path.read_bytes())["providers"]["llm-recipes-5190"]
    assert provider["models"][0]["contextWindow"] == 4096
    assert ports.list()[0].service == dict(reviewed.facts)["replacement"]
    app.profiles().remove(new.id, 2)
    (row,) = app.observe(Workspace.INSTANCES, "endpoints").rows
    execute(app, Request("endpoints.release", row.key, (("revision", row.revision),)), "release")
    assert not ports.list()
    assert json.loads(path.read_bytes()) == {
        "$schema": "models.schema.json",
        "providers": {"unrelated": {"apiKey": "private-example"}},
    }


@pytest.mark.parametrize("published", [True, False])
def test_reconcile_locks_old_service_until_interrupted_rebind_is_verified(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    published: bool,
) -> None:
    import os

    app, profile, path = bound(tmp_path)
    new = app.profiles().edit(profile.id, 1, replace(profile.draft, served_id="different"))
    request = rebind(app, new)
    review = preview(app, request)
    key = approve(app, review, "rebind")
    swap = os.replace

    def lost(src: str, dst: str, *, src_dir_fd: int, dst_dir_fd: int) -> None:
        if published:
            swap(src, dst, src_dir_fd=src_dir_fd, dst_dir_fd=dst_dir_fd)
        raise OSError("Unconfirmed publish")

    with monkeypatch.context() as patch:
        patch.setattr(os, "replace", lost)
        pending = app.run_worker(key, 1)
    assert pending.state == JobState.UNCERTAIN
    ports = Endpoints(app.store)
    (locked,) = ports.list()
    assert locked.service == dict(review.facts)["service"]
    assert locked.clients == ("llm-recipes-5190",)
    (row,) = app.observe(Workspace.INSTANCES, "endpoints").rows
    assert row.state == "Pending"
    assert row.actions == ("reconcile",)
    before = path.read_bytes()

    execute(app, Request("endpoints.reconcile", row.key, (("revision", row.revision),)), "resolve")

    assert path.read_bytes() == before
    assert app.jobs.inspect_job(key).state == (JobState.SUCCEEDED if published else JobState.FAILED)
    expected = "replacement" if published else "service"
    (resolved,) = ports.list()
    assert resolved.service == dict(review.facts)[expected]
    assert resolved.clients == locked.clients
    assert not resolved.intent
    assert_pi_binding(before, "different" if published else "local-api")
    (row,) = app.observe(Workspace.INSTANCES, "endpoints").rows
    assert row.state == "Reserved"
    assert set(row.actions) == {"rebind", "release"}


@pytest.mark.parametrize("operation", ["clients.pi", "endpoints.release"])
def test_reconcile_preserves_applied_client_change_after_late_cancellation(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    operation: str,
) -> None:
    import os

    if operation == "clients.pi":
        app, profile = prepared(tmp_path, External())
        instance = start(app, profile)
        path = tmp_path / ".pi/agent/models.json"
        path.parent.mkdir(mode=0o700, parents=True)
        request = Request(operation, instance.key)
    else:
        app, profile, path = bound(tmp_path)
        request = Request(operation, "port:5190")
    key = approve(app, preview(app, request), "edit")
    swap = os.replace

    def lost(src: str, dst: str, *, src_dir_fd: int, dst_dir_fd: int) -> None:
        swap(src, dst, src_dir_fd=src_dir_fd, dst_dir_fd=dst_dir_fd)
        app.jobs.cancel(key, app.jobs.inspect_job(key).revision)
        raise OSError("Lost publication acknowledgment")

    with monkeypatch.context() as patch:
        patch.setattr(os, "replace", lost)
        pending = app.run_worker(key, 1)
    assert pending.state == JobState.UNCERTAIN
    before = path.read_bytes()

    result = app.operations().reconcile(key, pending.revision)

    assert result.state == JobState.SUCCEEDED
    assert path.read_bytes() == before
    if operation == "clients.pi":
        assert Endpoints(app.store).list()[0].clients == ("llm-recipes-5190",)
        assert "pi" not in app.observe(Workspace.INSTANCES).rows[0].actions
    else:
        assert not Endpoints(app.store).list()


def test_attach_rechecks_live_identity_inside_client_lock_before_reserving(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import fcntl
    import os

    run = External()
    app, profile = prepared(tmp_path, run)
    instance = start(app, profile)
    path = tmp_path / ".pi/agent/models.json"
    path.parent.mkdir(mode=0o700, parents=True)
    key = approve(app, preview(app, Request("clients.pi", instance.key)), "pi")
    lock = fcntl.flock

    def replace_server(fd: int, mode: int) -> None:
        lock(fd, mode)
        if mode & fcntl.LOCK_EX and os.path.samestat(os.fstat(fd), path.parent.stat()):
            run.processes[instance.container].id = "e" * 64

    monkeypatch.setattr(fcntl, "flock", replace_server)
    result = app.run_worker(key, 1)

    assert not path.exists()
    assert result.state == JobState.FAILED
    assert not Endpoints(app.store).list()[0].clients


def test_release_retains_binding_until_directory_sync_succeeds_during_recovery(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import os

    app, _, path = bound(tmp_path)
    key = approve(app, preview(app, Request("endpoints.release", "port:5190")), "release")
    original = path.stat()
    sync = os.fsync

    def fail_after_swap(fd: int) -> None:
        if (
            os.path.samestat(os.fstat(fd), path.parent.stat())
            and path.stat().st_ino != original.st_ino
        ):
            raise OSError("Directory flush failed")
        sync(fd)

    with monkeypatch.context() as patch:
        patch.setattr(os, "fsync", fail_after_swap)
        pending = app.run_worker(key, 1)
        assert pending.state == JobState.UNCERTAIN
        uncertain = app.operations().reconcile(key, pending.revision)

    assert uncertain.state == JobState.UNCERTAIN
    assert Endpoints(app.store).list()[0].clients == ("llm-recipes-5190",)
    assert app.operations().reconcile(key, uncertain.revision).state == JobState.SUCCEEDED
    assert not Endpoints(app.store).list()
