import asyncio
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from pathlib import Path

import pytest
from textual.pilot import Pilot
from textual.widgets import OptionList

from llm_recipes.application.benchmarking.workspace import Performance
from llm_recipes.application.contracts import Workspace
from llm_recipes.benchmarks.betterbench import BetterBench
from llm_recipes.bootstrap import Launcher
from llm_recipes.tui.app import LauncherApp
from llm_recipes.tui.reviews.view import ReviewScreen
from llm_recipes.tui.workspaces.benchmark import Benchmark
from tests.benchmarks.test_workflow import Child, Latency, install
from tests.instances.external import External
from tests.instances.test_lifecycle import prepared, start
from tests.tui.navigation import select_workspace
from tests.tui.shell.test_shell import check_bar, rendered


async def settle(app: LauncherApp, pilot: Pilot[None]) -> None:
    await pilot.pause()
    await app.workers.wait_for_complete()
    await pilot.pause()


@asynccontextmanager
async def benchmark(
    backend: Launcher,
    scope: Workspace,
    size: tuple[int, int],
    *,
    installable: str = "",
) -> AsyncIterator[tuple[LauncherApp, Pilot[None]]]:
    operations = backend.operations(spawn=lambda *_: None)
    app = LauncherApp(backend, operations=operations)
    runtime = backend.benchmarks()
    service = Performance(
        runtime.store,
        tuple(provider.describe() for provider in runtime.providers),
        backend,
        runtime.reports,
        installable,
    )
    snapshot = backend.observe(scope)
    (row,) = snapshot.rows
    assert app.commands
    async with asyncio.timeout(15), app.run_test(size=size) as pilot:
        await settle(app, pilot)
        await app.push_screen(Benchmark(app.reads, app.commands, service, snapshot, row))
        await settle(app, pilot)
        yield app, pilot


@pytest.mark.parametrize("size", [(80, 24), (120, 30)])
def test_more_opens_the_same_borrowed_benchmark_target_as_the_shortcut(
    tmp_path: Path, size: tuple[int, int]
) -> None:
    backend, profile = prepared(tmp_path, External())
    start(backend, profile)
    jobs_before = backend.jobs.recent()
    app = LauncherApp(
        backend,
        operations=backend.operations(spawn=lambda *_: None),
        instances=backend.instances(),
        performance=backend.performance(),
    )

    async def exercise() -> None:
        async with app.run_test(size=size) as pilot:
            await select_workspace(pilot, app, Workspace.INSTANCES)
            await pilot.press("k")
            from_shortcut = app.screen
            assert isinstance(from_shortcut, Benchmark)
            await pilot.press("escape", "ctrl+o")

            menu = app.screen.query_one(OptionList)
            index = menu.get_option_index("shell.benchmark")
            assert await pilot.click(menu, offset=(2, index - int(menu.scroll_y)))
            from_more = app.screen

            assert isinstance(from_more, Benchmark)
            assert from_more.row == from_shortcut.row
            assert not from_more.target.display
            assert len(app.screen_stack) == 2
            assert backend.jobs.recent() == jobs_before

    asyncio.run(exercise())


@pytest.mark.parametrize("size", [(80, 24), (120, 30)])
def test_benchmark_borrows_only_selected_instance_and_returns_from_job(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, size: tuple[int, int]
) -> None:
    backend, profile = prepared(tmp_path, External())
    instance = start(backend, profile)
    child = Child()
    install(monkeypatch, child, BetterBench(backend.tool().inspect), Latency())

    async def run() -> None:
        async with benchmark(backend, Workspace.INSTANCES, size, installable="betterbench") as (
            app,
            pilot,
        ):
            check_bar(app)
            assert "betterbench" in rendered(app)
            assert "quick" in rendered(app)
            assert await pilot.click("#benchmark-preset #label")
            await pilot.press("down", "enter")
            assert "Prefill depths" in rendered(app)
            assert await pilot.click("#benchmark-provider #label")
            await pilot.press("down", "enter")
            text = rendered(app)
            assert "One request" in text
            assert "tiny" in text
            assert "Borrow" in text
            assert "local-api" in text
            assert "Duration: unknown" in text
            await pilot.press("ctrl+s")
            await settle(app, pilot)
            assert isinstance(app.screen, ReviewScreen)
            assert app.screen.submission
            review = app.screen.submission.review
            assert review.target == instance.key
            assert dict(review.facts)["request"] == '{"preset":"tiny","provider":"probe"}'
            assert "Run benchmark" in rendered(app)
            assert await pilot.click("#review-benchmark")
            await settle(app, pilot)
            assert "View job" in rendered(app)
            await pilot.press("j")
            await settle(app, pilot)
            assert app.screen.id == "job"
            await pilot.press("escape", "escape")
            await settle(app, pilot)
            assert app.screen.id == "benchmark"
            assert "One request" in rendered(app)
            await pilot.press("escape")
            assert len(app.screen_stack) == 1

    asyncio.run(run())
    assert not child.calls


@pytest.mark.parametrize("size", [(80, 24), (120, 30)])
def test_benchmark_requires_explicit_temporary_gpu_service_for_profile_without_instance(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, size: tuple[int, int]
) -> None:
    external = External()
    backend, profile = prepared(tmp_path, external)
    before = external.effects.copy()
    install(monkeypatch, Child())

    async def run() -> None:
        async with benchmark(backend, Workspace.PROFILES, size) as (app, pilot):
            await pilot.press("ctrl+s")
            assert app.screen.id == "benchmark"
            assert "Choose" in rendered(app)
            assert await pilot.click("#benchmark-target #label")
            await pilot.press("end", "enter")
            text = rendered(app)
            assert "GPU" in text
            assert "teardown" in text
            assert "local-api" in text
            assert await pilot.click("#benchmark-run")
            await settle(app, pilot)
            assert isinstance(app.screen, ReviewScreen)
            assert app.screen.submission
            review = app.screen.submission.review
            assert review.target == profile.id
            assert dict(review.facts)["scope"] == "temporary"
            assert "GPU" in rendered(app)
            assert "teardown" in rendered(app)
            await pilot.press("escape", "?", "escape")
            await settle(app, pilot)
            assert app.screen.id == "benchmark"
            assert "teardown" in rendered(app)

    asyncio.run(run())
    assert external.effects == before
