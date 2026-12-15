import asyncio
from dataclasses import replace

import pytest

from llm_recipes.tui.app import LauncherApp
from tests.tui.instances.test_endpoints import BINDING, Endpoints
from tests.tui.instances.test_lifecycle import Live
from tests.tui.reviews.test_review import Planner
from tests.tui.shell.test_shell import check_bar, rendered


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
            await pilot.press("alt+4", "down", "enter")
            assert "Loading [bold]" in rendered(app)
            assert "[31m" not in rendered(app)
            assert "\u202e" not in rendered(app)
            assert "Following" in rendered(app)
            await pilot.click("#logs-pause")
            assert "Paused" in rendered(app)
            assert "> Back" in rendered(app)
            check_bar(app)
            await pilot.press("escape", "c")
            assert "[red]model-id" in rendered(app)
            check_bar(app)

    asyncio.run(run())


def test_endpoints_disable_actions_when_reservation_identity_incomplete() -> None:
    async def run() -> None:
        services, planner = Endpoints(), Planner()
        row = replace(BINDING, details=(("port", 8112),))
        services.bindings = replace(services.bindings, rows=(row,))
        app = LauncherApp(services, instances=services, operations=planner)
        async with app.run_test() as pilot:
            await pilot.press("alt+4", "e", "l")

            assert app.screen.id == "endpoints"
            assert "unavailable" in rendered(app)
            assert not planner.previews

    asyncio.run(run())
