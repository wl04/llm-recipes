import asyncio
from threading import Event

from llm_recipes.application.contracts import Row, Snapshot, Workspace
from llm_recipes.tui.app import LauncherApp
from tests.tui.shell.test_shell import Catalog, rendered


class Delayed(Catalog):
    def __init__(self) -> None:
        super().__init__()
        self.started = Event()
        self.release = Event()
        self.returned = Event()

    def observe(self, scope: Workspace, subject: str = "") -> Snapshot:
        snapshot = super().observe(scope, subject)
        if len(self.calls) == 1:
            self.started.set()
            assert self.release.wait(timeout=5)
            self.returned.set()
        return snapshot


def test_observe_discards_superseded_read_after_newer_response() -> None:
    async def run() -> None:
        catalog = Delayed()
        app = LauncherApp(catalog)
        async with app.run_test() as pilot:
            try:
                assert await asyncio.to_thread(catalog.started.wait, 2)
                catalog.rows = (Row("other", "2", "Replacement", "ready"),)
                await pilot.press("r")
                await app.workers.wait_for_complete()
                assert "Replacement" in rendered(app)
            finally:
                catalog.release.set()
            assert await asyncio.to_thread(catalog.returned.wait, 2)
            await pilot.pause()

            assert "Replacement" in rendered(app)
            assert "Beta" not in rendered(app)

    asyncio.run(run())


def test_observe_blocks_ambiguous_keys_then_distinguishes_empty_inventory() -> None:
    async def run() -> None:
        catalog = Catalog()
        catalog.rows *= 2
        app = LauncherApp(catalog)
        async with app.run_test() as pilot:
            await pilot.pause()
            assert "conflict" in rendered(app)
            assert "No profiles" not in rendered(app)
            assert app.table.selected is None
            catalog.rows = ()

            await pilot.press("r", "enter")

            assert "No profiles" in rendered(app)
            assert len(app.screen_stack) == 1

    asyncio.run(run())
