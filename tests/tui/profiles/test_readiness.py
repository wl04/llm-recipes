import asyncio
import re
from dataclasses import replace
from pathlib import Path
from threading import Event

import pytest

from llm_recipes.application.contracts import JobState, Receipt, Request, Workspace
from llm_recipes.application.jobs.operations import Controls
from llm_recipes.domain.contracts import Problem, Reason, Review
from llm_recipes.infrastructure.processes import Result
from llm_recipes.tui.app import LauncherApp
from llm_recipes.tui.observations.reads import active_inventory
from tests.instances.external import External
from tests.instances.test_prepare import selected
from tests.instances.test_runtime import approve, preview
from tests.preparation.fixtures import Engine
from tests.tui.instances.test_managed import settle
from tests.tui.profiles.test_editor import ui
from tests.tui.profiles.test_editor_frames import capture_frame, mounted_editor
from tests.tui.shell.test_shell import PRINCIPAL, rendered
from tests.tui.waits import wait_for_profile, wait_until


@pytest.mark.parametrize("operations_only", [True, False])
@pytest.mark.parametrize("changed_before_open", [True, False])
def test_prepare_refuses_a_different_saved_revision_from_the_selected_profile(
    tmp_path: Path, changed_before_open: bool, operations_only: bool
) -> None:
    backend, profile = selected(tmp_path, External())
    app = (
        LauncherApp(backend, operations=backend.operations(spawn=lambda *_: None))
        if operations_only
        else ui(backend)
    )

    async def exercise() -> None:
        async with app.run_test(size=(80, 24)) as pilot:
            await settle(pilot)
            if not changed_before_open:
                await pilot.press("p")
                await settle(pilot)
                assert app.screen.query_one("#review-prepare").display

            backend.profiles().edit(profile.id, 1, replace(profile.draft, port=5191))
            if changed_before_open:
                await pilot.press("p")
            else:
                assert await pilot.click("#review-prepare")
            await settle(pilot)

            assert "revision changed" in rendered(app)
            assert not app.screen.query_one("#review-prepare").display
            assert not app.screen.query_one("#review-changes").display

    asyncio.run(exercise())
    assert not any(j.review.operation == "prepare" for j in backend.jobs.recent())


@pytest.mark.integration
def test_profile_refresh_tracks_active_preparation_only_for_this_revision(tmp_path: Path) -> None:
    backend, profile = selected(tmp_path, External())
    job = approve(backend, preview(backend, Request("prepare", profile.id)), "prepare")

    snapshot = backend.observe(Workspace.PROFILES)

    assert active_inventory(snapshot)
    assert "queued" in snapshot.rows[0].state
    assert "start" not in snapshot.rows[0].actions
    assert "prepare" not in snapshot.rows[0].actions
    backend.profiles().edit(profile.id, 1, replace(profile.draft, name="Another revision"))
    assert not active_inventory(backend.observe(Workspace.PROFILES))
    backend.jobs.cancel(job, 1)
    assert backend.jobs.inspect_job(job).state == JobState.CANCELLED


def test_prepare_completion_restores_start_without_a_second_admission(tmp_path: Path) -> None:
    backend, profile = selected(tmp_path, External())
    job = approve(backend, preview(backend, Request("prepare", profile.id)), "prepare")
    app = ui(backend)

    async def exercise() -> None:
        async with asyncio.timeout(10), app.run_test(size=(80, 24)) as pilot:
            await settle(pilot)
            assert not app.screen.query_one("#shell-start").display
            assert not app.screen.query_one("#shell-prepare").display
            assert await pilot.click("#shell-preparation")
            await settle(pilot)
            assert app.screen.id == "job"
            assert job in rendered(app)
            await pilot.press("escape")
            await settle(pilot)

            assert backend.run_worker(job, 1).state == JobState.SUCCEEDED
            while not app.screen.query_one("#shell-start").display:
                await pilot.pause()

            assert app.table.selected
            assert app.table.selected.key == profile.id
            assert "Prepared" in app.table.selected.state
            assert len(app.screen_stack) == 1

    asyncio.run(exercise())
    assert len([j for j in backend.jobs.recent() if j.review.operation == "prepare"]) == 1


@pytest.mark.integration
def test_profile_requires_full_preparation_after_successful_image_only_retry(
    tmp_path: Path,
) -> None:
    backend, profile = selected(tmp_path, External())
    engine = Engine(fail="image")
    worker = replace(backend, preparation=engine)
    review = preview(worker, Request("prepare", profile.id))
    failure = worker.run_worker(approve(worker, review, "prepare"), 1)
    assert failure.state == JobState.FAILED
    engine.fail = ""
    retry = worker.operations().retry_failed(failure.id, failure.revision)

    result = worker.run_worker(approve(worker, retry, "retry"), 1)
    (row,) = backend.observe(Workspace.PROFILES).rows

    assert result.state == JobState.SUCCEEDED
    assert [step.target for step in result.review.steps] == ["image"]
    assert "packed" not in engine.outputs
    assert row.key == profile.id
    assert "Prepared" not in row.state
    assert "Retry succeeded" in row.state
    assert "Check preparation" in row.state
    assert "prepare" in row.actions


@pytest.mark.parametrize("size", PRINCIPAL)
def test_prepare_shows_exact_target_and_all_effects_before_approval(
    tmp_path: Path, size: tuple[int, int]
) -> None:
    run = External(base=False)
    backend, profile = selected(tmp_path, run)
    app = ui(backend)

    async def exercise() -> None:
        async with app.run_test(size=size) as pilot:
            await settle(pilot)
            await pilot.press("p")
            await settle(pilot)

            decision = " ".join(rendered(app).split())
            for label in (
                "Approve preparation",
                profile.id,
                "Cost and access",
                "Disk peak",
                "Docker",
                "Download base",
                "Build image",
                "Convert model",
                "No service will start",
            ):
                assert label in decision
            assert re.search(
                rf"\b(?:r|revision[: ]+){profile.revision}(?!\d)", decision, re.IGNORECASE
            )
            assert app.focused is app.screen.query_one("#review-back")

    asyncio.run(exercise())
    assert not run.effects
    assert not any(job.review.operation == "prepare" for job in backend.jobs.recent())


@pytest.mark.parametrize("size", PRINCIPAL)
@pytest.mark.parametrize("close_key", ["s", "escape"])
def test_prepare_details_withholds_approval_and_returns_focus_to_back(
    tmp_path: Path, size: tuple[int, int], close_key: str
) -> None:
    run = External(base=False)
    backend, profile = selected(tmp_path, run)
    review = preview(backend, Request("prepare", profile.id))
    app = ui(backend)

    async def exercise() -> None:
        async with app.run_test(size=size) as pilot:
            await settle(pilot)
            await pilot.press("p")
            await settle(pilot)
            await pilot.press("tab")
            assert app.focused is app.screen.query_one("#review-prepare")

            await pilot.press("s")
            await settle(pilot)
            details = rendered(app)
            await pilot.press("end")
            await settle(pilot)
            evidence = rendered(app)
            await pilot.press(close_key)
            await settle(pilot)

            assert "Approve preparation" not in details
            assert review.digest in evidence
            assert "Approve preparation" in rendered(app)
            assert app.focused is app.screen.query_one("#review-back")

    asyncio.run(exercise())
    assert not run.effects
    assert not any(job.review.operation == "prepare" for job in backend.jobs.recent())


@pytest.mark.parametrize("size", PRINCIPAL)
@pytest.mark.parametrize("outcome", [JobState.SUCCEEDED, JobState.CANCELLED])
def test_prepare_progress_matches_the_receipted_job_during_and_after_execution(
    tmp_path: Path, size: tuple[int, int], outcome: JobState
) -> None:
    pulling = Event()
    release_pull = Event()

    class HeldPull(External):
        def __call__(self, argv: tuple[str, ...], *, foreground: bool = False) -> Result:
            if argv[5:7] == ("image", "pull"):
                pulling.set()
                assert release_pull.wait(20)
            return super().__call__(argv, foreground=foreground)

    run = HeldPull(base=False)
    backend, profile = selected(tmp_path, run)
    app = ui(backend)

    async def exercise() -> None:
        async with app.run_test(size=size) as pilot:
            await settle(pilot)
            await pilot.press("p")
            await settle(pilot)
            origin = app.screen
            assert await pilot.click("#review-prepare")
            await wait_until(pilot, lambda: "View job" in rendered(app), "Prepare receipt")
            (job,) = [job for job in backend.jobs.recent() if job.review.operation == "prepare"]
            assert job.state == JobState.QUEUED
            queued = " ".join(rendered(app).split())
            assert f"Prepare {profile.id} / r{profile.revision}" in queued
            assert job.id in queued
            assert "Queued" in queued
            assert "0 of 3 steps complete" in queued
            assert app.focused is origin.query_one("#review-back")
            await pilot.press("tab")
            origin_focus = origin.query_one("#review-job")
            assert app.focused is origin_focus
            assert await pilot.click("#review-job")
            await wait_until(
                pilot, lambda: app.screen.id == "job" and job.id in rendered(app), "queued Job"
            )
            await pilot.pause()
            queued_job = " ".join(rendered(app).split())
            assert profile.id in queued_job
            assert "Queued / waiting for a worker" in queued_job
            assert "0 of 3 steps complete" in queued_job
            assert app.focused is not None
            assert app.focused.display
            assert app.focused.visible
            assert app.focused.region.height > 0
            assert "Back" in queued_job
            await pilot.press("escape")
            await wait_until(pilot, lambda: app.screen is origin, "queued Prepare origin")
            assert app.focused is origin_focus
            assert not run.effects

            worker = asyncio.create_task(
                asyncio.to_thread(backend.run_worker, job.id, job.revision)
            )
            try:
                await wait_until(
                    pilot, lambda: pulling.is_set() and "Running" in rendered(app), "Prepare pull"
                )
                origin_running = rendered(app)
                await pilot.press("j")
                await wait_until(
                    pilot,
                    lambda: app.screen is not origin and job.id in rendered(app),
                    "the exact Prepare job",
                )
                job_focus = app.focused
                assert job_focus is not None
                assert job_focus.display
                assert job_focus.visible
                assert job_focus.region.height > 0
                job_running = rendered(app)
                if outcome == JobState.CANCELLED:
                    active = backend.jobs.inspect_job(job.id)
                    requested = backend.jobs.cancel(active.id, active.revision)
                    assert requested.state == JobState.CANCELLING
                    await wait_until(
                        pilot,
                        lambda: "stop not yet confirmed" in " ".join(rendered(app).split()),
                        "recorded cancellation request",
                    )
                    assert app.focused is job_focus
            finally:
                release_pull.set()
                finished = await worker

            if outcome == JobState.CANCELLED:
                assert finished.state == JobState.UNCERTAIN
                finished = backend.operations().reconcile(job.id, finished.revision)
            assert finished.state == outcome, finished.progress
            status = outcome.value.capitalize()
            await wait_until(pilot, lambda: status in rendered(app), "Job outcome")
            assert app.focused is job_focus
            job_done = " ".join(rendered(app).split())
            await pilot.press("escape")
            await wait_until(
                pilot,
                lambda: app.screen is origin and status in rendered(app),
                "Prepare outcome",
            )
            origin_done = " ".join(rendered(app).split())
            assert app.focused is origin_focus

            for text in (origin_running, job_running):
                assert "Transfer size unknown" in text
            completed = 0 if outcome == JobState.CANCELLED else 3
            for text in (job_done, origin_done):
                assert job.id in text
                assert f"{completed} of 3 steps complete" in text
            if outcome == JobState.CANCELLED:
                for text in (job_done, origin_done):
                    assert "completed effects remain" in text
                    assert "Download base Cancelled" in text
                assert [step.state for step in finished.progress] == [
                    "cancelled",
                    "unstarted",
                    "unstarted",
                ]
                assert finished.progress[0].outputs
                assert run.base
                assert run.effects == ["pull"]

    asyncio.run(exercise())


@pytest.mark.parametrize("size", PRINCIPAL)
def test_prepare_recovers_the_original_job_after_lost_acknowledgment(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, size: tuple[int, int]
) -> None:
    run = External(base=False)
    backend, first = selected(tmp_path, run)
    backend.profiles().create(replace(first.draft, name="Other", port=5201))
    existing = {job.id for job in backend.jobs.recent()}
    app = ui(backend)
    approvals: list[str] = []
    receipts: list[Receipt] = []
    admit = Controls.approve

    def lose_response(self: Controls, review: Review, submission_id: str) -> Receipt | Review:
        approvals.append(submission_id)
        receipt = admit(self, review, submission_id)
        assert isinstance(receipt, Receipt)
        receipts.append(receipt)
        raise Problem(Reason.UNCERTAIN, "Response lost")

    monkeypatch.setattr(Controls, "approve", lose_response)

    async def exercise() -> None:
        async with app.run_test(size=size) as pilot:
            await settle(pilot)
            await pilot.press("down")
            assert app.table.selected
            profile = backend.profiles().get(app.table.selected.key)
            await pilot.press("p")
            await settle(pilot)
            origin = app.screen
            await pilot.click("#review-prepare", times=2)
            await settle(pilot)
            (receipt,) = receipts
            assert receipt.submission_id in rendered(app)

            await pilot.resize_terminal(79, 23)
            await pilot.press("enter")
            await pilot.resize_terminal(*size)
            await settle(pilot)
            unknown = rendered(app)
            assert receipt.submission_id in unknown
            assert "Check submission" in unknown
            assert "Approve preparation" not in unknown
            assert not run.effects
            app.save_screenshot("interrupted.svg", path=str(tmp_path))

            await pilot.press("k")
            await wait_until(pilot, lambda: "View job" in rendered(app), "original receipt")
            assert receipt.job_id in rendered(app)
            assert await pilot.click("#review-job")
            await wait_until(
                pilot,
                lambda: app.screen.id == "job" and receipt.job_id in rendered(app),
                "admitted Job",
            )
            assert profile.id in rendered(app)
            assert backend.run_worker(receipt.job_id, 1).state == JobState.SUCCEEDED
            await wait_until(pilot, lambda: "Succeeded" in rendered(app), "finished Job")
            await pilot.press("escape")
            await wait_until(
                pilot,
                lambda: app.screen is origin and "Succeeded" in rendered(app),
                "Prepare result",
            )
            assert app.focused is origin.query_one("#review-job")
            await pilot.press("escape")
            await wait_for_profile(pilot, app, profile.id, profile.revision)
            assert app.focused is app.table
            assert app.table.selected
            assert "Prepared" in app.table.selected.state
            assert "Ready" not in rendered(app)

    asyncio.run(exercise())
    (receipt,) = receipts
    assert approvals == [receipt.submission_id]
    (job,) = [job for job in backend.jobs.recent() if job.id not in existing]
    assert job.id == receipt.job_id
    assert job.review.operation == "prepare"
    assert run.effects == ["pull", "build", "create", "start"]
    (writer,) = run.processes.values()
    assert writer.args[-2:] == ("pack", "bf16")
    assert writer.status == "exited"


@pytest.mark.parametrize("size", PRINCIPAL)
def test_prepare_reuses_verified_outputs_after_a_partial_failure(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, size: tuple[int, int]
) -> None:
    run = External()
    backend, profile = selected(tmp_path, run)
    engine = Engine(fail="image")
    backend = replace(backend, preparation=engine)
    app = mounted_editor(backend, monkeypatch, "dark")

    async def exercise() -> None:
        async with app.run_test(size=size) as pilot:
            await settle(pilot)
            await pilot.press("p")
            await settle(pilot)
            assert await pilot.click("#review-prepare")
            await wait_until(pilot, lambda: "View job" in rendered(app), "Prepare receipt")
            (job,) = [job for job in backend.jobs.recent() if job.review.operation == "prepare"]
            failure = backend.run_worker(job.id, job.revision)
            assert failure.state == JobState.FAILED
            assert [step.state for step in failure.progress] == ["succeeded", "failed", "unstarted"]
            await wait_until(pilot, lambda: "Failed" in rendered(app), "partial failure")
            failed = capture_frame(app, tmp_path, "dark", "P06A", "Back", "Failed")
            assert "Download asset Done" in failed
            assert "Build image Failed" in failed
            assert "Convert asset Pending" in failed
            await pilot.press("escape")
            await wait_for_profile(pilot, app, profile.id, profile.revision)
            assert app.table.selected
            assert "Prepared" not in app.table.selected.state

            engine.fail = ""
            await pilot.press("p")
            await settle(pilot)
            decision = " ".join(rendered(app).split())
            assert "Download asset" not in decision
            assert "Build image" in decision
            assert "Convert asset" in decision
            assert await pilot.click("#review-prepare")
            await wait_until(pilot, lambda: "View job" in rendered(app), "fresh Prepare receipt")
            (fresh,) = [
                job
                for job in backend.jobs.recent()
                if job.review.operation == "prepare" and job.id != failure.id
            ]
            assert fresh.id in rendered(app)
            assert [step.target for step in fresh.review.steps] == ["image", "packed"]
            result = backend.run_worker(fresh.id, fresh.revision)
            assert result.state == JobState.SUCCEEDED
            await wait_until(pilot, lambda: "Succeeded" in rendered(app), "completed preparation")

    asyncio.run(exercise())
    assert [work.step.target for work in engine.attempts] == [
        "projector",
        "image",
        "image",
        "packed",
    ]
    assert not run.effects
