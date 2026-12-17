"""CPU acceptance cases for a fresh, isolated installation of the wheel."""

import json
from contextlib import redirect_stdout
from dataclasses import asdict, replace
from io import StringIO
from pathlib import Path
from typing import Any
from unittest.mock import patch

from llm_recipes import bootstrap, cli
from llm_recipes.application import removal
from llm_recipes.application.catalog import Kind
from llm_recipes.application.contracts import Job, JobState, Request, Workspace
from llm_recipes.application.jobs.operations import Controls
from llm_recipes.application.models.importing import import_request
from llm_recipes.application.profiles import Draft
from llm_recipes.application.runtimes.acquisition import Strategy
from llm_recipes.application.verification import Verifier
from llm_recipes.bootstrap import Launcher, launcher
from llm_recipes.domain.contracts import Problem, Reason, Review
from llm_recipes.infrastructure.processes import Result
from tests.adapters.strata.fixture import gguf
from tests.instances.external import DEVICE, IMAGE, External, Hardware, RuntimeHost


def exercise_starter(home: Path, family: str) -> None:
    """Build a starter from the installed wheel without models or a staging directory."""
    authority = home / "test-authority"
    runner = RuntimeHost()
    docker_calls: list[tuple[str, ...]] = []

    def run(argv: tuple[str, ...], *, foreground: bool = False) -> Result:
        docker_calls.append(argv)
        return runner(argv, foreground=foreground)

    def installed(data: Path | None, offline: bool, *, authority: Path) -> Launcher:
        return launcher(data, offline, authority=authority, host=Hardware(home), run=run)

    def invoke(*args: str, status: int = 0) -> dict[str, Any]:
        out = StringIO()
        with redirect_stdout(out), patch.object(bootstrap, "launcher", installed):
            actual = cli.main(["--json", *args], authority=authority)
        assert actual == status, (args, out.getvalue())
        return dict(json.loads(out.getvalue())["error" if actual else "result"])

    rows = invoke("runtimes", "list")["rows"]
    assert {row["label"]: row["releases"][0][1] for row in rows} == {
        "radiance": "v2.10.1",
        "strata": "v0.2.33",
        "tabbyapi": "v1.7.4",
    }
    assert {row["state"] for row in rows} == {"Available"}
    by_family = {row["label"]: row for row in rows}
    (release,) = invoke("runtimes", "versions", by_family[family]["key"])["releases"]
    assert not release["registered"]
    assert not docker_calls
    target, digest = release["id"], release["runtime"]["bundle"]
    command: tuple[str, ...] = ("runtimes", "build", target)
    manifest = Path(cli.__file__).parents[1] / "runtime_contexts" / family / "manifest.json"
    exact_manifest = manifest.read_bytes()

    uncached = invoke("--offline", *command, "--dry-run")
    (register, pull, build) = uncached["steps"]
    assert register["kind"] == "register-packaged-bundle"
    assert dict(register["inputs"])["sha256"] == digest
    assert not register["access"]
    assert pull["kind"] == "pull-base"
    assert "@sha256:" in pull["target"]
    assert any(pull["target"] in message for message in uncached["blockers"])
    assert build["kind"] == "build-image"
    assert build["requires"] == [register["target"], pull["target"]]

    runner.base = True
    cached = invoke("--offline", *command, "--dry-run")
    assert [step["kind"] for step in cached["steps"]] == ["register-packaged-bundle", "build-image"]
    identity = json.loads(dict(cached["facts"])["identity"])
    assert identity["bundle"] == digest
    if family == "radiance":
        assert not cached["blockers"]
        assert "Wrap the pinned Radiance base image" in identity["build_mode"]
        assert dict(cached["facts"])["transfer_bytes"] == 0
        command = ("--offline", *command)
        exact = cached
    else:
        assert cached["blockers"]
        assert identity["build_mode"].startswith("Compile pinned ")
        runner.base = False
        exact = invoke(*command, "--dry-run")
        assert exact["steps"] == uncached["steps"]
    assert not exact["blockers"]
    wrong = invoke(*command, "--approve", "0" * 64, "--submission-id", "wrong", status=3)
    assert wrong["reason"] == "changed"
    assert not invoke("jobs", "list")["jobs"]
    assert not runner.effects

    receipt = invoke(*command, "--approve", exact["digest"], "--submission-id", "exact")
    assert receipt["digest"] == exact["digest"]
    job = receipt["job_id"]
    app = installed(None, family == "radiance", authority=authority)
    data = app.store.roots.data
    before_dispatch = tuple(docker_calls)
    unavailable = manifest.with_suffix(".unavailable")
    manifest.rename(unavailable)
    try:
        manifest.write_bytes(exact_manifest + b"\n")
        app.run_worker(job, 1)
    except Problem as error:
        if error.reason != Reason.CHANGED:
            raise
    else:
        raise AssertionError("A changed packaged manifest must prevent execution")
    finally:
        unavailable.replace(manifest)
    assert tuple(docker_calls) == before_dispatch
    assert not (data / "bundles").exists()
    assert not runner.effects

    finished = app.run_worker(job, 1)
    assert finished.state == JobState.SUCCEEDED, finished.progress
    assert runner.effects == (["build"] if family == "radiance" else ["pull", "build"])
    assert runner.bundle == digest
    assert (data / "bundles" / digest / "manifest.json").read_bytes() == exact_manifest
    current = {row["label"]: row for row in invoke("runtimes", "list")["rows"]}
    assert current[family]["state"] == "Built"
    assert current[family]["releases"] == [[target, release["runtime"]["release"]]]
    assert not invoke("models", "list")["rows"]
    assert not invoke("profiles", "list")["rows"]

    runner.base = False
    manifest.rename(unavailable)
    try:
        reused = invoke("--offline", "runtimes", "build", target)
        assert not reused["blockers"]
        assert not reused["steps"]
        inputs = json.loads(dict(reused["facts"])["inputs"])
        assert any(pin[0] == IMAGE.removeprefix("sha256:") for pin in inputs.values())
    finally:
        unavailable.rename(manifest)


def _refuse(ops: Controls, review: Review, key: str, reason: Reason) -> None:
    try:
        ops.approve(review, key)
    except Problem as error:
        if error.reason != reason:
            raise
    else:
        raise AssertionError(f"Expected {reason} for {key}")


def _check_verifications(
    app: Launcher, runner: External, installation: str, targets: tuple[str, str]
) -> None:
    evidence = []
    for record in app.profiles().catalog.list(Kind.VERIFICATION):
        result = json.loads(record.payload)
        if "checks" not in result:
            continue
        assert ("installation", installation) in record.inputs
        assert result["checks"] == {"model": "passed", "inference": "passed"}
        service = runner.processes[result["container"]]
        assert IMAGE in service.args
        assert service.status == "exited"
        evidence.append(result)
    assert len(evidence) == 2
    assert {row["profile"] for row in evidence} == set(targets)
    assert len({row["container"] for row in evidence}) == 2


def _check_recovery(app: Launcher, ops: Controls, verified: Job, history: Review) -> None:
    remaining = app.jobs.recent()
    assert verified.id not in {job.id for job in remaining}
    output = StringIO()
    with redirect_stdout(output):
        status = cli.main(["--json", "jobs", "submission", "verify"], authority=app.store.authority)
    assert status == 0, output.getvalue()
    receipt = ops.inspect_submission("verify")
    assert receipt is not None
    assert receipt.history_cleared
    assert receipt.detail_id is None
    assert receipt.submission_id == "verify"
    assert receipt.store == verified.review.store
    assert receipt.job_id == verified.id
    assert receipt.digest == verified.review.digest
    assert receipt.disposition == "succeeded"
    assert json.loads(output.getvalue())["result"] == {
        **asdict(receipt),
        "state": "history_cleared",
    }
    replay = ops.approve(verified.review, "verify")
    assert replay == receipt
    _refuse(ops, history, "verify", Reason.CONFLICT)
    assert ops.inspect_submission("verify") == receipt
    assert app.jobs.recent() == remaining


def exercise(home: Path, sha: str) -> None:
    """Exercise reviewed build, shared verification, protected cleanup and receipt replay."""
    authority = home / "test-authority"
    runner = External()
    requests: list[str] = []
    scheduled: list[tuple[str, int]] = []

    def request(port: int, path: str, body: bytes) -> bytes:
        assert port == 5190
        (service,) = [p for p in runner.processes.values() if p.status == "running"]
        assert IMAGE in service.args
        requests.append(path)
        if path == "/v1/models":
            assert not body
            return b'{"data":[{"id":"shared-api"}]}'
        assert path == "/v1/chat/completions"
        assert json.loads(body)["model"] == "shared-api"
        return (
            b'{"model":"shared-api","choices":[{"finish_reason":"stop",'
            b'"message":{"role":"assistant","content":"Hello"}}]}'
        )

    def reopen() -> Launcher:
        app = launcher(None, False, authority=authority, host=Hardware(home), run=runner)
        return replace(app, verifier=Verifier(request))

    def schedule(job: str, revision: int) -> None:
        scheduled.append((job, revision))

    app = reopen()
    ops = app.operations(spawn=schedule)
    runtimes = app.runtimes()
    profiles = app.profiles()
    catalog = profiles.catalog
    assert not app.jobs.recent()
    assert not catalog.list(Kind.MODEL)

    def run(key: str, review: Review) -> Job:
        assert not review.blockers, review.blockers
        assert review.steps
        # Drop the client acknowledgment. Only the detached scheduler knows which job to run.
        ops.approve(review, key)
        (work,) = scheduled
        scheduled.clear()
        job = app.run_worker(*work)
        assert job.state == JobState.SUCCEEDED, job.progress
        assert job.review.digest == review.digest
        return job

    install = runtimes.register(home / "release", sha, ops, app.observe(Workspace.RUNTIMES))
    run("install", install)
    (release,) = catalog.list(Kind.RELEASE)
    build = ops.preview(Request("runtimes.build", release.id), app.observe(Workspace.RUNTIMES))
    assert [s.kind for s in build.steps] == ["pull-base", "build-image"]
    assert not runner.effects
    run("build", build)
    (installation,) = runtimes.release(release.id).installations
    assert installation.image == IMAGE
    assert runner.effects == ["pull", "build"]
    assert not requests
    assert not runner.processes
    assert not catalog.list(Kind.MODEL)
    assert not catalog.list(Kind.VARIANT)
    assert not catalog.list(Kind.VERIFICATION)

    model = home / "shared.gguf"
    content = gguf()
    model.write_bytes(content)
    run("register", ops.preview(import_request((model,), "symlink"), app.observe(Workspace.MODELS)))
    (variant,) = catalog.list(Kind.VARIANT)
    draft = Draft(
        "First",
        variant.id,
        release.id,
        DEVICE.claim,
        5190,
        "shared-api",
        installation=installation.id,
    )
    first = profiles.create(draft)
    second = profiles.create(replace(draft, name="Second", settings=(("context", 4096),)))
    targets = (first.id, second.id)
    assert first.id != second.id
    assert first.draft.name != second.draft.name
    assert first.draft.installation == second.draft.installation == installation.id
    selection = runtimes.select(release.id, Strategy.AUTO, targets, installation.id)
    combined = runtimes.preview(selection, ops, app.observe(Workspace.RUNTIMES))
    assert [s.kind for s in combined.steps] == ["convert", "verify", "verify"]
    checks = combined.steps[1:]
    assert {dict(s.inputs)["profile"] for s in checks} == set(targets)
    assert all(installation.id in s.requires for s in checks)
    assert runner.effects == ["pull", "build"]
    assert not requests
    verified = run("verify", combined)
    assert runner.effects == ["pull", "build", "create", "start"] + ["create", "start", "stop"] * 2
    assert requests.count("/v1/chat/completions") == 2
    _check_verifications(app, runner, installation.id, targets)

    effects = runner.effects.copy()
    calls = requests.copy()
    protected = {kind: catalog.list(kind) for kind in Kind}
    unsafe = app.cleanup().plan(removal.request("installation", (installation.id,)))
    assert all(any(key in blocker for blocker in unsafe.blockers) for key in targets)
    _refuse(ops, unsafe, "unsafe", Reason.BLOCKED)
    assert ops.inspect_submission("unsafe") is None
    assert not scheduled

    history = app.cleanup().plan(removal.request("history", (verified.id,)))
    assert [s.target for s in history.steps] == [verified.id]
    run("clear", history)
    reopened = reopen()
    recovery = reopened.operations(spawn=schedule)
    _check_recovery(reopened, recovery, verified, history)
    assert reopened.runtimes().installation(installation.id) == IMAGE
    assert {kind: catalog.list(kind) for kind in Kind} == protected
    assert model.read_bytes() == content
    for target in targets:
        reuse = recovery.preview(Request("prepare", target), reopened.observe(Workspace.PROFILES))
        assert not reuse.blockers, reuse.blockers
        assert not reuse.steps
    assert not scheduled
    assert runner.effects == effects
    assert requests == calls
