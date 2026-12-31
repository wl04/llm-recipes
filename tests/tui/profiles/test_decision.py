from dataclasses import replace
from pathlib import Path

import pytest

from llm_recipes.application.contracts import JobState, Request, Snapshot, Workspace
from llm_recipes.application.instances import START, STOP
from llm_recipes.application.jobs.operations import Controls
from llm_recipes.application.runtimes.capacity import Capacity
from llm_recipes.application.runtimes.download import Download
from llm_recipes.application.runtimes.requirements import BuildPreview
from llm_recipes.bootstrap import Launcher
from llm_recipes.domain.contracts import Reason, Review
from llm_recipes.tui.workspaces.jobs.commands import JobCommands
from llm_recipes.tui.workspaces.profiles.decision import Decision, inspect_profile
from tests.instances.external import External
from tests.instances.test_lifecycle import prepared, start
from tests.instances.test_prepare import selected
from tests.instances.test_runtime import approve, preview

pytestmark = pytest.mark.integration


def commands(app: Launcher) -> JobCommands:
    return JobCommands(
        app.operations(spawn=lambda *_: pytest.fail("Unexpected submission")),
        launches=(app, app.instances()),
        profiles=app.editor(),
    )


def inspect(app: Launcher) -> Decision:
    snapshot = app.observe(Workspace.PROFILES)
    return inspect_profile(commands(app), app.runtimes(), snapshot, snapshot.rows[0])


def test_inspect_profile_returns_reviewed_build_requirements_without_admission(
    tmp_path: Path,
) -> None:
    run = External()
    app, profile = selected(tmp_path, run)
    snapshot = app.observe(Workspace.PROFILES)
    jobs = app.jobs.recent()
    capacity = Capacity(docker=1000, layout="docker")
    download = Download(400, 300)

    def observe_build(review: Review, platform: str) -> BuildPreview:
        assert platform == "linux/amd64"
        assert review.operation == "prepare"
        assert review.target == profile.id
        return BuildPreview(review, capacity, download)

    runtimes = replace(app.runtimes(), observe_build=observe_build)
    result = inspect_profile(commands(app), runtimes, snapshot, snapshot.rows[0])

    assert result.prepare
    assert result == Decision(prepare=result.prepare)
    assert result.prepare.capacity == capacity
    assert result.prepare.download == download
    assert result.prepare.review.steps
    assert app.jobs.recent() == jobs
    assert not run.effects


def test_inspect_profile_offers_start_only_after_fresh_no_work_review(tmp_path: Path) -> None:
    app, profile = prepared(tmp_path, External())

    result = inspect(app)

    assert result.start
    assert result == Decision(start=result.start)
    assert result.start.review.operation == START
    assert result.start.review.target == profile.id
    assert result.start.profile == app.observe(Workspace.PROFILES).rows[0]


@pytest.mark.parametrize("operation", ["prepare", START])
def test_inspect_profile_returns_outstanding_job_without_another_preview(
    tmp_path: Path, operation: str
) -> None:
    app, profile = (prepared if operation == START else selected)(tmp_path, External())
    job = approve(app, preview(app, Request(operation, profile.id)), "pending")

    result = inspect(app)

    assert result.job == app.jobs.inspect_job(job)
    assert bool(result.progress) == (operation == START)
    assert result == Decision(job=result.job, progress=result.progress)


@pytest.mark.parametrize("edited", [False, True])
def test_inspect_profile_keeps_original_uncertain_start_across_refresh(
    tmp_path: Path, edited: bool
) -> None:
    run = External()
    app, profile = prepared(tmp_path, run)
    run.lost = "start"
    job = approve(app, preview(app, Request(START, profile.id)), "start")
    pending = app.run_worker(job, 1)
    assert pending.state == JobState.UNCERTAIN
    if edited:
        app.profiles().edit(profile.id, 1, replace(profile.draft, name="Edited"))

    result = inspect(app)

    assert result.progress
    assert result.progress.job == pending
    assert result == Decision(job=pending, progress=result.progress)
    assert dict(result.progress.job.review.facts)["profile_revision"] == 1


def test_inspect_profile_recovers_exact_ready_launch_after_reopening(tmp_path: Path) -> None:
    app, profile = prepared(tmp_path, External())
    job = approve(app, preview(app, Request(START, profile.id)), "start")
    success = app.run_worker(job, 1)
    assert success.state == JobState.SUCCEEDED

    result = inspect(app)

    assert result.progress
    assert result.progress.launch
    assert result.progress.state == "Ready"
    assert result == Decision(job=success, progress=result.progress)
    assert result.progress.launch.key.key == app.observe(Workspace.INSTANCES).rows[0].key
    row = app.observe(Workspace.PROFILES).rows[0]
    assert dict(row.details)["start_job"] == job
    assert row.actions == ("prepare", "start")


def test_inspect_profile_recovers_live_instance_after_job_history_clears(tmp_path: Path) -> None:
    app, profile = prepared(tmp_path, External())
    key = start(app, profile)

    result = inspect(app)

    assert result.live
    assert result.live.key == key.key
    assert result.live.state == "Ready"
    assert result == Decision(live=result.live)


def test_inspect_profile_offers_fresh_start_after_confirmed_exact_stop(tmp_path: Path) -> None:
    app, profile = prepared(tmp_path, External())
    job = approve(app, preview(app, Request(START, profile.id)), "start")
    assert app.run_worker(job, 1).state == JobState.SUCCEEDED
    instance = app.observe(Workspace.INSTANCES).rows[0]
    stop = approve(app, preview(app, Request(STOP, instance.key)), "stop")
    assert app.run_worker(stop, 1).state == JobState.SUCCEEDED

    result = inspect(app)

    assert result.start
    assert result == Decision(start=result.start)


def test_inspect_profile_rejects_changed_profile_before_returning_preview(tmp_path: Path) -> None:
    app, profile = selected(tmp_path, External())
    snapshot = app.observe(Workspace.PROFILES)
    app.profiles().edit(profile.id, 1, replace(profile.draft, name="Edited"))

    result = inspect_profile(commands(app), app.runtimes(), snapshot, snapshot.rows[0])

    assert result.problem
    assert result.problem.reason == Reason.CHANGED
    assert result == Decision(problem=result.problem)


def test_inspect_profile_keeps_blocked_preparation_without_steps(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    app, profile = prepared(tmp_path, External())
    review = preview(app, Request("prepare", profile.id))
    assert not review.steps
    blocked = replace(review, blockers=("Missing local prerequisite",))

    def refuse(_controls: Controls, request: Request, _snapshot: Snapshot) -> Review:
        assert request.operation == "prepare"
        return blocked

    monkeypatch.setattr(Controls, "preview", refuse)

    result = inspect(app)

    assert result == Decision(prepare=BuildPreview(blocked))


def test_inspect_profile_keeps_failed_start_as_context_for_fresh_review(tmp_path: Path) -> None:
    run = External()
    app, profile = prepared(tmp_path, run)
    run.lost = "create"
    key = approve(app, preview(app, Request(START, profile.id)), "lost")
    pending = app.run_worker(key, 1)
    failed = app.operations().reconcile(key, pending.revision)
    assert failed.state == JobState.FAILED
    effects = list(run.effects)

    result = inspect(app)

    assert result.start
    assert result == Decision(start=result.start, job=failed)
    assert run.effects == effects


def test_inspect_profile_does_not_resurrect_failure_after_later_launch_and_stop(
    tmp_path: Path,
) -> None:
    run = External()
    app, profile = prepared(tmp_path, run)
    run.lost = "create"
    key = approve(app, preview(app, Request(START, profile.id)), "lost")
    pending = app.run_worker(key, 1)
    assert app.operations().reconcile(key, pending.revision).state == JobState.FAILED
    run.lost = ""
    job = approve(app, preview(app, Request(START, profile.id)), "start")
    assert app.run_worker(job, 1).state == JobState.SUCCEEDED
    instance = app.observe(Workspace.INSTANCES).rows[0]
    stop = approve(app, preview(app, Request(STOP, instance.key)), "stop")
    assert app.run_worker(stop, 1).state == JobState.SUCCEEDED

    result = inspect(app)

    assert result.start
    assert result == Decision(start=result.start)


def test_inspect_profile_keeps_unconfirmed_success_when_instance_disappears(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    app, profile = prepared(tmp_path, External())
    job = approve(app, preview(app, Request(START, profile.id)), "start")
    success = app.run_worker(job, 1)
    snapshot = app.observe(Workspace.PROFILES)
    missing = replace(app.observe(Workspace.INSTANCES), rows=())
    monkeypatch.setattr(Launcher, "observe", lambda *_: missing)

    result = inspect_profile(commands(app), app.runtimes(), snapshot, snapshot.rows[0])

    assert result.progress
    assert result.progress.state == "Unconfirmed"
    assert result == Decision(job=success, progress=result.progress)


@pytest.mark.parametrize(
    "fault", ["stale", "unavailable", "replaced", "advertisement", "missing_revision"]
)
def test_inspect_profile_rejects_inconclusive_live_evidence_after_history_clears(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, fault: str
) -> None:
    app, profile = prepared(tmp_path, External())
    start(app, profile)
    snapshot = app.observe(Workspace.PROFILES)
    instances = app.observe(Workspace.INSTANCES)
    row = instances.rows[0]
    match fault:
        case "stale":
            instances = replace(instances, fresh=False)
        case "unavailable":
            instances = replace(instances, rows=(), problem=Reason.UNAVAILABLE)
        case "replaced":
            instances = replace(instances, rows=(replace(row, key="other"),))
        case "missing_revision":
            details = tuple(pair for pair in row.details if pair[0] != "profile_revision")
            instances = replace(instances, rows=(replace(row, details=details),))
        case "advertisement":
            instances = replace(instances, rows=(replace(row, actions=()),))
    monkeypatch.setattr(Launcher, "observe", lambda *_: instances)

    result = inspect_profile(commands(app), app.runtimes(), snapshot, snapshot.rows[0])

    assert result.problem
    assert result.problem.reason == (
        Reason.UNAVAILABLE if fault == "unavailable" else Reason.CHANGED
    )
    assert result == Decision(problem=result.problem)
