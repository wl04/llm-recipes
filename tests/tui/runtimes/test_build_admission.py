from dataclasses import replace
from pathlib import Path

import pytest

from llm_recipes import bootstrap
from llm_recipes.application.contracts import Job, JobState, Receipt, Request
from llm_recipes.application.jobs import worker_access_refused
from llm_recipes.application.jobs.recovery import Intent
from llm_recipes.bootstrap import Launcher, launcher
from llm_recipes.domain.contracts import Problem, Reason
from llm_recipes.infrastructure.database.endpoints import Endpoints
from llm_recipes.infrastructure.detached import Detached
from llm_recipes.infrastructure.processes import Result
from llm_recipes.tui.reviews.submission import Submission
from llm_recipes.tui.workspaces.jobs.commands import JobCommands
from tests.instances.external import External, Hardware
from tests.instances.test_lifecycle import prepared
from tests.instances.test_prepare import selected
from tests.instances.test_runtime import preview
from tests.runtimes.test_worker_access import refused_worker


@pytest.fixture
def detached(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> list[tuple[str, int]]:
    launches: list[tuple[str, int]] = []
    monkeypatch.setattr(bootstrap, "host_authority", lambda: tmp_path / "authority")
    monkeypatch.setattr(bootstrap, "require_foreground_terminal", lambda: None)
    monkeypatch.setattr(Detached, "__call__", lambda _, key, rev: launches.append((key, rev)))
    return launches


class CachedDocker(External):
    def __call__(self, argv: tuple[str, ...], *, foreground: bool = False) -> Result:
        assert not foreground
        if argv[0] == "/usr/bin/docker":
            return Result(1, err="permission denied")
        if argv == ("/usr/bin/sudo", "-V"):
            return Result(0, "Sudo version 1.9.17p2")
        assert argv[:4] == ("/usr/bin/sudo", "-n", "-N", "--")
        return super().__call__(argv[4:])


def build(tmp_path: Path, *, cached: bool = True) -> tuple[Launcher, Intent, Submission]:
    docker = CachedDocker(base=True) if cached else External(base=True)
    app = launcher(
        None, False, authority=tmp_path / "authority", host=Hardware(tmp_path), run=docker
    )
    store = app.store.initialize()
    family = next(iter(app.materials(store).runtime_families()))
    (release,) = app.runtimes().family(family).releases
    review = preview(app, Request("runtimes.build", release.id))
    return app, (store, review.operation, release.id), Submission(review)


def commands(app: Launcher) -> JobCommands:
    return JobCommands(
        app.operations(),
        recovery=app.job_recovery(),
        run_here=app.run_docker_job_here,
        admit_session_build=app.admit_session_build,
    )


def test_submit_returns_recoverable_queued_receipt_before_running_cached_build(
    tmp_path: Path, detached: list[tuple[str, int]]
) -> None:
    app, intent, attempt = build(tmp_path)
    jobs = commands(app)
    assert jobs.requires_session(attempt.review)

    receipt = jobs.submit(intent, attempt, session_build=True)

    assert isinstance(receipt, Receipt)
    assert attempt.matches(receipt)
    assert attempt.durable is not None
    assert app.job_recovery().find(intent) == attempt.durable
    assert jobs.submit(intent, attempt, session_build=True) == receipt
    job = jobs.receipt_job(receipt)
    assert isinstance(job, Job)
    assert job.state == JobState.QUEUED
    assert job.started_at is None
    assert app.run_docker_job_here(job).state == JobState.SUCCEEDED
    assert detached == []


def test_requires_session_excludes_cached_prepare_without_saved_profile_revision(
    tmp_path: Path,
) -> None:
    app, _, attempt = build(tmp_path)
    review = replace(attempt.review, operation="prepare")

    assert not commands(app).requires_session(review)


@pytest.mark.parametrize(
    ("cached", "opt_in", "executor"),
    [(False, True, True), (True, False, True), (True, True, False)],
    ids=["direct", "ordinary-approval", "no-session-executor"],
)
def test_submit_dispatches_detached_worker_when_session_build_does_not_apply(
    tmp_path: Path, detached: list[tuple[str, int]], cached: bool, opt_in: bool, executor: bool
) -> None:
    app, intent, attempt = build(tmp_path, cached=cached)
    jobs = commands(app)
    if not executor:
        jobs.run_here = None
    if opt_in:
        assert not jobs.requires_session(attempt.review)

    receipt = (
        jobs.submit(intent, attempt, session_build=True) if opt_in else jobs.submit(intent, attempt)
    )

    assert isinstance(receipt, Receipt)
    assert detached == [(receipt.job_id, 1)]


def test_submit_clears_only_proven_absent_attempt_when_access_expires_before_admission(
    tmp_path: Path, detached: list[tuple[str, int]]
) -> None:
    app, intent, attempt = build(tmp_path)
    jobs = commands(refused_worker(app))

    with pytest.raises(Problem) as refused:
        jobs.submit(intent, attempt, session_build=True)

    assert refused.value.reason == Reason.INTERACTIVE
    assert attempt.durable is None
    assert app.job_recovery().find(intent) is None
    assert app.jobs.inspect_submission(attempt.id) is None
    assert detached == []


@pytest.mark.parametrize("operation", ["prepare", "instances.start"])
def test_submit_runs_only_the_receipted_profile_job_in_session_when_docker_access_is_cached(
    tmp_path: Path, detached: list[tuple[str, int]], operation: str
) -> None:
    run = CachedDocker(base=True)
    app, profile = (selected if operation == "prepare" else prepared)(tmp_path, run)
    jobs = commands(app)
    review = preview(app, Request(operation, profile.id))
    intent = (review.store, operation, profile.id)
    attempt = Submission(review)
    before = run.effects.copy()

    receipt = jobs.submit(intent, attempt, session_build=True)

    assert isinstance(receipt, Receipt)
    assert jobs.requires_session(review)
    assert detached == []
    assert run.effects == before
    assert jobs.check_submission(attempt) == receipt
    queued = jobs.receipt_job(receipt)
    assert isinstance(queued, Job)
    assert queued.state == JobState.QUEUED
    assert queued.review == review
    assert app.run_docker_job_here(queued).state == JobState.SUCCEEDED
    assert len(Endpoints(app.store).list()) == (0 if operation == "prepare" else 1)
    if operation == "prepare":
        assert not preview(app, Request("instances.start", profile.id)).blockers


@pytest.mark.parametrize("operation", ["prepare", "instances.start"])
def test_submit_keeps_delayed_profile_job_detached_until_worker_proves_access_refusal(
    tmp_path: Path, detached: list[tuple[str, int]], operation: str
) -> None:
    run = External(base=True)
    app, profile = (selected if operation == "prepare" else prepared)(tmp_path, run)
    jobs = commands(app)
    review = preview(app, Request(operation, profile.id))
    attempt = Submission(review)
    before = run.effects.copy()

    receipt = jobs.submit((review.store, operation, profile.id), attempt, session_build=True)

    assert isinstance(receipt, Receipt)
    assert not jobs.requires_session(review)
    assert detached == [(receipt.job_id, 1)]
    queued = jobs.receipt_job(receipt)
    assert isinstance(queued, Job)
    assert not worker_access_refused(queued)
    denied = refused_worker(app)
    with pytest.raises(Problem) as session:
        denied.check_docker_job_access(queued)
    assert session.value.reason == Reason.INTERACTIVE
    assert jobs.receipt_job(receipt) == queued
    with pytest.raises(Problem) as worker:
        denied.run_worker(queued.id, queued.revision)
    assert worker.value.reason == Reason.INTERACTIVE
    refused = jobs.receipt_job(receipt)
    assert isinstance(refused, Job)
    assert worker_access_refused(refused)
    assert refused == replace(queued, progress=refused.progress)
    assert run.effects == before
    finished = app.run_docker_job_here(refused)
    assert finished.state == JobState.SUCCEEDED
    assert not worker_access_refused(finished)
    assert detached == [(receipt.job_id, 1)]


@pytest.mark.parametrize("operation", ["prepare", "instances.start"])
def test_run_docker_job_here_refuses_changed_profile_after_cached_admission(
    tmp_path: Path, detached: list[tuple[str, int]], operation: str
) -> None:
    run = CachedDocker(base=True)
    app, profile = (selected if operation == "prepare" else prepared)(tmp_path, run)
    jobs = commands(app)
    review = preview(app, Request(operation, profile.id))
    attempt = Submission(review)
    receipt = jobs.submit((review.store, operation, profile.id), attempt, session_build=True)
    assert isinstance(receipt, Receipt)
    queued = jobs.receipt_job(receipt)
    assert isinstance(queued, Job)
    before = run.effects.copy()
    app.profiles().edit(profile.id, profile.revision, replace(profile.draft, served_id="other"))

    with pytest.raises(Problem) as changed:
        app.run_docker_job_here(queued)

    assert changed.value.reason == Reason.CHANGED
    assert jobs.check_submission(attempt) == receipt
    assert jobs.receipt_job(receipt) == queued
    assert run.effects == before
    assert detached == []
