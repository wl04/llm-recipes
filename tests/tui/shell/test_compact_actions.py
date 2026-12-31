"""Compact action bars keep commands visible and expose Help through More."""

import asyncio
from pathlib import Path

import pytest
from textual.pilot import Pilot
from textual.widgets import OptionList

from llm_recipes.tui.app import LauncherApp
from tests.instances.external import External
from tests.instances.test_lifecycle import prepared
from tests.tui.profiles.test_editor import ui
from tests.tui.reviews.test_build_progress import running_build
from tests.tui.shell.test_shell import check_bar, rendered
from tests.tui.waits import wait_for_profile, wait_until


async def check_compact_help(app: LauncherApp, pilot: Pilot[None], owner: str) -> None:
    origin = app.screen
    focus = app.focused
    for key in ("question_mark", "ctrl+p"):
        await pilot.press(key)
        assert app.screen.id == "help"
        await pilot.press("escape")
        assert app.screen is origin
        assert app.focused is focus

    more = origin.query_one(f"#{owner}-more")
    assert await pilot.click(more)
    assert app.screen.id == "more"
    choices = rendered(app)
    assert "Help" in choices
    if owner == "review":
        assert "View installation" in choices
    menu = app.screen.query_one(OptionList)
    index = menu.get_option_index(f"{owner}.help")
    assert await pilot.click(menu, offset=(2, index - int(menu.scroll_y)))
    assert app.screen.id == "help"

    await pilot.press("escape")
    assert app.screen is origin
    assert app.focused is more


@pytest.mark.layout
def test_profiles_keep_start_and_help_accessible_when_prepared_at_minimum_size(
    tmp_path: Path,
) -> None:
    backend, profile = prepared(tmp_path, External())
    app = ui(backend)

    async def exercise() -> None:
        async with app.run_test(size=(80, 24)) as pilot:
            await wait_for_profile(pilot, app, profile.id, profile.revision)
            await wait_until(pilot, lambda: "Enter Start" in rendered(app), "Start decision")

            screen = check_bar(app)
            assert app.focused is app.table
            assert "Prepared" in screen
            assert "Runs until stopped" in rendered(app).splitlines()[-2]
            assert "Enter Start Local" in screen
            assert "Prepare…" not in screen
            assert "u Edit" in screen
            assert "Ctrl+O More" in screen
            if "? Help" in screen:
                assert await pilot.click("#shell-help")
                assert app.screen.id == "help"
                await pilot.press("escape")
                assert app.focused is app.screen.query_one("#shell-help")
            else:
                await check_compact_help(app, pilot, "shell")

    asyncio.run(exercise())


@pytest.mark.layout
def test_build_keeps_commands_and_offers_help_in_more_when_completed_at_minimum_size(
    tmp_path: Path,
) -> None:
    async def exercise() -> None:
        async with running_build(tmp_path, (80, 24)) as (app, pilot, finish, task):
            assert app.focused is app.screen.query_one("#build-releases")

            finish.set()
            await task
            await wait_until(pilot, lambda: "Succeeded" in rendered(app), "build receipt")

            screen = check_bar(app)
            assert app.focused is app.screen.query_one("#build-releases")
            assert "Succeeded" in screen
            assert "Esc Back" not in screen
            assert "Enter Done" not in screen
            assert "j View job" in screen
            assert "s Details" in screen
            assert "Ctrl+O More" in screen
            await pilot.press("?")
            assert app.screen.id == "help"
            await pilot.press("escape", "ctrl+o")
            assert app.screen.id == "more"
            assert "View installation" in rendered(app)

    asyncio.run(exercise())
