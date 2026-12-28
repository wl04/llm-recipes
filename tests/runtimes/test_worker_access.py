from collections.abc import Callable
from dataclasses import replace
from pathlib import Path

import pytest

from llm_recipes.application import jobs
from llm_recipes.application.contracts import Job, JobState, Progress, Request
from llm_recipes.bootstrap import Launcher, launcher
from llm_recipes.domain.contracts import Problem, Reason
from llm_recipes.infrastructure.processes import Result
from tests.instances.external import External
from tests.instances.test_runtime import approve, preview


def queued_build(tmp_path: Path) -> tuple[Launcher, Job]:
    app = launcher(None, False, authority=tmp_path / "authority", run=External(base=True))
    store = app.store.initialize()
    family = next(iter(app.materials(store).runtime_families()))
    (release,) = app.runtimes().family(family).releases
    review = preview(app, Request("runtimes.build", release.id))
    key = approve(app, review, "build")
    return app, app.jobs.inspect_job(key)


def refused_worker(app: Launcher, on_probe: Callable[[], None] | None = None) -> Launcher:
    def denied(argv: tuple[str, ...], *, foreground: bool = False) -> Result:
        assert not foreground
        if argv[0] == "/usr/bin/docker":
            return Result(1, err="permission denied")
        if argv == ("/usr/bin/sudo", "-V"):
            return Result(0, "Sudo version 1.9.17p2")
        assert argv[:4] == ("/usr/bin/sudo", "-n", "-N", "--")
        if on_probe:
            on_probe()
        return Result(1, err="sudo: a password is required")

    return replace(app, docker=replace(app.docker, run=denied, long_run=denied))


def test_run_worker_records_only_access_evidence_when_detached_docker_requires_authentication(
    tmp_path: Path,
) -> None:
    app, queued = queued_build(tmp_path)
    detached = refused_worker(app)

    with pytest.raises(Problem) as refused:
        detached.run_worker(queued.id, queued.revision)

    assert refused.value.reason == Reason.INTERACTIVE
    current = app.operations().inspect_job(queued.id)
    observed = Progress("unstarted", "Worker requires Docker authentication")
    assert current == replace(queued, progress=(observed, *queued.progress[1:]))
    assert not jobs.worker_access_refused(queued)
    assert jobs.worker_access_refused(current)
    assert app.jobs.claim(current.id, current.revision, "session", current.review.digest)
    running = app.jobs.inspect_job(current.id)
    assert running.state == JobState.RUNNING
    assert running.progress == queued.progress
    assert not jobs.worker_access_refused(running)


def test_check_docker_job_access_leaves_delayed_job_unmarked_when_session_requires_authentication(
    tmp_path: Path,
) -> None:
    app, queued = queued_build(tmp_path)
    session = refused_worker(app)

    with pytest.raises(Problem) as refused:
        session.check_docker_job_access(queued)

    assert refused.value.reason == Reason.INTERACTIVE
    assert app.jobs.inspect_job(queued.id) == queued
    assert not jobs.worker_access_refused(queued)


def test_run_worker_returns_unmarked_winner_when_claim_races_access_refusal(tmp_path: Path) -> None:
    app, queued = queued_build(tmp_path)

    def claim() -> None:
        assert app.jobs.claim(queued.id, queued.revision, "winner", queued.review.digest)

    detached = refused_worker(app, claim)

    winner = detached.run_worker(queued.id, queued.revision)

    assert winner.state == JobState.RUNNING
    assert winner.progress == queued.progress
    assert winner == app.jobs.inspect_job(queued.id)
    assert not jobs.worker_access_refused(winner)
