"""Headless tests of catalog status messages."""

import asyncio
from pathlib import Path

import pytest
from recipe_library import save_membership
from recipe_library_tui import RecipeLibraryScreen
from textual.app import App
from textual.widgets import Button, Static


@pytest.mark.parametrize("saved", [False, True])
def test_load_clears_reading_status_without_suggestions(tmp_path: Path, saved: bool) -> None:
    recipes = tmp_path / "app/recipes"
    recipes.mkdir(parents=True)
    if saved:
        save_membership(tmp_path, (), expected=None)
    screen = RecipeLibraryScreen(recipes, tmp_path, tmp_path / "data")

    async def scenario() -> None:
        app = App[None]()
        async with app.run_test() as pilot:
            await app.push_screen(screen)
            async with asyncio.timeout(5):
                while screen.query_one("#catalog-save", Button).disabled:
                    await pilot.pause()

            assert not screen.query_one("#catalog-status", Static).content

    asyncio.run(scenario())
