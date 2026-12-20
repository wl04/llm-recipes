import asyncio
from dataclasses import replace

import pytest
from textual.widgets import OptionList

from llm_recipes.application.contracts import Row, Snapshot, Workspace
from llm_recipes.domain.contracts import Reason
from llm_recipes.tui.app import LauncherApp
from llm_recipes.tui.components.inventory import Target
from llm_recipes.tui.components.picker import ResourcePicker
from tests.tui.shell.test_shell import PRINCIPAL, Catalog, rendered

CANDIDATES = Snapshot(
    Workspace.MODELS,
    "store",
    "inventory",
    5,
    (
        Row("a", "1", "[red]same", "unknown", "Metadata unavailable"),
        Row("b", "2", "[red]same", "compatible", "Ready"),
    ),
)


@pytest.mark.parametrize("size", PRINCIPAL)
@pytest.mark.parametrize("scope", [Workspace.MODELS, Workspace.RUNTIMES, Workspace.JOBS])
def test_pick_returns_exact_identity_by_key_or_pointer_when_labels_collide(
    size: tuple[int, int],
    scope: Workspace,
) -> None:
    async def run() -> None:
        snapshot = replace(CANDIDATES, scope=scope)
        results: list[Target | None] = []
        app = LauncherApp(Catalog())
        async with app.run_test(size=size) as pilot:
            await app.push_screen(ResourcePicker(snapshot), results.append)
            await pilot.pause()
            assert "[red]same" in rendered(app)
            assert "Metadata unavailable" in rendered(app)
            assert "Enter Choose" in rendered(app)
            await pilot.press("tab")
            assert app.focused is app.screen.query_one("#picker-back")
            assert "Esc Back" in rendered(app)
            assert "Enter Choose" not in rendered(app)
            await pilot.press("shift+tab")
            await pilot.press("down")
            await pilot.resize_terminal(79, 24)
            await pilot.press("up", "enter")
            assert not results
            await pilot.resize_terminal(*size)
            await pilot.press("enter")

            assert results == [Target("store", "b", "2")]
            await app.push_screen(ResourcePicker(snapshot, results[0]), results.append)
            await pilot.pause()
            assert app.screen.query_one(OptionList).highlighted == 1
            await pilot.click(OptionList, offset=(2, 0))
            assert results[-1] == Target("store", "a", "1")

    asyncio.run(run())


@pytest.mark.parametrize("state", ["replaced", "denied", "stale"])
def test_pick_returns_no_selection_when_original_choice_unavailable(state: str) -> None:
    async def run() -> None:
        snapshot = CANDIDATES
        if state == "denied":
            snapshot = replace(snapshot, problem=Reason.DENIED)
        elif state == "stale":
            snapshot = replace(snapshot, fresh=False)
        results: list[Target | None] = []
        app = LauncherApp(Catalog())
        async with app.run_test() as pilot:
            picker = ResourcePicker(snapshot, Target("store", "a", "old"))
            await app.push_screen(picker, results.append)
            await pilot.pause()
            await pilot.press("enter")

            assert not results
            assert "unavailable" in rendered(app)
            await pilot.click("#picker-back")
            assert results == [None]

    asyncio.run(run())
