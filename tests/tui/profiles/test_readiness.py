import asyncio
from dataclasses import replace
from pathlib import Path
from threading import Event

import pytest
from textual.widgets import OptionList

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


@pytest.mark.parametrize("changed_before_open", [True, False])
def test_prepare_refuses_a_different_saved_revision_from_the_selected_profile(
    tmp_path: Path, changed_before_open: bool
) -> None:
    backend, profile = selected(tmp_path, External())
    app = LauncherApp(backend, operations=backend.operations(spawn=lambda *_: None))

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


def test_prepare_refuses_inline_approval_when_the_saved_revision_changes(tmp_path: Path) -> None:
    run = External()
    backend, profile = selected(tmp_path, run)
    app = ui(backend)
    jobs = backend.jobs.recent()

    async def exercise() -> None:
        async with app.run_test(size=(80, 24)) as pilot:
            await wait_until(pilot, lambda: "Enter Prepare" in rendered(app), "Prepare review")
            assert app.profile_flow
            original = app.profile_flow.attempt
            assert original
            changed = backend.profiles().edit(profile.id, 1, replace(profile.draft, port=5191))

            assert await pilot.click("#shell-prepare")
            await wait_for_profile(pilot, app, changed.id, changed.revision)
            await wait_until(pilot, lambda: "Enter Prepare" in rendered(app), "revised profile")
            assert f"r{changed.revision}" in rendered(app)
            assert app.profile_flow.attempt
            assert app.profile_flow.attempt.review.digest != original.review.digest

    asyncio.run(exercise())
    assert backend.jobs.recent() == jobs
    assert not run.effects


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
            await wait_until(pilot, lambda: "View job" in rendered(app), "queued preparation")
            assert await pilot.click("#shell-preparation")
            await settle(pilot)
            assert app.screen.id == "job"
            assert job in rendered(app)
            await pilot.press("escape")
            await settle(pilot)

            assert backend.run_worker(job, 1).state == JobState.SUCCEEDED
            await wait_until(pilot, lambda: "Enter Start" in rendered(app), "Start review")

            assert app.table.selected
            assert app.table.selected.key == profile.id
            assert "Prepared" in app.table.selected.state
            assert len(app.screen_stack) == 1

    asyncio.run(exercise())
    assert len([j for j in backend.jobs.recent() if j.review.operation == "prepare"]) == 1


@pytest.mark.parametrize("size", PRINCIPAL)
def test_prepare_cancels_only_the_confirmed_job_from_more(
    tmp_path: Path, size: tuple[int, int]
) -> None:
    run = External()
    backend, profile = selected(tmp_path, run)
    job = approve(backend, preview(backend, Request("prepare", profile.id)), "prepare")
    app = ui(backend)

    async def exercise() -> None:
        async with app.run_test(size=size) as pilot:
            for confirm in (False, True):
                await wait_until(pilot, lambda: "View job" in rendered(app), "queued preparation")
                await pilot.press("ctrl+o")
                assert "Cancel job" in rendered(app)
                menu = app.screen.query_one(OptionList)
                menu.highlighted = menu.get_option_index("shell.profile_cancel")
                await pilot.press("enter")
                await wait_until(pilot, lambda: app.screen.id == "cancel", "cancel decision")
                assert app.focused is app.screen.query_one("#cancel-back")
                assert backend.jobs.inspect_job(job).state == JobState.QUEUED
                if confirm:
                    assert await pilot.click("#cancel-confirm")
                else:
                    await pilot.press("enter")
            await wait_until(pilot, lambda: "Enter Prepare" in rendered(app), "cancelled job")
            assert app.table.has_focus

    asyncio.run(exercise())
    assert backend.jobs.inspect_job(job).state == JobState.CANCELLED
    assert not run.effects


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
            await wait_until(pilot, lambda: "Enter Prepare" in rendered(app), "Prepare review")
            assert app.table.selected
            assert app.table.selected.key == profile.id
            decision = " ".join(rendered(app).split())
            for label in (
                f"{profile.draft.name} · r{profile.revision}",
                profile.draft.device,
                "Disk peak",
                "Docker",
                "Download base",
                "Build image",
                "Convert model",
                "No service will start",
            ):
                assert label in decision
            assert len(app.screen_stack) == 1
            assert app.table.has_focus

    asyncio.run(exercise())
    assert not run.effects
    assert not any(job.review.operation == "prepare" for job in backend.jobs.recent())


@pytest.mark.parametrize("size", PRINCIPAL)
@pytest.mark.parametrize("pointer", [False, True])
def test_prepare_details_withholds_approval_and_returns_focus_to_profile(
    tmp_path: Path, size: tuple[int, int], pointer: bool
) -> None:
    run = External(base=False)
    backend, profile = selected(tmp_path, run)
    review = preview(backend, Request("prepare", profile.id))
    app = ui(backend)

    async def exercise() -> None:
        async with app.run_test(size=size) as pilot:
            await settle(pilot)
            await wait_until(pilot, lambda: "Enter Prepare" in rendered(app), "Prepare review")
            await pilot.press("i")
            await settle(pilot)
            assert "Read only" in rendered(app)
            assert "Enter Prepare" not in rendered(app)
            await pilot.press("p", "end")
            await wait_until(pilot, lambda: review.digest in rendered(app), "review digest")
            if pointer:
                assert await pilot.click("#details-back")
            else:
                await pilot.press("escape")
            await wait_until(pilot, lambda: "Enter Prepare" in rendered(app), "return from Details")
            assert app.table.has_focus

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
            await wait_until(pilot, lambda: "Enter Prepare" in rendered(app), "Prepare review")
            origin = app.screen
            await pilot.press("p")
            await wait_until(pilot, lambda: "View job" in rendered(app), "Prepare receipt")
            (job,) = [job for job in backend.jobs.recent() if job.review.operation == "prepare"]
            assert job.state == JobState.QUEUED
            assert app.profile_flow
            assert app.profile_flow.decision.job == job
            queued = " ".join(rendered(app).split())
            assert f"Prepare Revision {profile.revision}" in queued
            assert "Queued" in queued
            assert "Download base" in queued
            assert app.screen is origin
            assert app.table.has_focus
            assert await pilot.click("#shell-preparation")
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
            assert app.table.has_focus
            assert not run.effects

            worker = asyncio.create_task(
                asyncio.to_thread(backend.run_worker, job.id, job.revision)
            )
            try:
                await wait_until(
                    pilot, lambda: pulling.is_set() and "Running" in rendered(app), "Prepare pull"
                )
                assert "Download base" in rendered(app)
                assert "%" not in rendered(app)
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
            action = "Enter Start" if outcome == JobState.SUCCEEDED else "Enter Prepare"
            await wait_until(pilot, lambda: action in rendered(app), "next profile decision")
            assert app.screen is origin
            assert app.table.has_focus
            await wait_for_profile(pilot, app, profile.id, profile.revision)
            assert "Transfer size unknown" in job_running
            completed = 0 if outcome == JobState.CANCELLED else 3
            assert job.id in job_done
            assert f"{completed} of 3 steps complete" in job_done
            if outcome == JobState.CANCELLED:
                assert "completed effects remain" in job_done
                assert "Download base Cancelled" in job_done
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
    backend.profiles().create(replace(first.draft, name="Other"))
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
            await wait_until(pilot, lambda: "Enter Prepare" in rendered(app), "Prepare review")
            origin = app.screen
            assert app.profile_flow
            attempt = app.profile_flow.attempt
            assert attempt
            assert attempt.review.target == profile.id
            await pilot.click("#shell-prepare", times=2)
            await wait_until(pilot, lambda: "Check submission" in rendered(app), "lost response")
            (receipt,) = receipts
            assert attempt.matches(receipt)

            await pilot.resize_terminal(79, 23)
            await pilot.press("enter")
            await pilot.resize_terminal(*size)
            await settle(pilot)
            unknown = rendered(app)
            assert "Submission unknown" in unknown
            assert "Check submission" in unknown
            assert "Enter Prepare" not in unknown
            assert not run.effects
            app.save_screenshot("interrupted.svg", path=str(tmp_path))

            assert await pilot.click("#shell-profile_check")
            await wait_until(pilot, lambda: "View job" in rendered(app), "original receipt")
            assert await pilot.click("#shell-preparation")
            await wait_until(
                pilot,
                lambda: app.screen.id == "job" and receipt.job_id in rendered(app),
                "admitted Job",
            )
            assert profile.id in rendered(app)
            assert backend.run_worker(receipt.job_id, 1).state == JobState.SUCCEEDED
            await wait_until(pilot, lambda: "Succeeded" in rendered(app), "finished Job")
            await pilot.press("escape")
            await wait_until(pilot, lambda: "Enter Start" in rendered(app), "prepared profile")
            await wait_for_profile(pilot, app, profile.id, profile.revision)
            assert app.focused is app.table
            assert app.table.selected
            assert "Prepared" in app.table.selected.state
            assert "Ready" not in rendered(app)
            assert app.screen is origin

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
    worker = replace(backend, preparation=engine)
    app = mounted_editor(backend, monkeypatch, "dark")
    assert app.commands
    app.commands.operations = worker.operations(spawn=lambda *_: None)

    async def exercise() -> None:
        async with app.run_test(size=size) as pilot:
            await settle(pilot)
            await wait_until(pilot, lambda: "Enter Prepare" in rendered(app), "Prepare review")
            await pilot.press("p")
            await wait_until(pilot, lambda: "Queued" in rendered(app), "Prepare receipt")
            (job,) = [job for job in backend.jobs.recent() if job.review.operation == "prepare"]
            failure = worker.run_worker(job.id, job.revision)
            assert failure.state == JobState.FAILED
            assert [step.state for step in failure.progress] == ["succeeded", "failed", "unstarted"]
            await wait_until(pilot, lambda: "Previous attempt failed" in rendered(app), "failure")
            capture_frame(
                app, tmp_path, "dark", "P06A", profile.draft.name, "Previous attempt failed"
            )
            await pilot.press("j")
            await wait_until(pilot, lambda: failure.id in rendered(app), "failed Job")
            failed = " ".join(rendered(app).split())
            assert "Download asset Done" in failed
            assert "Build image Failed" in failed
            assert "Convert asset Pending" in failed
            await pilot.press("escape")
            await wait_for_profile(pilot, app, profile.id, profile.revision)
            assert app.table.selected
            assert "Prepared" not in app.table.selected.state

            engine.fail = ""
            await wait_until(pilot, lambda: "Enter Prepare" in rendered(app), "remaining work")
            decision = " ".join(rendered(app).split())
            assert "Download asset" not in decision
            assert "Build image" in decision
            assert "Convert asset" in decision
            assert await pilot.click("#shell-prepare")
            await wait_until(pilot, lambda: "Queued" in rendered(app), "fresh Prepare receipt")
            (fresh,) = [
                job
                for job in backend.jobs.recent()
                if job.review.operation == "prepare" and job.id != failure.id
            ]
            assert app.profile_flow
            assert app.profile_flow.decision.job == fresh
            assert [step.target for step in fresh.review.steps] == ["image", "packed"]
            result = worker.run_worker(fresh.id, fresh.revision)
            assert result.state == JobState.SUCCEEDED
            await pilot.press("j")
            await wait_until(pilot, lambda: "Succeeded" in rendered(app), "completed preparation")
            assert fresh.id in rendered(app)

    asyncio.run(exercise())
    assert [work.step.target for work in engine.attempts] == [
        "projector",
        "image",
        "image",
        "packed",
    ]
    assert not run.effects
