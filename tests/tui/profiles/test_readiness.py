import asyncio
from dataclasses import replace
from pathlib import Path

import pytest

from llm_recipes.application.contracts import JobState, Request, Workspace
from llm_recipes.tui.app import LauncherApp
from llm_recipes.tui.observations.reads import active_inventory
from tests.instances.external import External
from tests.instances.test_prepare import selected
from tests.instances.test_runtime import approve, preview
from tests.preparation.fixtures import Engine
from tests.tui.instances.test_managed import settle
from tests.tui.profiles.test_editor import ui
from tests.tui.shell.test_shell import rendered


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
