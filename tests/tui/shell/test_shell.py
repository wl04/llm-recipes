import asyncio
from xml.etree import ElementTree

import pytest
from rich.cells import cell_len
from textual.app import App
from textual.widgets import DataTable, Input, TabbedContent

from llm_recipes.application.contracts import Row, Snapshot, Workspace
from llm_recipes.tui.app import LauncherApp
from llm_recipes.tui.components.bar import ActionBar, ActionButton
from llm_recipes.tui.navigation.registry import lookup
from tests.contracts.test_interfaces import Inventory

PRINCIPAL = [(120, 30), (80, 24)]
BREAKPOINTS = [(100, 26), (110, 28), (160, 45)]


class Catalog(Inventory):
    def __init__(self) -> None:
        self.rows: tuple[Row, ...] = (
            Row("a", "1", "Café [red]界", "ready", "Available"),
            Row("b", "2", "Beta", "running", "9999999 / 10000000", (("value", "exact"),)),
        )
        self.store = "store"
        self.calls: list[Workspace] = []

    def observe(self, scope: Workspace, subject: str = "") -> Snapshot:
        assert not subject
        self.calls.append(scope)
        return Snapshot(scope, self.store, "1", 5, self.rows)


def rendered(app: App[None]) -> str:
    return screen_text(app.export_screenshot())


def screen_text(snapshot: str) -> str:
    svg = ElementTree.fromstring(snapshot)
    nodes = svg.iter("{http://www.w3.org/2000/svg}text")
    return "".join(node.text or "" for node in nodes).replace("\xa0", " ")


def check_bar(app: App[None], *, snapshot: str | None = None) -> str:
    bar = app.screen.query_one(ActionBar)
    assert bar.region.height == 2
    screen = rendered(app) if snapshot is None else screen_text(snapshot)
    for button in bar.buttons:
        if button.display:
            assert button.region.height == 1
            assert button.content_size.width >= cell_len(button.item.label) + 2
            assert bar.content_region.contains_region(button.region)
            x, y = button.region.center
            assert app.get_widget_at(int(x), int(y))[0] is button
            assert button.item.label in screen
    return screen


@pytest.mark.layout
@pytest.mark.parametrize("size", [*PRINCIPAL, *BREAKPOINTS])
def test_tabs_render_all_inventories_without_horizontal_scroll_at_supported_sizes(
    size: tuple[int, int],
) -> None:
    async def run() -> None:
        catalog = Catalog()
        app = LauncherApp(catalog)
        async with app.run_test(size=size) as pilot:
            tabs = app.query_one(TabbedContent)
            assert tabs.active == "profiles"
            for scope in Workspace:
                await pilot.click(tabs.get_tab(scope))
                await app.workers.wait_for_complete()
                await pilot.pause()

                assert tabs.active == scope
                assert catalog.calls[-1] == scope
                table = tabs.get_pane(scope).query_one(DataTable)
                assert table.max_scroll_x == 0
                screen = check_bar(app)
                assert "9999999 / 10000000" in screen
                assert "[red]" in screen
                assert ("Revision" in screen) == (size[0] >= 120)

    asyncio.run(run())


@pytest.mark.parametrize("size", PRINCIPAL)
def test_details_restore_exact_key_or_show_loss_when_observation_changes(
    size: tuple[int, int],
) -> None:
    async def run() -> None:
        catalog = Catalog()
        app = LauncherApp(catalog)
        async with app.run_test(size=size) as pilot:
            await pilot.press("down", "enter")
            assert app.screen.id == "details"
            assert "exact" in check_bar(app)
            before = list(catalog.calls)
            await pilot.press("r", "question_mark", "alt+2")
            await pilot.click(offset=(3, size[1] - 1))
            assert app.screen.id == "details"
            assert catalog.calls == before
            catalog.rows = tuple(reversed(catalog.rows))
            await pilot.click("#details-back")
            await pilot.press("alt+3", "alt+1")
            await pilot.click("#shell-details")
            assert "exact" in rendered(app)
            catalog.store = "replacement"

            await pilot.press("escape", "enter")

            assert len(app.screen_stack) == 1
            assert "unavailable" in rendered(app)
            assert app.query_one("#shell-details", ActionButton).disabled
            assert app.focused is app.table

    asyncio.run(run())


@pytest.mark.layout
@pytest.mark.parametrize("size", PRINCIPAL)
def test_filter_retains_draft_and_blocks_covered_actions_during_resize(
    size: tuple[int, int],
) -> None:
    async def run() -> None:
        catalog = Catalog()
        app = LauncherApp(catalog)
        async with app.run_test(size=size) as pilot:
            await pilot.click("#shell-filter")
            await pilot.press("r", "question_mark", "m")
            editor = app.screen.query_one(Input)
            assert editor.value == "r?m"
            check_bar(app)
            for width, height in [(79, 24), (80, 23), (60, 20)]:
                await pilot.resize_terminal(width, height)
                assert app.screen.id == "guard"
                screen = rendered(app)
                assert "80\u00d724" in screen
                assert "120\u00d730" in screen
                assert f"{width}\u00d7{height}" in screen
                await pilot.press("r", "escape", "alt+3", "enter")
                await pilot.click(offset=(3, height - 1))
                assert len(app.screen_stack) == 3
                await pilot.resize_terminal(*size)
                assert app.focused is editor
                assert editor.value == "r?m"
            await pilot.press("enter")
            assert "No matches" in rendered(app)
            await pilot.press(lookup("shell.filter").binding, "ctrl+a", "ctrl+k", "enter")
            assert "Beta" in rendered(app)

    asyncio.run(run())
