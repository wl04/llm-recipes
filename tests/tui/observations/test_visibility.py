import asyncio
from unittest.mock import Mock

from textual.app import App

from llm_recipes.application.contracts import Row, Workspace
from llm_recipes.domain.contracts import Problem
from llm_recipes.tui.app import LauncherApp
from llm_recipes.tui.observations.reads import Reads
from tests.tui.navigation import select_workspace
from tests.tui.shell.test_shell import Catalog, rendered


def test_return_refreshes_current_workspace_when_help_closes() -> None:
    async def run() -> None:
        catalog = Catalog()
        app = LauncherApp(catalog)
        async with app.run_test() as pilot:
            await select_workspace(pilot, app, Workspace.JOBS)
            await pilot.press("ctrl+p")
            catalog.rows = (Row("a", "2", "External update", "succeeded"),)

            await pilot.press("escape")

            assert app.table.scope == Workspace.JOBS
            assert "External update" in rendered(app)
            assert app.focused is app.table

    asyncio.run(run())


def test_refresh_discards_inventory_when_last_screen_unmounts() -> None:
    async def exercise() -> None:
        app: App[None] = App()
        async with app.run_test():
            observed: list[str | Problem] = []
            owner = Mock(spec=App, run_worker=app.run_worker, screen_stack=app.screen_stack)
            reads = Reads(owner, None)
            try:
                reads.start(lambda: "updated inventory", observed.append)
                owner.screen_stack = []
                async with asyncio.timeout(5):
                    await app.workers.wait_for_complete()

                assert not observed
                assert reads.worker is None
            finally:
                reads.close()

    asyncio.run(exercise())


def test_present_ignores_late_inventory_updates_after_shutdown() -> None:
    async def exercise() -> None:
        app = LauncherApp(Catalog())
        async with app.run_test() as pilot:
            async with asyncio.timeout(5):
                await app.workers.wait_for_complete()
                await pilot.pause()
            assert app.table.snapshot is not None

        assert not app.screen_stack
        app.present()

    asyncio.run(exercise())
