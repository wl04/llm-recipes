"""Shared workspace chrome and focus-aware keyboard hints."""

import asyncio
from pathlib import Path

import pytest
from textual.widgets import Input, OptionList, Tabs

from llm_recipes.application.contracts import Row, Workspace
from llm_recipes.bootstrap import launcher
from llm_recipes.tui.app import LauncherApp
from llm_recipes.tui.components.bar import ActionBar
from tests.instances.external import External, Hardware
from tests.tui.navigation import focus_control, select_workspace
from tests.tui.reviews.test_proposal_c import caption_cell
from tests.tui.shell.test_shell import PRINCIPAL, Catalog, check_bar, rendered
from tests.tui.waits import wait_until


@pytest.mark.layout
@pytest.mark.parametrize(
    ("size", "margin", "theme", "key_color"),
    [
        ((80, 24), 2, "textual-dark", "#a5cdfb"),
        ((120, 30), 4, "textual-light", "#144b83"),
        ((160, 45), 8, "textual-dark", "#a5cdfb"),
    ],
)
def test_workspace_keeps_tabs_and_shortcuts_aligned_when_switching_inventory(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    size: tuple[int, int],
    margin: int,
    theme: str,
    key_color: str,
) -> None:
    monkeypatch.delenv("NO_COLOR", raising=False)
    backend = launcher(
        None, False, authority=tmp_path / "authority", host=Hardware(tmp_path), run=External()
    )
    backend.store.initialize()
    app = LauncherApp(
        backend,
        operations=backend.operations(spawn=lambda *_: None),
        recovery=backend.job_recovery(),
        profiles=backend.editor(),
        runtimes=backend.runtimes(),
        instances=backend.instances(),
    )
    app.theme = theme

    async def exercise() -> None:
        async with app.run_test(size=size) as pilot:
            for workspace in Workspace:
                await select_workspace(pilot, app, workspace)
                await pilot.pause()

                text = check_bar(app)
                assert "Resize to continue" not in text
                bar = app.screen.query_one(ActionBar)
                tabs = app.screen.query_one(Tabs) if workspace == Workspace.RUNTIMES else app.tabs
                profiles = tabs.get_tab("profiles")
                assert profiles is not None
                assert profiles.region.x == margin
                assert min(b.region.x for b in bar.buttons if b.display) == margin
                menu = "#review-more" if workspace == Workspace.RUNTIMES else "#shell-more"
                more = bar.query_one(menu)
                assert more.display
                assert "Ctrl+O More" in text
                assert "More…" not in text
                x, y = more.region.x + 2, more.region.y
                key = app.screen.get_style_at(x, y)
                label = app.screen.get_style_at(x + 7, y)
                assert key.color
                assert key.color.get_truecolor().hex == key_color
                assert key.bold
                assert not label.bold
                assert not label.underline
                if workspace == Workspace.JOBS:
                    assert "Check submission" not in text
                    assert "Needs attention" in text
                    await pilot.press("ctrl+o")
                    assert app.screen.id == "more"
                    options = {row.id for row in app.screen.query_one(OptionList).options}
                    assert "shell.job_lookup" in options
                    assert "shell.job_acknowledge" not in options
                    assert "shell.job_abandon" not in options
                    await pilot.press("escape")
                    await pilot.press("ctrl+l", "a", "b", "ctrl+a")
                    field = app.focused
                    assert isinstance(field, Input)
                    assert field.value == "ab"
                    assert field.cursor_position == 0
                    assert "Ctrl+A Needs attention" not in rendered(app)
                    assert "Needs attention" in rendered(app)
                    await focus_control(pilot, app.query_one("#shell-job_attention"))
                    assert "Ctrl+A Needs attention" in check_bar(app)

    asyncio.run(exercise())


@pytest.mark.layout
@pytest.mark.parametrize("workspace", list(Workspace))
@pytest.mark.parametrize("size", PRINCIPAL)
def test_inventory_keeps_only_the_selected_row_bold_when_focus_moves_to_tabs(
    workspace: Workspace, size: tuple[int, int]
) -> None:
    catalog = Catalog()
    catalog.rows = (
        Row("a", "1", "Alpha", "Ready", "Available"),
        Row("b", "2", "Beta", "Running", "Starting"),
    )
    app = LauncherApp(catalog)

    async def exercise() -> None:
        async with app.run_test(size=size) as pilot:
            await select_workspace(pilot, app, workspace)
            await pilot.press("down")
            await focus_control(pilot, app.tabs.query_one(Tabs))
            await pilot.resize_terminal(*(PRINCIPAL[1] if size == PRINCIPAL[0] else PRINCIPAL[0]))
            assert isinstance(app.focused, Tabs)
            assert app.table.selected == catalog.rows[1]
            svg = app.export_screenshot()

            for selected_text in ("Beta", "Running"):
                point = caption_cell(svg, selected_text, app.table.region)
                assert app.screen.get_style_at(*point).bold
            point = caption_cell(svg, "Alpha", app.table.region)
            assert not app.screen.get_style_at(*point).bold

    asyncio.run(exercise())


@pytest.mark.layout
@pytest.mark.parametrize("size", PRINCIPAL)
def test_filter_shows_available_keys_when_focus_moves(size: tuple[int, int]) -> None:
    app = LauncherApp(Catalog())

    async def exercise() -> None:
        async with app.run_test(size=size) as pilot:
            await select_workspace(pilot, app, Workspace.PROFILES)
            await pilot.press("slash")
            field = app.focused
            assert isinstance(field, Input)
            assert "Ctrl+P Help" in check_bar(app)
            await pilot.press("question_mark")
            assert field.value == "?"
            await pilot.press("ctrl+p")
            assert app.screen.id == "help"
            assert "^ means Ctrl" not in rendered(app)
            await pilot.press("escape")
            await wait_until(pilot, lambda: app.focused is field, "filter focus")
            await focus_control(pilot, app.query_one("#filter-back"))
            assert app.focused is app.query_one("#filter-back")
            assert "Enter Apply" not in check_bar(app)
            assert "> Esc" not in rendered(app)
            await focus_control(pilot, field)
            assert "Enter Apply" in check_bar(app)

    asyncio.run(exercise())


@pytest.mark.layout
@pytest.mark.parametrize("key", ["ctrl+o", "question_mark"])
def test_menu_colors_shortcuts_without_overriding_selected_text(
    key: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv("NO_COLOR", raising=False)
    app = LauncherApp(Catalog())
    app.theme = "textual-dark"

    async def exercise() -> None:
        async with app.run_test(size=(120, 30)) as pilot:
            await select_workspace(pilot, app, Workspace.PROFILES)
            await pilot.press(key)
            menu = app.screen.query_one(OptionList)
            menu.highlighted = menu.get_option_index("shell.quit")
            await pilot.pause()
            svg = app.export_screenshot()
            point = caption_cell(svg, "Ctrl+Q", menu.region)
            label = caption_cell(svg, "Quit", menu.region)
            assert app.screen.get_style_at(*point).color == app.screen.get_style_at(*label).color

            await pilot.press("up")

            point = caption_cell(app.export_screenshot(), "Ctrl+Q", menu.region)
            style = app.screen.get_style_at(*point)
            assert style.bold
            assert style.color
            assert style.color.get_truecolor().hex == "#a5cdfb"

    asyncio.run(exercise())


@pytest.mark.layout
@pytest.mark.parametrize("theme", ["textual-dark", "textual-light"])
def test_help_paints_inert_group_headings_with_normal_contrast(
    theme: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv("NO_COLOR", raising=False)

    async def exercise() -> None:
        app = LauncherApp(Catalog())
        app.theme = theme
        async with app.run_test(size=(80, 24)) as pilot:
            await pilot.press("ctrl+p")
            menu = app.screen.query_one(OptionList)

            svg = app.export_screenshot()
            group = caption_cell(svg, "Navigation and inspection", menu.region)
            action = caption_cell(svg, "Quit", menu.region)
            heading = app.screen.get_style_at(*group)

            assert heading.bold
            assert heading.color == app.screen.get_style_at(*action).color
            assert heading.bgcolor
            assert heading.bgcolor.get_truecolor().hex == app.current_theme.panel
            await pilot.click(offset=group)
            assert app.screen.id == "help"

    asyncio.run(exercise())
