import asyncio
from dataclasses import replace

import pytest

from llm_recipes.application.contracts import Workspace
from llm_recipes.tui.app import LauncherApp
from tests.tui.instances.test_endpoints import BINDING, Endpoints
from tests.tui.instances.test_lifecycle import Live
from tests.tui.navigation import select_workspace
from tests.tui.reviews.test_review import Planner
from tests.tui.shell.test_shell import BREAKPOINTS, check_bar, rendered


@pytest.mark.layout
@pytest.mark.parametrize("theme", ["textual-light", "textual-dark"])
def test_render_preserves_plain_output_and_focus_without_color(
    theme: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("NO_COLOR", "1")

    async def run() -> None:
        services = Live()
        app = LauncherApp(services, instances=services, operations=Planner())
        app.theme = theme
        async with app.run_test(size=(80, 24)) as pilot:
            await select_workspace(pilot, app, Workspace.INSTANCES)
            await pilot.press("down", "enter")
            screen = rendered(app)
            assert "Loading [bold]" in screen
            assert "[31m" not in screen
            assert "\u202e" not in screen
            assert "Following" in screen
            assert await pilot.click("#logs-pause")
            for size in [(80, 24), *BREAKPOINTS]:
                if size != (80, 24):
                    await pilot.resize_terminal(*size)
                screen = check_bar(app)
                assert "Paused" in screen
                assert "Esc Back" in screen
                follow = app.screen.query_one("#logs-follow")
                assert app.focused is follow
                x, y = follow.region.offset
                assert app.screen.get_style_at(x + 2, y).reverse
                assert "Loading [bold]" in screen
                assert "[31m" not in screen
            await pilot.resize_terminal(80, 24)
            await pilot.press("escape", "c", "e")
            assert "[red]model-id" in check_bar(app)

    asyncio.run(run())


def test_endpoints_disable_actions_when_reservation_identity_incomplete() -> None:
    async def run() -> None:
        services, planner = Endpoints(), Planner()
        row = replace(BINDING, details=(("port", 8112),))
        services.bindings = replace(services.bindings, rows=(row,))
        app = LauncherApp(services, instances=services, operations=planner)
        async with app.run_test() as pilot:
            await select_workspace(pilot, app, Workspace.INSTANCES)
            await pilot.press("e", "l")

            assert app.screen.id == "endpoints"
            assert "unavailable" in rendered(app)
            assert not planner.previews

    asyncio.run(run())
