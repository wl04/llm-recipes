import asyncio
from dataclasses import replace
from pathlib import Path

import pytest
from textual.widgets import Input

from llm_recipes.application.contracts import Workspace
from llm_recipes.tui.reviews.view import ReviewScreen
from tests.benchmarks.installation.test_tool import Case
from tests.benchmarks.installation.test_tool import case as case
from tests.instances.external import External
from tests.instances.test_lifecycle import prepared, start
from tests.tui.benchmark.test_benchmark import benchmark, settle
from tests.tui.shell.test_shell import check_bar, click_action, rendered


@pytest.mark.parametrize("size", [(80, 24), (120, 30)])
def test_install_reviews_local_wheels_without_running_provider_or_submitting_install(
    tmp_path: Path, case: Case, size: tuple[int, int]
) -> None:
    backend, _ = prepared(tmp_path, External())
    backend = replace(backend, tool_runner=case.run)

    async def run() -> None:
        async with benchmark(backend, Workspace.PROFILES, size, installable="betterbench") as (
            app,
            pilot,
        ):
            assert "optional installation" in rendered(app)
            await pilot.press("ctrl+t")
            path = app.screen.query_one("#benchmark-path", Input)
            assert app.focused is path
            await pilot.press("w", "ctrl+t")
            assert app.screen.id == "benchmark"
            assert "absolute path" in rendered(app)
            path.value = str(case.source)
            await pilot.press("ctrl+t")
            await settle(app, pilot)
            check_bar(app)
            assert isinstance(app.screen, ReviewScreen)
            assert app.screen.submission
            review = app.screen.submission.review
            assert review.operation == "benchmark.install"
            assert review.target == str(case.source)
            assert "Install tool" in rendered(app)
            assert "Run benchmark" not in rendered(app)
            await pilot.press("escape")
            await settle(app, pilot)
            assert app.screen.id == "benchmark"
            assert path.value == str(case.source)

    asyncio.run(run())
    assert not case.run.calls


@pytest.mark.parametrize("size", [(80, 24), (120, 30)])
def test_benchmark_offers_separate_tool_review_after_missing_tool_refusal(
    tmp_path: Path, case: Case, size: tuple[int, int]
) -> None:
    backend, profile = prepared(tmp_path, External())
    backend = replace(backend, tool_runner=case.run)
    start(backend, profile)

    async def run() -> None:
        async with benchmark(backend, Workspace.INSTANCES, size, installable="betterbench") as (
            app,
            pilot,
        ):
            assert await pilot.click("#benchmark-run")
            await settle(app, pilot)
            text = rendered(app)
            assert "BetterBench is not installed" in text
            assert "Run benchmark" not in text
            assert "Install tool" not in text
            assert await pilot.click("#review-back")
            await settle(app, pilot)
            assert app.screen.id == "benchmark"
            assert await pilot.click("#benchmark-path")
            app.screen.query_one("#benchmark-path", Input).value = str(case.source)
            assert await click_action(pilot, "#benchmark-install")
            await settle(app, pilot)
            assert "Install tool" in rendered(app)
            assert "Run benchmark" not in rendered(app)

    asyncio.run(run())
    assert not case.run.calls
