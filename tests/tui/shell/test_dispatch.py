import asyncio

import pytest
from textual.widgets import OptionList

from llm_recipes.application.contracts import Workspace
from llm_recipes.tui.app import LauncherApp
from llm_recipes.tui.navigation.controls import ControlsOrigin, ControlsOverlay
from llm_recipes.tui.navigation.dialogs import Result
from llm_recipes.tui.navigation.registry import ACTIONS, Context, Placement
from tests.contracts.test_interfaces import Inventory
from tests.tui.navigation import select_workspace
from tests.tui.shell.test_shell import PRINCIPAL, Catalog, check_bar, rendered
from tests.tui.waits import wait_until


@pytest.mark.parametrize("size", PRINCIPAL)
def test_dispatch_focuses_each_workspace_when_tabs_used_by_keyboard(size: tuple[int, int]) -> None:
    async def run() -> None:
        catalog = Catalog()
        app = LauncherApp(catalog)
        async with app.run_test(size=size) as pilot:
            await wait_until(pilot, lambda: app.focused is app.table, "initial inventory")
            await pilot.press("shift+tab")
            for workspace in (*tuple(Workspace)[1:], Workspace.PROFILES):
                await pilot.press("right")
                await wait_until(pilot, lambda: not app.table.loading, "inventory ready")
                assert app.tabs.active == workspace
                assert app.focused is app.table
                await pilot.press("down")
                assert app.table.selected == catalog.rows[1]

            await pilot.press("left", "left")
            assert app.tabs.active == Workspace.INSTANCES
            assert app.focused is app.table
            assert app.table.selected == catalog.rows[1]

    asyncio.run(run())


@pytest.mark.parametrize("size", PRINCIPAL)
@pytest.mark.parametrize(("key", "screen"), [("ctrl+o", "more"), ("ctrl+p", "help")])
def test_controls_show_the_origin_and_restore_selection_from_profiles(
    size: tuple[int, int], key: str, screen: str
) -> None:
    async def run() -> None:
        app = LauncherApp(Catalog())
        async with app.run_test(size=size) as pilot:
            await pilot.press("down")
            selected = app.table.selected
            focus = app.focused

            await pilot.press(key)

            assert app.screen.id == screen
            text = " ".join(rendered(app).split())
            assert "Beta" in text
            assert "running" in text.lower()

            await pilot.press("escape")

            assert app.focused is focus
            assert app.table.selected == selected

    asyncio.run(run())


@pytest.mark.parametrize("size", PRINCIPAL)
def test_help_leaves_commands_inert_and_restores_pointer_focus(size: tuple[int, int]) -> None:
    async def run() -> None:
        catalog = Catalog()
        app = LauncherApp(catalog)
        async with app.run_test(size=size) as pilot:
            await pilot.press("down")
            await pilot.click("#shell-help")
            assert app.screen.id == "help"
            assert "Esc Close help" in check_bar(app)
            assert "View profile" in rendered(app)
            previous = len(catalog.calls)
            menu = app.screen.query_one(OptionList)

            await pilot.click(menu, offset=(2, menu.get_option_index("shell.details")))
            await pilot.press("enter", "r", "ctrl+q", "ctrl+o")
            assert not await pilot.click(app.tabs.get_tab(Workspace.INSTANCES))

            assert app.screen.id == "help"
            assert len(catalog.calls) == previous
            await pilot.press("escape")
            assert app.table.scope == Workspace.PROFILES
            assert app.focused is app.query_one("#shell-help")

    asyncio.run(run())


@pytest.mark.parametrize("size", PRINCIPAL)
def test_help_restores_filter_focus_and_caret_when_opened_during_typing(
    size: tuple[int, int],
) -> None:
    async def run() -> None:
        app = LauncherApp(Catalog())
        async with app.run_test(size=size) as pilot:
            await pilot.press("slash", "m", "question_mark", "r", "shift+left")
            field = app.filters[Workspace.PROFILES]
            assert app.focused is field
            assert field.value == "m?r"
            selection = field.selection

            await pilot.press("ctrl+p")
            assert app.screen.id == "help"
            await pilot.press("enter", "escape")

            assert app.focused is field
            assert field.value == "m?r"
            assert field.selection == selection
            assert not app.table.filter_text

    asyncio.run(run())


@pytest.mark.parametrize("size", PRINCIPAL)
def test_more_refreshes_once_when_selected_across_the_full_hit_target(
    size: tuple[int, int],
) -> None:
    async def run() -> None:
        catalog = Catalog()
        app = LauncherApp(catalog)
        async with app.run_test(size=size) as pilot:
            overflow = {item.id for item in app.bar.layout_result.overflow}
            shown = {button.item.id for button in app.bar.buttons if button.display}
            previous = len(catalog.calls)

            await pilot.press("ctrl+o")
            menu = app.screen.query_one(OptionList)
            ids = {menu.get_option_at_index(index).id for index in range(menu.option_count)}
            assert ids == overflow
            assert ids.isdisjoint(shown)
            index = menu.get_option_index("shell.refresh")
            assert await pilot.click(menu, offset=(menu.content_size.width - 3, index))

            assert len(catalog.calls) == previous + 1
            assert app.focused is app.table
            await pilot.press("r")
            assert len(catalog.calls) == previous + 2

    asyncio.run(run())


@pytest.mark.parametrize("pointer", [False, True], ids=["keyboard", "pointer"])
def test_more_returns_each_declared_overflow_action_when_selected(pointer: bool) -> None:
    async def run() -> None:
        app = LauncherApp(Catalog())
        selected: list[Result | None] = []
        async with app.run_test(size=(80, 24)) as pilot:
            for item in ACTIONS:
                if item.placement != Placement.OVERFLOW:
                    continue
                context = Context(item.owner, actions=(item.id.removeprefix(f"{item.owner}."),))
                await app.push_screen(
                    ControlsOverlay(
                        "more", ControlsOrigin("Test target", "Ready"), context, overflow=(item,)
                    ),
                    selected.append,
                )
                await pilot.pause()

                if pointer:
                    assert await pilot.click(OptionList, offset=(2, 0))
                else:
                    await pilot.press("enter")

                assert selected.pop() == Result(item)

    asyncio.run(run())


@pytest.mark.parametrize("size", PRINCIPAL)
def test_more_requests_safe_quit_from_pointer_and_keyboard(size: tuple[int, int]) -> None:
    async def run() -> None:
        app = LauncherApp(Catalog())
        async with app.run_test(size=size) as pilot:
            await wait_until(pilot, lambda: app.table.selected is not None, "profile selection")
            assert await pilot.click("#shell-more")
            assert app.screen.id == "more"
            check_bar(app)
            menu = app.screen.query_one(OptionList)
            await pilot.click(menu, offset=(2, menu.get_option_index("shell.quit")))
            assert app.screen.id == "quit"
            assert "Quit will not cancel work" in " ".join(rendered(app).split())
            assert app.focused is app.screen.query_one("#quit-back")
            assert "Esc Stay" in check_bar(app)
            assert "Quit launcher" in check_bar(app)
            await pilot.press("enter")
            assert len(app.screen_stack) == 1
            await pilot.press("ctrl+o")
            menu = app.screen.query_one(OptionList)
            menu.highlighted = menu.get_option_index("shell.quit")
            await pilot.press("enter")
            assert app.screen.id == "quit"
            await pilot.click("#quit-back")
            await pilot.press("ctrl+q")
            assert app.screen.id == "quit"
            await pilot.click("#quit-confirm")
            assert not app.is_running

    asyncio.run(run())


@pytest.mark.parametrize("size", PRINCIPAL)
def test_controls_explain_details_without_executing_when_inspection_denied(
    size: tuple[int, int],
) -> None:
    async def run() -> None:
        app = LauncherApp(Inventory())
        async with app.run_test(size=size) as pilot:
            await select_workspace(pilot, app, Workspace.INSTANCES)
            await pilot.press("enter")
            assert "denied" in rendered(app)
            assert "No instances" not in rendered(app)
            assert app.check_action("invoke", ("shell.details",)) is None

            await pilot.press("question_mark")

            assert app.check_action("invoke", ("shell.details",)) is False
            menu = app.screen.query_one(OptionList)
            index = menu.get_option_index("shell.details")
            await pilot.press("home")
            while menu.highlighted != index:
                await pilot.press("down")
                assert menu.highlighted is not None
                assert menu.highlighted <= index
            assert "Disabled: Inspection unavailable: denied" in rendered(app)
            await pilot.press("enter")
            assert app.screen.id == "help"
            assert await pilot.click(menu, offset=(2, index - int(menu.scroll_y)))
            assert menu.highlighted == index
            assert "Disabled: Inspection unavailable: denied" in rendered(app)
            assert app.screen.id == "help"
            await pilot.click("#help-back")
            assert app.table.scope == Workspace.INSTANCES

    asyncio.run(run())
