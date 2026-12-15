"""CPU acceptance cases for a fresh, isolated installation of the wheel."""

import json
from contextlib import redirect_stdout
from dataclasses import asdict, replace
from io import StringIO
from pathlib import Path

from llm_recipes import cli
from llm_recipes.application import removal
from llm_recipes.application.catalog import Kind
from llm_recipes.application.contracts import Job, JobState, Request, Workspace
from llm_recipes.application.jobs.operations import Controls
from llm_recipes.application.profiles import Draft
from llm_recipes.application.runtimes.acquisition import Strategy
from llm_recipes.application.verification import Verifier
from llm_recipes.bootstrap import Launcher, launcher
from llm_recipes.domain.contracts import Problem, Reason, Review
from tests.adapters.strata.fixture import gguf
from tests.instances.external import DEVICE, IMAGE, External, Hardware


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
    run("register", ops.preview(Request("models.add", str(model)), app.observe(Workspace.MODELS)))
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
