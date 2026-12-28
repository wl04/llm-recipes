"""The visible Enter action follows the current choice, not a competing command."""

import asyncio
from pathlib import Path

import pytest
from textual.widgets import Input, OptionList

from llm_recipes.application.contracts import Workspace
from llm_recipes.bootstrap import Launcher, launcher
from llm_recipes.tui.app import LauncherApp
from llm_recipes.tui.components.bar import ActionButton
from tests.instances.external import External, Hardware
from tests.instances.test_lifecycle import prepared, start
from tests.tui.navigation import select_workspace
from tests.tui.profiles.test_editor import ui
from tests.tui.shell.test_shell import PRINCIPAL, check_bar
from tests.tui.waits import wait_until

pytestmark = pytest.mark.layout


def primary(app: LauncherApp, caption: str) -> ActionButton:
    footer = check_bar(app).splitlines()[-1]
    assert footer.strip().startswith(f"Enter {caption}")
    assert footer.count("Enter ") == 1
    visible = [button for button in app.bar.buttons if button.display]
    assert [button for button in visible if button.has_class("-recommended")] == [visible[0]]
    return visible[0]


@pytest.mark.parametrize("size", PRINCIPAL)
def test_inventory_enter_opens_only_the_selected_target_by_keyboard_and_pointer(
    tmp_path: Path, size: tuple[int, int]
) -> None:
    external = External()
    backend, profile = prepared(tmp_path, external)
    start(backend, profile)
    effects = external.effects.copy()
    app = ui(backend)
    routes = {
        Workspace.PROFILES: ("View profile", "details"),
        Workspace.MODELS: ("View model", "details"),
        Workspace.RUNTIMES: ("View runtime", "details"),
        Workspace.INSTANCES: ("Logs", "logs"),
        Workspace.JOBS: ("Open job", "job"),
    }

    async def exercise() -> None:
        async with app.run_test(size=size) as pilot:
            for scope, (caption, destination) in routes.items():
                await select_workspace(pilot, app, scope)
                if scope == Workspace.RUNTIMES:
                    await pilot.press("down")
                target = app.table.target
                assert target is not None
                button = primary(app, caption)

                await pilot.press("enter")
                assert app.screen.id == destination
                await pilot.press("escape")
                await wait_until(pilot, lambda: not app.table.loading, "inventory return")
                assert app.table.has_focus
                assert app.table.target == target

                assert await pilot.click(button)
                assert app.screen.id == destination
                await pilot.press("escape")
                await wait_until(pilot, lambda: not app.table.loading, "button return")
                assert button.has_focus
                assert app.table.target == target
                assert external.effects == effects

    asyncio.run(exercise())


@pytest.fixture
def empty_library(tmp_path: Path) -> Launcher:
    backend = launcher(
        None, False, authority=tmp_path / "authority", host=Hardware(tmp_path), run=External()
    )
    backend.store.initialize()
    return backend


@pytest.mark.parametrize("size", PRINCIPAL)
def test_first_use_names_the_highlighted_choice_without_submitting_on_arrows(
    empty_library: Launcher, size: tuple[int, int]
) -> None:
    app = ui(empty_library)

    async def exercise() -> None:
        async with app.run_test(size=size) as pilot:
            await select_workspace(pilot, app, Workspace.PROFILES)
            primary(app, "Build a runtime")

            await pilot.press("down")
            assert app.first_use.has_focus
            button = primary(app, "Import a model")
            await pilot.press("?")
            menu = app.screen.query_one(OptionList)
            choice = menu.get_option("shell.import_gguf")
            assert "Enter" in str(choice.prompt)
            await pilot.press("escape")
            assert app.first_use.has_focus

            assert await pilot.click(button)
            assert app.screen.id == "import_gguf"
            assert isinstance(app.focused, Input)
            assert not empty_library.jobs.recent()

    asyncio.run(exercise())


def test_models_enter_opens_import_when_the_unfiltered_inventory_is_empty(
    empty_library: Launcher,
) -> None:
    app = ui(empty_library)

    async def exercise() -> None:
        async with app.run_test(size=(80, 24)) as pilot:
            await select_workspace(pilot, app, Workspace.MODELS)
            primary(app, "Import model")

            await pilot.press("enter")
            assert app.screen.id == "import_gguf"
            await pilot.press("escape")
            await wait_until(pilot, lambda: not app.table.loading, "models return")
            await pilot.press("/", "x", "enter")
            await wait_until(pilot, lambda: not app.table.loading, "filtered inventory")

            assert "Enter " not in check_bar(app).splitlines()[-1]
            await pilot.press("enter")
            assert len(app.screen_stack) == 1
            assert not empty_library.jobs.recent()

    asyncio.run(exercise())
