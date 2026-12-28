import asyncio
from xml.etree import ElementTree

import pytest
from rich.cells import cell_len
from textual.app import App
from textual.containers import VerticalScroll
from textual.pilot import Pilot
from textual.widgets import DataTable, Input, OptionList, TabbedContent

from llm_recipes.application.contracts import Row, Snapshot, Workspace
from llm_recipes.tui.app import LauncherApp
from llm_recipes.tui.components.bar import ActionBar, ActionButton
from llm_recipes.tui.navigation.registry import Placement, lookup
from tests.contracts.test_interfaces import Inventory
from tests.tui.navigation import select_workspace
from tests.tui.waits import wait_until

PRINCIPAL = [(120, 30), (80, 24)]
BREAKPOINTS = [(160, 45)]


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


def check_review_recommendation(app: LauncherApp, selector: str) -> None:
    """Check that the primary key keeps its contrast and only Back shows focus."""
    screen = app.screen
    assert app.focused is screen.query_one("#review-back")
    button = screen.query_one(selector).region
    key = screen.get_style_at(button.x + 2, button.y)
    label = screen.get_style_at(button.x + 4, button.y)
    assert key.color == label.color
    assert label.bold
    assert not label.reverse
    if app.no_color:
        back = screen.query_one("#review-back").region
        assert screen.get_style_at(back.x + 2, back.y).reverse


def check_bar(app: App[None], *, snapshot: str | None = None) -> str:
    bar = app.screen.query_one(ActionBar)
    assert bar.region.height == 2
    screen = rendered(app) if snapshot is None else screen_text(snapshot)
    for button in bar.buttons:
        if button.display:
            assert button.region.height == 1
            caption = button.item.caption_for(bar.context)
            if (
                caption.startswith("Enter ")
                and app.focused is not button
                and (
                    button.disabled
                    or not isinstance(app.focused, (DataTable, OptionList, Input))
                    or (isinstance(app.focused, Input) and bar.context.owner != "filter")
                )
            ):
                caption = button.item.label_for(bar.context)
            if caption == "? Help" and isinstance(app.focused, Input):
                caption = "Ctrl+P Help"
            if (
                isinstance(app.focused, Input)
                and bar.context.recovery_view
                and button.item.command
                in ("job_attention", "job_check", "job_previous", "job_next")
            ):
                caption = button.item.label_for(bar.context)
            if button.item.enter_when_focused and app.focused is button:
                caption = f"Enter {button.item.label}"
            assert button.content_size.width >= cell_len(caption) + 2
            assert bar.content_region.contains_region(button.region)
            x, y = button.region.center
            assert app.get_widget_at(int(x), int(y))[0] is button
            assert caption in screen
    return screen


async def click_action(pilot: Pilot[None], selector: str) -> bool:
    screen = pilot.app.screen
    button = screen.query_one(selector, ActionButton)
    if button.display:
        return await pilot.click(button)

    bar = screen.query_one(ActionBar)
    assert button.item in bar.layout_result.overflow
    more = next(button for button in bar.buttons if button.item.placement == Placement.MORE)
    assert await pilot.click(more)
    menu = pilot.app.screen.query_one(OptionList)
    index = menu.get_option_index(button.item.id)
    menu.highlighted = index
    await pilot.pause()
    return await pilot.click(menu, offset=(2, index - int(menu.scroll_y)))


@pytest.mark.layout
@pytest.mark.parametrize("size", [*PRINCIPAL, *BREAKPOINTS])
def test_inventory_keeps_state_and_actions_visible_with_a_long_wide_label(
    size: tuple[int, int],
) -> None:
    async def run() -> None:
        catalog = Catalog()
        catalog.rows = (Row("wide", "3", "Atlas " + "界" * 120, "Needs an image"),)
        app = LauncherApp(catalog)
        async with app.run_test(size=size) as pilot:
            await app.workers.wait_for_complete()
            await pilot.pause()

            screen = check_bar(app)
            assert "Atlas" in screen
            assert "Needs an image" in screen
            assert app.table.max_scroll_x == 0
            assert await pilot.click("#shell-details")
            assert "Key: wide" in rendered(app)

    asyncio.run(run())


@pytest.mark.layout
@pytest.mark.parametrize("scope", list(Workspace))
def test_workspace_fills_both_panes_and_keeps_the_last_row_selected_on_resize(
    scope: Workspace,
) -> None:
    catalog = Catalog()
    catalog.rows = tuple(Row(str(i), "1", f"Item {i:02}", "Ready") for i in range(80))
    app = LauncherApp(catalog)

    async def run() -> None:
        async with app.run_test(size=(80, 24)) as pilot:
            await select_workspace(pilot, app, scope)
            frame = app.frames[scope]
            table = app.table
            await pilot.press("ctrl+end")
            visible = 0

            for size in [(80, 24), (80, 45), (120, 30), (160, 45), (216, 56)]:
                await pilot.resize_terminal(*size)
                await pilot.pause()

                inventory = frame.inventory.region
                summary = frame.summary.region
                assert inventory.y == frame.heading.region.bottom
                assert summary.bottom == app.bar.region.y - 1
                if size[0] < 120:
                    assert inventory.bottom + 1 == summary.y
                    if size[1] == 45:
                        assert abs(summary.height - inventory.height) <= 1
                else:
                    assert inventory.right < summary.x
                    assert inventory.y == summary.y
                    assert inventory.bottom == summary.bottom
                assert app.focused is table
                assert table.selected == catalog.rows[-1]
                assert table.scroll_y == table.max_scroll_y > 0
                screen = check_bar(app)
                count = sum(row.label in screen for row in catalog.rows)
                assert count > visible
                visible = count
                if size in PRINCIPAL:
                    area = table.scrollable_content_region
                    assert await pilot.click(offset=(area.x + 2, area.bottom - 2))
                    assert table.selected == catalog.rows[-2]
                    await pilot.press("down")
                    assert table.selected == catalog.rows[-1]

            await pilot.press("slash", "i", "t", "left")
            await pilot.resize_terminal(80, 24)
            await pilot.pause()

            assert app.focused is frame.field
            assert frame.field.value == "it"
            assert frame.field.cursor_position == 1
            assert table.selected == catalog.rows[-1]
            assert table.scroll_y == table.max_scroll_y > 0
            assert "Item 78" in check_bar(app)

    asyncio.run(run())


@pytest.mark.layout
def test_workspace_reflows_selected_details_without_losing_focus_on_resize() -> None:
    async def run() -> None:
        catalog = Catalog()
        app = LauncherApp(catalog)
        async with app.run_test(size=(80, 24)) as pilot:
            await pilot.press("down")
            table = app.table
            summary = app.frames[Workspace.PROFILES].body
            assert summary.region.y >= table.region.bottom

            for size in [*BREAKPOINTS, *PRINCIPAL]:
                await pilot.resize_terminal(*size)
                await pilot.pause()

                if size[0] == 80:
                    assert summary.region.y >= table.region.bottom
                else:
                    assert summary.region.x >= table.region.right
                assert app.focused is table
                assert table.selected == catalog.rows[1]
                screen = check_bar(app)
                assert "Beta" in screen
                assert "9999999 / 10000000" in screen
                assert table.max_scroll_x == 0

    asyncio.run(run())


@pytest.mark.layout
@pytest.mark.parametrize("size", PRINCIPAL)
def test_summary_preserves_same_target_scroll_and_resets_for_new_selection(
    size: tuple[int, int],
) -> None:
    async def run() -> None:
        catalog = Catalog()
        catalog.rows = tuple(
            Row(key, "1", label, "Blocked", f"{label} next action. " + "Review prerequisite. " * 80)
            for key, label in (("a", "Atlas"), ("b", "Beta"))
        )
        app = LauncherApp(catalog)
        async with app.run_test(size=size) as pilot:
            await app.workers.wait_for_complete()
            summary = app.query_one("TabPane#profiles .summary", VerticalScroll)
            await pilot.press("tab", "end")
            scroll = summary.scroll_y
            assert scroll > 0

            await pilot.press("r")
            await app.workers.wait_for_complete()
            await pilot.pause()
            assert summary.scroll_y == scroll

            assert await pilot.click(app.table, offset=(2, 3 if size == (120, 30) else 2))
            assert app.table.selected == catalog.rows[1]
            assert "Beta next action" in rendered(app)
            assert summary.scroll_y == 0

    asyncio.run(run())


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
                assert tabs.query_one("Tabs").region.height == 1
                assert catalog.calls[-1] == scope
                table = tabs.get_pane(scope).query_one(DataTable)
                assert table.max_scroll_x == 0
                screen = check_bar(app)
                assert "[red]" in screen
                assert "Beta" in screen
                assert app.focused is table
                await pilot.press("down")
                assert app.table.selected == catalog.rows[1]
                await pilot.press("/", "b", "e", "t", "a", "enter")
                assert app.table.filter_text == "beta"
                assert app.table.selected == catalog.rows[1]
                await pilot.press("r")
                await app.workers.wait_for_complete()
                await pilot.pause()
                assert app.table.selected == catalog.rows[1]
                assert await click_action(pilot, "#shell-details")
                assert app.screen.id == "details"
                assert "exact" in check_bar(app)
                await pilot.press("escape")
                assert app.table.selected == catalog.rows[1]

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
            await pilot.press("r", "question_mark")
            await pilot.click(offset=(3, size[1] - 1))
            assert app.screen.id == "details"
            assert catalog.calls == before
            catalog.rows = tuple(reversed(catalog.rows))
            await pilot.click("#details-back")
            await select_workspace(pilot, app, Workspace.RUNTIMES)
            await select_workspace(pilot, app, Workspace.PROFILES)
            await pilot.click("#shell-details")
            assert "exact" in rendered(app)
            catalog.store = "replacement"

            await pilot.press("escape", "enter")

            assert len(app.screen_stack) == 1
            assert "unavailable" in rendered(app)
            assert app.query_one("#shell-details", ActionButton).disabled
            assert app.focused is app.table

    asyncio.run(run())


@pytest.mark.parametrize("size", PRINCIPAL)
def test_filter_restores_exact_selection_after_clearing_an_empty_match(
    size: tuple[int, int],
) -> None:
    async def run() -> None:
        catalog = Catalog()
        app = LauncherApp(catalog)
        async with app.run_test(size=size) as pilot:
            await pilot.press("down", "/", "z", "enter")
            assert app.table.selected is None
            assert "No matches" in check_bar(app)
            await pilot.press("enter")
            await select_workspace(pilot, app, Workspace.MODELS)
            await select_workspace(pilot, app, Workspace.PROFILES)
            assert "No matches" in rendered(app)

            await pilot.press("/", "x", "escape")
            assert app.table.filter_text == "z"
            await pilot.press("/", "ctrl+a", "ctrl+k")
            await pilot.click("#filter-apply")

            assert app.table.selected == catalog.rows[1]
            assert app.focused is app.table
            await pilot.press("enter")
            assert app.screen.id == "details"
            assert "exact" in rendered(app)

    asyncio.run(run())


@pytest.mark.layout
def test_profiles_reflow_selected_facts_after_narrowing_the_workspace() -> None:
    catalog = Catalog()
    catalog.rows = (
        Row(
            "a",
            "1",
            "Desk",
            "Prepared",
            "Atlas / Strata",
            (("service", "127.0.0.1:8080 / desk"), ("verification", "No evidence")),
        ),
    )
    app = LauncherApp(catalog)

    async def exercise() -> None:
        async with app.run_test(size=(120, 30)) as pilot:
            await app.workers.wait_for_complete()
            await pilot.pause()
            assert "loopback" in rendered(app)

            await pilot.resize_terminal(80, 24)

            assert "loopback" in rendered(app)
            assert app.frames[Workspace.PROFILES].summary.max_scroll_y == 0

    asyncio.run(exercise())


@pytest.mark.layout
def test_profiles_space_ten_items_when_nineteen_lines_fit_exactly() -> None:
    async def run() -> None:
        catalog = Catalog()
        catalog.rows = tuple(Row(str(i), "1", f"Profile {i}", "ready") for i in range(10))
        app = LauncherApp(catalog)
        async with app.run_test(size=(120, 31)) as pilot:
            await wait_until(pilot, lambda: "Profile 9" in rendered(app), "profile inventory")

            assert await pilot.click(app.table, offset=(3, 19))
            assert app.table.selected == catalog.rows[9]
            assert app.table.max_scroll_y == 0

    asyncio.run(run())


@pytest.mark.layout
def test_profiles_show_all_rows_when_separators_would_force_scrolling() -> None:
    async def run() -> None:
        catalog = Catalog()
        catalog.rows = tuple(Row(str(i), "1", f"Profile {i}", "ready") for i in range(10))
        app = LauncherApp(catalog)
        async with app.run_test(size=(120, 30)) as pilot:
            await wait_until(pilot, lambda: app.table.row_count == 10, "profile inventory")

            assert "Profile 9" in rendered(app)
            assert app.table.max_scroll_y == 0
            assert await pilot.click(app.table, offset=(3, 10))
            assert app.table.selected == catalog.rows[9]

    asyncio.run(run())


@pytest.mark.layout
def test_profiles_keep_selection_when_spacing_changes_at_the_height_threshold() -> None:
    async def run() -> None:
        catalog = Catalog()
        app = LauncherApp(catalog)
        async with app.run_test(size=(120, 29)) as pilot:
            await wait_until(pilot, lambda: "Beta" in rendered(app), "profiles")
            assert await pilot.click(app.table, offset=(3, 2))
            assert app.table.selected == catalog.rows[1]

            await pilot.resize_terminal(120, 30)

            assert app.table.selected == catalog.rows[1]
            assert await pilot.click(app.table, offset=(3, 2))
            assert app.table.selected == catalog.rows[1]
            assert await pilot.click(app.table, offset=(3, 1))
            assert app.table.selected == catalog.rows[0]
            await pilot.press("down")
            assert app.table.selected == catalog.rows[1]
            await pilot.resize_terminal(120, 29)
            assert app.table.selected == catalog.rows[1]
            assert len(app.screen_stack) == 1

    asyncio.run(run())


@pytest.mark.parametrize("size", PRINCIPAL)
def test_inventory_click_only_selects_and_marks_identity_when_focus_moves(
    size: tuple[int, int],
) -> None:
    async def run() -> None:
        catalog = Catalog()
        app = LauncherApp(catalog)
        async with app.run_test(size=size) as pilot:
            await wait_until(pilot, lambda: "Beta" in rendered(app), "profiles")
            second = (3, 3 if size == (120, 30) else 2)
            assert await pilot.click(app.table, offset=second)
            assert await pilot.click(app.table, offset=second)
            assert len(app.screen_stack) == 1
            assert app.table.selected == catalog.rows[1]
            assert "Selected" not in rendered(app)

            await pilot.press("tab")

            assert "Selected" in check_bar(app)
            assert "Beta" in rendered(app)
            await pilot.click("#shell-details")
            assert "Key: b" in rendered(app)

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
            assert len(app.screen_stack) == 1
            assert editor.region.bottom <= app.table.region.y
            assert "Beta" in rendered(app)
            await pilot.press("left")
            check_bar(app)
            for width, height in [(79, 24), (80, 23), (60, 20)]:
                await pilot.resize_terminal(width, height)
                assert app.screen.id == "guard"
                screen = rendered(app)
                assert "80\u00d724" in screen
                assert "120\u00d730" in screen
                assert f"{width}\u00d7{height}" in screen
                await pilot.press("r", "escape", "enter")
                await pilot.click(offset=(3, height - 1))
                assert len(app.screen_stack) == 2
                await pilot.resize_terminal(*size)
                assert app.focused is editor
                assert editor.value == "r?m"
                assert editor.cursor_position == 2
            await pilot.press("enter")
            assert "No matches" in rendered(app)
            await pilot.press(lookup("shell.filter").binding, "ctrl+a", "ctrl+k", "enter")
            assert "Beta" in rendered(app)

    asyncio.run(run())
