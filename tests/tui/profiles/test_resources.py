import asyncio
from pathlib import Path

from textual.widgets import Input

from llm_recipes.application.contracts import Workspace
from tests.instances.external import External
from tests.instances.test_prepare import selected
from tests.tui.instances.test_managed import settle
from tests.tui.navigation import select_workspace
from tests.tui.profiles.test_editor import ui
from tests.tui.shell.test_shell import check_bar, rendered
from tests.tui.waits import wait_until


def test_editor_preserves_draft_across_registration_and_workspace_returns(tmp_path: Path) -> None:
    backend, profile = selected(tmp_path, External())
    app = ui(backend)

    async def exercise() -> None:
        async with app.run_test(size=(80, 24)) as pilot:
            await settle(pilot)
            await pilot.press("n")
            await settle(pilot)
            field = app.screen.query_one("#profile-name", Input)
            field.value = "Not saved"
            for key, expected in (("alt+i", "import_gguf"), ("ctrl+t", "bundle")):
                await pilot.press(key)
                await settle(pilot)
                assert app.screen.id == expected
                check_bar(app)
                assert app.screen.query_one("ActionButton").id == f"{expected}-back"
                await pilot.press("escape")
                await settle(pilot)
                assert field.value == "Not saved"
                assert app.screen.id == "editor"
            await pilot.press("escape")
            assert await pilot.click("#discard-confirm")
            await settle(pilot)
            assert app.table.target
            assert app.table.target.key == profile.id
            for workspace, key, screen in (
                (Workspace.RUNTIMES, "v", "review"),
                (Workspace.MODELS, "f", "artifacts"),
            ):
                await select_workspace(pilot, app, workspace)
                await settle(pilot)
                origin = app.table.target
                await pilot.press(key)
                await settle(pilot)
                assert app.screen.id == screen
                if workspace == Workspace.RUNTIMES:
                    await wait_until(pilot, lambda: "Build v" in rendered(app), "build decision")
                    assert app.focused is app.screen.query_one("#build-releases")
                    assert "Esc Back" in rendered(app)
                else:
                    check_bar(app)
                await pilot.press("escape")
                await settle(pilot)
                assert app.table.target == origin
            assert app.tabs.active == Workspace.MODELS
            await pilot.press("w")
            await settle(pilot)
            assert app.screen.id == "discover"

    asyncio.run(exercise())
