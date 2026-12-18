import asyncio

from llm_recipes.application.contracts import Row, Workspace
from llm_recipes.tui.app import LauncherApp
from tests.tui.shell.test_shell import Catalog, rendered


def test_return_refreshes_current_workspace_when_help_closes() -> None:
    async def run() -> None:
        catalog = Catalog()
        app = LauncherApp(catalog)
        async with app.run_test() as pilot:
            await pilot.press("alt+5", "ctrl+p")
            catalog.rows = (Row("a", "2", "External update", "succeeded"),)

            await pilot.press("escape")

            assert app.table.scope == Workspace.JOBS
            assert "External update" in rendered(app)
            assert app.focused is app.table

    asyncio.run(run())
