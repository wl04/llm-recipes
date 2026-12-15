"""Inventory handoff to the scoped candidate test picker."""

import asyncio
from pathlib import Path

import pytest
import tui
from candidate_tests_tui import CandidateTestScreen
from runtime_build_jobs import run_runtime_build
from test_runtime_build_jobs import DockerBuild, approval
from test_runtime_build_plan import runtime_checkout as runtime_checkout
from test_runtime_build_tui import until
from test_tui import SilentApp
from textual.widgets import Button, DataTable, Static, TabbedContent


@pytest.mark.parametrize("size", [(60, 20), (80, 24)])
def test_inventory_opens_saved_strata_candidate_without_building_or_visiting_jobs(
    runtime_checkout: Path, monkeypatch: pytest.MonkeyPatch, size: tuple[int, int]
) -> None:
    scope, _, pending = approval(runtime_checkout)
    fake = DockerBuild()
    job = run_runtime_build(scope, pending.identifier, run=fake.run, capture=fake.capture)
    monkeypatch.setenv("LLM_RECIPES_RUNTIME", str(scope.prefix))
    monkeypatch.setattr(tui, "ROOT", runtime_checkout)

    async def scenario() -> None:
        app = SilentApp()
        async with app.run_test(size=size) as pilot:
            tabs = app.query_one(TabbedContent)
            tabs.active = "runtimes"
            table = app.query_one("#runtime-inventory", DataTable)
            await until(lambda: table.row_count > 0)
            row = next(
                n for n in range(table.row_count) if "strata" in str(table.get_row_at(n)[0]).lower()
            )
            table.move_cursor(row=row)
            await pilot.pause()
            test = app.query_one("#runtime-inventory-test", Button)
            assert test.is_on_screen
            assert not test.disabled
            assert await pilot.click(test)
            await until(lambda: app.screen.query_one("#candidate-images", DataTable).row_count == 1)
            await pilot.press("enter")
            await until(lambda: isinstance(app.screen, CandidateTestScreen))
            assert tabs.active == "runtimes"
            assert job.image_id is not None
            heading = app.screen.query_one("#candidate-heading", Static)
            assert job.image_id[7:19] in str(heading.content)

    asyncio.run(scenario())
