import asyncio

import pytest
from textual.widgets import OptionList

from llm_recipes.application.contracts import Workspace
from llm_recipes.tui.app import LauncherApp
from llm_recipes.tui.navigation.registry import Placement, owned
from tests.contracts.test_interfaces import Inventory
from tests.tui.shell.test_shell import PRINCIPAL, Catalog, check_bar, rendered


@pytest.mark.parametrize("size", PRINCIPAL)
def test_dispatch_focuses_each_workspace_when_tab_shortcuts_used(size: tuple[int, int]) -> None:
    async def run() -> None:
        app = LauncherApp(Catalog())
        async with app.run_test(size=size) as pilot:
            for item in owned("shell"):
                if item.placement == Placement.TAB:
                    await pilot.press(item.binding)
                    assert app.tabs.active == item.destination
                    assert app.focused is app.table
            await pilot.press("shift+tab", "left", "tab")
            assert app.tabs.active == "instances"
            assert app.focused is app.table

    asyncio.run(run())


@pytest.mark.parametrize("size", PRINCIPAL)
def test_help_offers_same_details_and_refresh_by_pointer_and_keyboard(
    size: tuple[int, int],
) -> None:
    async def run() -> None:
        catalog = Catalog()
        app = LauncherApp(catalog)
        async with app.run_test(size=size) as pilot:
            await pilot.press("down")
            await pilot.click("#shell-help")
            assert app.screen.id == "help"
            check_bar(app)
            menu = app.screen.query_one(OptionList)
            await pilot.click(menu, offset=(2, menu.get_option_index("shell.details")))
            assert app.screen.id == "details"
            assert "exact" in rendered(app)
            await pilot.press("escape", "ctrl+p")
            previous = len(catalog.calls)
            await pilot.press("end", "enter")
            assert len(catalog.calls) == previous + 1
            assert app.table.scope == Workspace.PROFILES
            assert len(app.screen_stack) == 1
            await pilot.press("question_mark")
            menu = app.screen.query_one(OptionList)
            await pilot.click(menu, offset=(2, menu.get_option_index("shell.refresh")))
            assert len(catalog.calls) == previous + 2
            await pilot.press("r")
            assert len(catalog.calls) == previous + 3

    asyncio.run(run())


@pytest.mark.parametrize("size", PRINCIPAL)
def test_more_requests_safe_quit_from_pointer_and_keyboard(size: tuple[int, int]) -> None:
    async def run() -> None:
        app = LauncherApp(Catalog())
        async with app.run_test(size=size) as pilot:
            await pilot.click("#shell-more")
            assert app.screen.id == "more"
            check_bar(app)
            menu = app.screen.query_one(OptionList)
            await pilot.click(menu, offset=(2, 0))
            assert app.screen.id == "quit"
            assert "Detached jobs continue" in " ".join(rendered(app).split())
            assert app.focused is app.screen.query_one("#quit-back")
            check_bar(app)
            await pilot.press("enter")
            assert len(app.screen_stack) == 1
            await pilot.press("m", "enter")
            assert app.screen.id == "quit"
            await pilot.click("#quit-back")
            await pilot.press("ctrl+q")
            assert app.screen.id == "quit"
            await pilot.click("#quit-confirm")
            assert not app.is_running

    asyncio.run(run())


def test_help_explains_disabled_details_when_contract_inspection_denied() -> None:
    async def run() -> None:
        app = LauncherApp(Inventory())
        async with app.run_test() as pilot:
            await pilot.press("alt+4", "enter")
            assert "denied" in rendered(app)
            assert "No instances" not in rendered(app)
            assert app.check_action("invoke", ("shell.details",)) is None
            await pilot.click("#shell-details")
            assert len(app.screen_stack) == 1
            await pilot.press("question_mark")
            assert app.check_action("invoke", ("shell.details",)) is False
            assert "Disabled: Inspection unavailable: denied" in rendered(app)
            menu = app.screen.query_one(OptionList)
            await pilot.click(menu, offset=(2, menu.get_option_index("shell.details")))
            assert app.screen.id == "help"
            await pilot.click("#help-back")
            assert app.table.scope == Workspace.INSTANCES

    asyncio.run(run())
