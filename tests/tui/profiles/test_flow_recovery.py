"""Recovery checks on the mounted Profiles workspace."""

import asyncio
from pathlib import Path

import pytest

from llm_recipes.application.contracts import Job, JobState, Receipt, Request, Workspace
from llm_recipes.application.instances import START
from llm_recipes.bootstrap import Launcher
from llm_recipes.domain.contracts import Problem, Reason, Review
from llm_recipes.tui.app import LauncherApp
from llm_recipes.tui.reviews.submission import Submission
from tests.instances.test_lifecycle import prepared
from tests.instances.test_prepare import selected
from tests.instances.test_runtime import preview
from tests.tui.instances.test_managed import settle
from tests.tui.navigation import select_workspace
from tests.tui.runtimes.test_build_admission import CachedDocker
from tests.tui.shell.test_shell import rendered
from tests.tui.waits import wait_until


def profile_app(backend: Launcher, launches: list[Job]) -> LauncherApp:
    def record_launch(job: Job) -> Job:
        launches.append(job)
        return job

    return LauncherApp(
        backend,
        operations=backend.operations(spawn=lambda *_: pytest.fail("Unexpected detached worker")),
        profiles=backend.editor(),
        runtimes=backend.runtimes(),
        instances=backend.instances(),
        recovery=backend.job_recovery(),
        run_here=record_launch,
        admit_session_build=backend.admit_session_build,
    )


def test_check_submission_keeps_start_queued_when_cached_admission_reply_is_lost(
    tmp_path: Path,
) -> None:
    backend, _ = prepared(tmp_path, CachedDocker(base=True))
    launches: list[Job] = []
    app = profile_app(backend, launches)
    receipts: list[Receipt] = []

    def lose_response(review: Review, submission_id: str) -> Receipt:
        receipt = backend.admit_session_build(review, submission_id)
        assert isinstance(receipt, Receipt)
        receipts.append(receipt)
        raise OSError("Response lost")

    assert app.commands
    app.commands.admit_session_build = lose_response

    async def exercise() -> None:
        async with app.run_test(size=(120, 30)) as pilot:
            await wait_until(pilot, lambda: "Enter Start" in rendered(app), "Start")
            await pilot.press("enter")
            await wait_until(pilot, lambda: "Check submission" in rendered(app), "lost reply")
            (receipt,) = receipts

            await pilot.press("enter")
            await wait_until(pilot, lambda: "Queued" in rendered(app), "recovered Start")
            await settle(pilot)
            assert launches == []
            assert receipt.job_id in rendered(app)
            await select_workspace(pilot, app, Workspace.JOBS)
            await select_workspace(pilot, app, Workspace.PROFILES)
            await wait_until(pilot, lambda: "Queued" in rendered(app), "original Start")
            await settle(pilot)
            assert launches == []
            assert backend.operations().inspect_job(receipt.job_id).state == JobState.QUEUED

    asyncio.run(exercise())


@pytest.mark.parametrize("operation", [START, "prepare"])
def test_submit_launches_original_job_once_when_cached_admission_succeeds(
    tmp_path: Path, operation: str
) -> None:
    backend, profile = (prepared if operation == START else selected)(
        tmp_path, CachedDocker(base=True)
    )
    launches: list[Job] = []
    app = profile_app(backend, launches)
    label = "Enter Start" if operation == START else "Enter Prepare"

    async def exercise() -> None:
        async with app.run_test(size=(120, 30)) as pilot:
            await wait_until(pilot, lambda: label in rendered(app), label)
            assert not launches

            await pilot.press("enter")
            await wait_until(pilot, lambda: "Queued" in rendered(app), "queued job")
            await pilot.press("r")
            await settle(pilot)

            (job,) = launches
            assert job.review.operation == operation
            assert job.review.target == profile.id
            assert backend.operations().inspect_job(job.id) == job

    asyncio.run(exercise())


def test_submit_preserves_admission_without_launch_when_receipt_job_cannot_be_verified(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    backend, _ = prepared(tmp_path, CachedDocker(base=True))
    launches: list[Job] = []
    app = profile_app(backend, launches)
    receipts: list[Receipt] = []

    def unavailable(receipt: Receipt) -> Job:
        receipts.append(receipt)
        raise Problem(Reason.UNAVAILABLE, "Job unavailable")

    assert app.commands
    monkeypatch.setattr(app.commands, "receipt_job", unavailable)

    async def exercise() -> None:
        async with app.run_test(size=(120, 30)) as pilot:
            await wait_until(pilot, lambda: "Enter Start" in rendered(app), "Start")
            await pilot.press("enter")
            await settle(pilot)

            (receipt,) = receipts
            assert "Check submission" not in rendered(app)
            await wait_until(pilot, lambda: "Queued" in rendered(app), "admitted Start")
            assert receipt.job_id in rendered(app)
            assert not launches

    asyncio.run(exercise())


def test_offer_shows_original_receipt_when_jobs_acknowledges_cleared_history(
    tmp_path: Path,
) -> None:
    backend, profile = prepared(tmp_path, CachedDocker(base=True))
    launches: list[Job] = []
    app = profile_app(backend, launches)
    assert app.commands
    review = preview(backend, Request(START, profile.id))
    attempt = Submission(review)
    receipt = app.commands.submit((review.store, START, profile.id), attempt, session_build=True)
    assert isinstance(receipt, Receipt)
    assert attempt.durable
    terminal = backend.jobs.cancel(receipt.job_id, 1)
    backend.jobs.clear(terminal.id, terminal.revision)
    cleared = app.commands.check_submission(attempt)
    assert cleared
    assert cleared.history_cleared
    backend.job_recovery().acknowledge(attempt.durable)
    app.commands.cleared[cleared.store, cleared.digest] = cleared

    async def exercise() -> None:
        async with app.run_test(size=(120, 30)) as pilot:
            await wait_until(
                pilot,
                lambda: "Checking profile readiness" not in rendered(app) and not app.first_read,
                "profile inspection",
            )
            await settle(pilot)

            screen = rendered(app)
            assert "Enter Start" not in screen
            assert "History cleared" in screen
            assert cleared.job_id in screen
            assert cleared.disposition in screen
            assert not launches

    asyncio.run(exercise())


def test_check_submission_reloads_profile_when_another_session_abandons_absent_attempt(
    tmp_path: Path,
) -> None:
    backend, _ = prepared(tmp_path, CachedDocker(base=True))
    launches: list[Job] = []
    app = profile_app(backend, launches)
    commands = app.commands
    assert commands

    def lose_request(review: Review, submission_id: str) -> Receipt:
        raise OSError("Request not sent")

    commands.admit_session_build = lose_request

    async def exercise() -> None:
        async with app.run_test(size=(120, 30)) as pilot:
            await wait_until(pilot, lambda: "Enter Start" in rendered(app), "Start")
            await pilot.press("enter")
            await wait_until(pilot, lambda: "Check submission" in rendered(app), "lost request")
            (attempt,) = commands.unanswered.values()
            assert attempt.durable
            backend.job_recovery().abandon_absent(attempt.durable)

            await pilot.press("enter")
            await settle(pilot)

            assert not commands.unanswered
            await wait_until(pilot, lambda: "Enter Start" in rendered(app), "fresh review")
            assert not launches
            assert backend.jobs.inspect_submission(attempt.id) is None

    asyncio.run(exercise())
