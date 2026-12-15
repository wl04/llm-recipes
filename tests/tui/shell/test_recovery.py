import asyncio
from dataclasses import replace

import pytest

from llm_recipes.application.contracts import Row, Snapshot, Workspace
from llm_recipes.domain.contracts import Problem, Reason
from llm_recipes.tui.app import LauncherApp
from tests.tui.shell.test_shell import BREAKPOINTS, PRINCIPAL, Catalog, check_bar, rendered


def test_guard_blocks_root_and_revalidates_after_repeated_small_resizes() -> None:
    async def run() -> None:
        catalog = Catalog()
        app = LauncherApp(catalog)
        async with app.run_test(size=(79, 24)) as pilot:
            for size in [(80, 23), (60, 20), (79, 24)]:
                await pilot.resize_terminal(*size)
                await pilot.press("r", "question_mark", "alt+2", "enter")
                await pilot.click(offset=(3, 0))
                assert app.screen.id == "guard"
                assert len(app.screen_stack) == 2
                assert not catalog.calls
            await pilot.press("ctrl+q")
            assert app.screen.id == "compact-quit"
            assert app.focused is app.screen.query_one("#quit-back")
            await pilot.press("escape")
            await pilot.resize_terminal(80, 24)
            assert catalog.calls == [Workspace.PROFILES]
            assert app.focused is app.table
            await pilot.press("ctrl+q", "tab")
            await pilot.resize_terminal(60, 20)
            await pilot.press("enter")
            await pilot.resize_terminal(80, 24)
            assert app.is_running
            assert app.screen.id == "quit"
            await pilot.press("escape")
            assert len(app.screen_stack) == 1

    asyncio.run(run())


@pytest.mark.parametrize("size", PRINCIPAL)
def test_refresh_preserves_scrolled_selection_until_removed(size: tuple[int, int]) -> None:
    async def run() -> None:
        catalog = Catalog()
        catalog.rows = tuple(Row(str(i), "1", f"Item {i}", "ready", "x" * 200) for i in range(80))
        app = LauncherApp(catalog)
        async with app.run_test(size=size) as pilot:
            await app.workers.wait_for_complete()
            await pilot.pause()
            await pilot.press("pagedown")
            await pilot.pause()
            scroll = app.table.scroll_y
            index = app.table.cursor_row
            assert scroll > 0
            assert app.table.max_scroll_x == 0
            catalog.rows = tuple(
                replace(row, revision="2", state="running") for row in catalog.rows
            )
            await pilot.press("r", "enter")
            assert f"Key: {index}" in rendered(app)
            assert "Revision: 2" in rendered(app)
            await pilot.press("escape")
            assert app.table.scroll_y == scroll
            assert app.table.cursor_row == index
            assert app.focused is app.table
            await pilot.click("#shell-details")
            await pilot.press("escape")
            assert app.focused is app.query_one("#shell-details")
            catalog.rows = catalog.rows[:index] + catalog.rows[index + 1 :]
            await pilot.press("r", "enter")
            assert app.table.selected is None
            assert "unavailable" in rendered(app)
            await pilot.press("down", "enter")
            assert "Key: 0" in rendered(app)

    asyncio.run(run())


class Recovering(Catalog):
    def observe(self, scope: Workspace, subject: str = "") -> Snapshot:
        snapshot = super().observe(scope, subject)
        if len(self.calls) == 1:
            raise Problem(Reason.DENIED, "[red]No access\x1b[31m", "root", "Inspect permission")
        return replace(snapshot, offline=True, blockers=("Blocked " + "界" * 150,))


@pytest.mark.layout
@pytest.mark.parametrize("theme", ["textual-light", "textual-dark"])
def test_render_exposes_untrusted_diagnostics_and_focus_without_color(
    theme: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("NO_COLOR", "1")

    async def run() -> None:
        app = LauncherApp(Recovering())
        app.theme = theme
        async with app.run_test(size=(80, 24)) as pilot:
            await app.workers.wait_for_complete()
            await pilot.pause()
            for size in [(80, 24), *BREAKPOINTS]:
                if size != (80, 24):
                    await pilot.resize_terminal(*size)
                screen = check_bar(app)
                assert "[red]No access" in screen
                assert "[31m" not in screen
                assert "denied" in screen
            await pilot.resize_terminal(80, 24)
            await pilot.press("r")
            assert "Offline / Blocked" in check_bar(app)
            await pilot.click(app.table, offset=(3, 2))
            await pilot.click(app.table, offset=(3, 2))
            assert "exact" in rendered(app)
            await pilot.press("escape", "ctrl+q")
            assert "> Back" in check_bar(app)

    asyncio.run(run())
