import asyncio

from llm_recipes.tui.app import LauncherApp
from tests.tui.shell.test_shell import Catalog, check_bar, rendered


def test_quit_keeps_safe_confirmation_when_guard_covers_existing_quit() -> None:
    async def run() -> None:
        app = LauncherApp(Catalog())
        async with app.run_test() as pilot:
            await pilot.press("ctrl+q")
            original = app.screen
            await pilot.resize_terminal(60, 20)
            await pilot.press("ctrl+q")

            assert app.focused is app.screen.query_one("#quit-back")
            check_bar(app)
            await pilot.resize_terminal(80, 24)
            assert app.screen is original
            assert app.is_running
            await pilot.press("escape")
            assert len(app.screen_stack) == 1

    asyncio.run(run())


def test_details_invalidate_removed_selection_when_resize_guard_closes() -> None:
    async def run() -> None:
        catalog = Catalog()
        app = LauncherApp(catalog)
        async with app.run_test() as pilot:
            await pilot.pause()
            await pilot.press("down", "enter")
            assert "exact" in rendered(app)
            await pilot.resize_terminal(79, 24)
            catalog.rows = catalog.rows[:1]
            await pilot.resize_terminal(80, 24)
            await app.workers.wait_for_complete()
            await pilot.pause()

            assert app.screen.id == "details"
            assert "unavailable" in rendered(app)
            assert "exact" not in rendered(app)
            await pilot.press("escape")
            assert app.table.selected is None

    asyncio.run(run())
