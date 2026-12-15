import asyncio

from textual.widgets import OptionList

from llm_recipes.application.contracts import Row, Workspace
from llm_recipes.tui.app import LauncherApp
from tests.tui.shell.test_shell import Catalog, rendered


def test_return_refreshes_current_workspace_when_reselected_from_help() -> None:
    async def run() -> None:
        catalog = Catalog()
        app = LauncherApp(catalog)
        async with app.run_test() as pilot:
            await pilot.press("alt+5", "ctrl+p")
            catalog.rows = (Row("a", "2", "External update", "succeeded"),)
            options = app.screen.query_one(OptionList)
            options.highlighted = options.get_option_index("shell.jobs")

            await pilot.press("enter")

            assert app.table.scope == Workspace.JOBS
            assert "External update" in rendered(app)
            assert app.focused is app.table

    asyncio.run(run())
