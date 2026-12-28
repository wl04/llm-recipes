"""Receipt-bound progress while Docker is held at the pinned pull boundary."""

import asyncio
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from pathlib import Path
from threading import Event

import pytest
from textual.pilot import Pilot
from textual.widgets import OptionList

from llm_recipes.application.contracts import Job, JobState, Workspace
from llm_recipes.bootstrap import launcher
from llm_recipes.infrastructure.processes import Result
from llm_recipes.tui.app import LauncherApp
from llm_recipes.tui.reviews.view import ReviewScreen
from tests.instances.external import External, Hardware
from tests.tui.navigation import select_workspace
from tests.tui.profiles.test_editor import ui
from tests.tui.shell.test_shell import PRINCIPAL, check_bar, click_action, rendered
from tests.tui.waits import wait_until


@asynccontextmanager
async def running_build(
    root: Path, size: tuple[int, int], theme: str = "textual-dark", *, interrupt: bool = False
) -> AsyncIterator[tuple[LauncherApp, Pilot[None], Event, asyncio.Task[Job]]]:
    started = Event()
    finish = Event()

    class HeldPull(External):
        def __call__(self, argv: tuple[str, ...], *, foreground: bool = False) -> Result:
            if argv[5:7] == ("image", "pull"):
                started.set()
                assert finish.wait(20)
                if interrupt:
                    return Result(130, err="interrupted")
            return super().__call__(argv, foreground=foreground)

    backend = launcher(
        root / "progress-store",
        False,
        authority=root / "authority",
        host=Hardware(root),
        run=HeldPull(),
    )
    backend.store.initialize()
    release = next(row for row in backend.runtimes().releases() if row.runtime.family == "radiance")
    app = ui(backend)
    app.theme = theme
    async with app.run_test(size=size) as pilot:
        await select_workspace(pilot, app, Workspace.RUNTIMES)
        review = app.screen
        assert isinstance(review, ReviewScreen)
        assert app.focused is review.query_one("#build-releases", OptionList)
        await wait_until(pilot, lambda: "Enter Build v2.10.1" in rendered(app), "build decision")
        assert not backend.jobs.recent()
        assert await pilot.click("#review-build")
        await wait_until(pilot, lambda: "View job" in rendered(app), "receipt")
        (job,) = backend.jobs.recent()
        assert job.review.target == release.id
        assert review.receipt is not None
        assert review.receipt.job_id == job.id
        assert review.receipt.digest == job.review.digest
        assert app.screen is review
        task = asyncio.create_task(asyncio.to_thread(backend.run_worker, job.id, job.revision))
        try:
            await wait_until(
                pilot, lambda: started.is_set() and "Transfer size unknown" in rendered(app), "pull"
            )
            assert app.screen is review
            yield app, pilot, finish, task
        finally:
            finish.set()
            await task


def test_refresh_shows_built_when_background_build_finishes_on_another_row(tmp_path: Path) -> None:
    async def exercise() -> None:
        async with running_build(tmp_path, (80, 24)) as (app, pilot, finish, task):
            assert "Radiance v2.10.1 Building" in " ".join(rendered(app).split())
            await pilot.press("down")
            await wait_until(pilot, lambda: "Enter Build v0.2.33" in rendered(app), "Strata")
            finish.set()
            assert (await task).state == JobState.SUCCEEDED

            await pilot.press("r")
            await wait_until(
                pilot,
                lambda: "Radiance v2.10.1 Built" in " ".join(rendered(app).split()),
                "refreshed build status",
            )

            assert "Build requirements Strata v0.2.33" in " ".join(rendered(app).split())
            assert app.screen.query_one(OptionList).highlighted == 1

    asyncio.run(exercise())


@pytest.mark.parametrize("size", PRINCIPAL)
@pytest.mark.parametrize("complete", [False, True], ids=["request", "finished"])
def test_cancel_checks_the_same_build_when_confirming_from_more(
    tmp_path: Path, size: tuple[int, int], complete: bool
) -> None:
    async def exercise() -> None:
        async with running_build(tmp_path, size) as (app, pilot, finish, task):
            review = app.screen
            assert "Downloading the pinned base" in check_bar(app)
            assert "1 of 3 steps complete" in rendered(app)
            assert "Building in the background" in rendered(app)
            await pilot.press("ctrl+o")
            assert "Radiance" in rendered(app)
            assert "Running" in rendered(app)
            menu = app.screen.query_one(OptionList)
            menu.highlighted = menu.get_option_index("review.cancel")
            await pilot.press("enter")
            await wait_until(pilot, lambda: app.screen.id == "cancel", "cancel decision")
            assert app.focused is app.screen.query_one("#cancel-back")
            assert "Completed effects remain" in check_bar(app)
            facts = " ".join(rendered(app).split())
            assert "The current download may finish." in facts
            assert "The package registration remains." in facts
            await pilot.press("enter")
            assert app.screen is review
            assert not task.done()
            await pilot.press("c")
            await wait_until(pilot, lambda: app.screen.id == "cancel", "second decision")
            if complete:
                finish.set()
                assert (await task).state == JobState.SUCCEEDED
            assert await click_action(pilot, "#cancel-confirm")
            if complete:
                await wait_until(pilot, lambda: "Succeeded" in rendered(app), "success")
                assert "No cancellation requested" in rendered(app)
            else:
                await wait_until(
                    pilot, lambda: "Cancellation requested" in rendered(app), "request"
                )
                assert "stop not yet confirmed" in rendered(app)
                assert "1 of 3 steps complete" in rendered(app)
                assert "Transfer size unknown" in rendered(app)
                await pilot.press("j")
                await wait_until(pilot, lambda: app.screen.id == "job", "cancelling Job")
                assert "1 of 3 steps complete" in rendered(app)
                assert "Transfer size unknown" in rendered(app)
                assert "stop not yet confirmed" in rendered(app)
                await pilot.press("escape")
                finish.set()
                assert (await task).cancel_requested
            assert app.screen is review
            assert "View job" in check_bar(app)

    asyncio.run(exercise())


def test_cancel_shows_the_exact_release_name_when_opened_from_the_job(tmp_path: Path) -> None:
    async def exercise() -> None:
        async with running_build(tmp_path, (80, 24)) as (app, pilot, _, task):
            await pilot.press("j")
            await wait_until(pilot, lambda: app.screen.id == "job", "Job detail")
            await wait_until(pilot, lambda: "Downloading the pinned base" in rendered(app), "pull")

            await pilot.press("c")
            await wait_until(pilot, lambda: app.screen.id == "cancel", "cancellation review")

            facts = " ".join(rendered(app).split())
            assert "Build Radiance" in facts
            assert "v2.10.1" in facts
            assert "Revision:" in facts
            await pilot.press("escape")
            assert app.screen.id == "job"
            assert not task.done()

    asyncio.run(exercise())


def test_cancel_explains_refusal_when_pull_is_interrupted_during_confirmation(
    tmp_path: Path,
) -> None:
    async def exercise() -> None:
        async with running_build(tmp_path, (80, 24), interrupt=True) as (app, pilot, finish, task):
            await pilot.press("c")
            await wait_until(pilot, lambda: app.screen.id == "cancel", "decision")
            finish.set()
            assert (await task).state == JobState.UNCERTAIN

            assert await click_action(pilot, "#cancel-confirm")
            await wait_until(pilot, lambda: "Effects uncertain" in rendered(app), "uncertain")

            assert "No cancellation requested" in check_bar(app)
            assert "View installation" not in rendered(app)
            assert "Effects uncertain" in rendered(app)

    asyncio.run(exercise())


@pytest.mark.parametrize("size", PRINCIPAL)
def test_cancel_skips_confirmation_when_build_finishes_inside_more(
    tmp_path: Path, size: tuple[int, int]
) -> None:
    async def exercise() -> None:
        async with running_build(tmp_path, size) as (app, pilot, finish, task):
            review = app.screen
            assert await click_action(pilot, "#review-more")
            menu = app.screen.query_one(OptionList)
            row = menu.get_option_index("review.cancel")
            finish.set()
            completed = await task
            assert completed.state == JobState.SUCCEEDED

            assert await pilot.click(menu, offset=(2, row))
            await wait_until(pilot, lambda: "Succeeded" in rendered(app), "fresh receipt")

            assert app.screen is review
            assert "Job changed before confirmation" in check_bar(app)
            assert not completed.cancel_requested
            await pilot.press("ctrl+o")
            assert "Cancel job" not in rendered(app)

    asyncio.run(exercise())
