"""Wait for visible results of asynchronous TUI refreshes."""

import asyncio
from collections.abc import Callable

from textual.pilot import Pilot

from llm_recipes.application.contracts import Workspace
from llm_recipes.tui.app import LauncherApp


async def wait_until(pilot: Pilot[None], condition: Callable[[], bool], description: str) -> None:
    """Let the screen process pending messages before checking the result."""
    try:
        async with asyncio.timeout(5):
            while True:
                await pilot.pause()
                if condition():
                    return
    except TimeoutError as error:
        raise AssertionError(f"Timed out waiting for {description}") from error


async def wait_for_profile(pilot: Pilot[None], app: LauncherApp, key: str, revision: int) -> None:
    """Wait for the shell to select the saved revision, not just close the dialog."""

    def selected() -> bool:
        table = app.table
        row = table.selected
        return (
            len(app.screen_stack) == 1
            and table.scope == Workspace.PROFILES
            and not table.loading
            and row is not None
            and (row.key, row.revision) == (key, str(revision))
        )

    await wait_until(pilot, selected, f"selection of profile {key} revision {revision}")
