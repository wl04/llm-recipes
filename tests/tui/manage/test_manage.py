import asyncio
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from dataclasses import replace
from pathlib import Path

import pytest
from textual.pilot import Pilot
from textual.widgets import SelectionList

from llm_recipes.application.catalog import Kind, Resource
from llm_recipes.application.contracts import Snapshot, Workspace
from llm_recipes.application.removal import MAX_ITEMS
from llm_recipes.bootstrap import Launcher
from llm_recipes.tui.app import LauncherApp
from llm_recipes.tui.reviews.view import ReviewScreen
from llm_recipes.tui.workspaces.manage import Manage
from tests.instances.external import External
from tests.instances.test_prepare import selected
from tests.removal.test_physical import Boundary, application, blob, build
from tests.tui.shell.test_shell import check_bar, rendered


async def settle(app: LauncherApp, pilot: Pilot[None]) -> None:
    await pilot.pause()
    await app.workers.wait_for_complete()
    await pilot.pause()


@asynccontextmanager
async def manage(
    backend: Launcher, size: tuple[int, int] = (80, 24), snapshot: Snapshot | None = None
) -> AsyncIterator[tuple[LauncherApp, Pilot[None]]]:
    app = LauncherApp(backend, operations=backend.operations(spawn=lambda *_: None))
    assert app.commands
    screen = Manage(
        app.reads, app.commands, backend.cleanup(), snapshot or backend.observe(Workspace.JOBS)
    )
    async with asyncio.timeout(15), app.run_test(size=size) as pilot:
        await settle(app, pilot)
        await app.push_screen(screen)
        await settle(app, pilot)
        yield app, pilot


async def choose_mode(app: LauncherApp, pilot: Pilot[None], steps: int) -> None:
    assert await pilot.click("#manage-mode #label")
    await pilot.press(*(["down"] * steps), "enter")
    await settle(app, pilot)


@pytest.mark.parametrize("size", [(80, 24), (120, 30)])
def test_manage_reviews_only_selected_completed_jobs_and_refreshes_on_back(
    tmp_path: Path, size: tuple[int, int]
) -> None:
    backend, _ = selected(tmp_path, External())
    history = backend.jobs.history()
    assert len(history) == 2

    async def run() -> None:
        async with manage(backend, size) as (app, pilot):
            check_bar(app)
            assert "completed job" in rendered(app)
            await pilot.press("ctrl+s")
            assert app.screen.id == "manage"
            assert await pilot.click("#manage-items", offset=(1, 0))
            await pilot.press("down", "space")
            assert "2 selected" in rendered(app)
            check_bar(app)
            assert await pilot.click("#manage-review")
            await settle(app, pilot)
            assert isinstance(app.screen, ReviewScreen)
            assert app.focused is app.screen.query_one("#review-back")
            assert app.screen.submission
            review = app.screen.submission.review
            assert review.target == "history"
            assert {step.target for step in review.steps} == {job.id for job in history}
            assert backend.jobs.history() == history
            check_bar(app)
            await pilot.press("escape")
            await settle(app, pilot)
            assert app.screen.id == "manage"
            assert "0 selected" in rendered(app)
            await pilot.press("escape")
            assert len(app.screen_stack) == 1

    asyncio.run(run())


@pytest.mark.parametrize("mode", ["storage", "installation"])
def test_manage_reviews_physical_target_without_removing_it_on_preview(
    tmp_path: Path, mode: str
) -> None:
    boundary = Boundary()
    path = None
    if mode == "storage":
        backend, resource, path = blob(tmp_path, boundary)
    else:
        backend, resource = build(tmp_path, boundary)

    async def run() -> None:
        async with manage(backend) as (app, pilot):
            await pilot.press("tab", "space")
            assert "1 selected" in rendered(app)
            await choose_mode(app, pilot, 2 if mode == "storage" else 3)
            assert "0 selected" in rendered(app)
            assert mode in rendered(app)
            await pilot.press("tab", "space", "ctrl+s")
            await settle(app, pilot)
            assert isinstance(app.screen, ReviewScreen)
            assert app.screen.submission
            review = app.screen.submission.review
            assert review.target == mode
            (step,) = review.steps
            assert step.target == resource.id
            assert not review.blockers

    asyncio.run(run())
    assert not boundary.removed
    if path is not None:
        assert path.exists()


@pytest.mark.parametrize("size", [(79, 24), (80, 23), (60, 20)])
def test_manage_blocks_review_and_revalidates_selection_after_resize(
    tmp_path: Path, size: tuple[int, int]
) -> None:
    backend, _ = selected(tmp_path, External())

    async def run() -> None:
        async with manage(backend) as (app, pilot):
            await pilot.press("tab", "space")
            assert "1 selected" in rendered(app)
            await pilot.resize_terminal(*size)
            await pilot.press("ctrl+s")
            assert app.screen.id == "guard"
            await pilot.resize_terminal(80, 24)
            await settle(app, pilot)
            assert app.screen.id == "manage"
            assert "0 selected" in rendered(app)
            check_bar(app)

    asyncio.run(run())


def test_manage_refuses_review_when_snapshot_identifies_another_store(tmp_path: Path) -> None:
    backend, _ = selected(tmp_path, External())
    stale = replace(backend.observe(Workspace.JOBS), store="another-store")

    async def run() -> None:
        async with manage(backend, snapshot=stale) as (app, pilot):
            await pilot.press("tab", "space", "ctrl+s")
            assert app.screen.id == "manage"
            assert "refresh" in rendered(app).lower()
            assert not app.screen.query_one(SelectionList).selected

    asyncio.run(run())


def test_manage_rejects_oversized_selection_without_reviewing_a_subset(tmp_path: Path) -> None:
    backend = application(tmp_path, Boundary())
    backend.profiles().catalog.publish(
        tuple(Resource(str(i), Kind.RUNTIME, str(i), "{}") for i in range(MAX_ITEMS + 1))
    )

    async def run() -> None:
        async with manage(backend) as (app, pilot):
            await choose_mode(app, pilot, 1)
            items = app.screen.query_one(SelectionList)
            items.select_all()
            await pilot.pause()
            await pilot.press("ctrl+s")
            assert app.screen.id == "manage"
            assert not items.selected
            assert str(MAX_ITEMS) in rendered(app)

    asyncio.run(run())
