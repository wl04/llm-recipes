import asyncio
import json
from pathlib import Path

from textual.widgets import Input

from llm_recipes.application.contracts import Workspace
from llm_recipes.application.models.registration import Models
from llm_recipes.bootstrap import Launcher, launcher
from llm_recipes.tui.app import LauncherApp
from llm_recipes.tui.reviews.view import ReviewScreen
from llm_recipes.tui.workspaces.models import Discover
from tests.tui.instances.test_managed import settle
from tests.tui.shell.test_shell import rendered


def setup_models(tmp_path: Path) -> tuple[Launcher, Models, LauncherApp]:
    backend = launcher(None, True, authority=tmp_path / "authority")
    backend.store.initialize()
    models = backend.materials(backend.store.identity()).models
    ui = LauncherApp(backend, operations=backend.operations(spawn=lambda *_: None))
    return backend, models, ui


def discovery(backend: Launcher, models: Models, ui: LauncherApp) -> Discover:
    assert ui.commands
    return Discover(ui.reads, ui.commands, models, backend.observe(Workspace.MODELS))


def test_discover_blocks_missing_remote_files_and_changed_manifest_without_network(
    tmp_path: Path,
) -> None:
    backend, models, ui = setup_models(tmp_path)
    source = tmp_path / "source.json"
    pin = {"name": "file.gguf", "url": "https://test.invalid/a", "size": 27, "sha256": "a" * 64}
    source.write_text(json.dumps({"schema": 1, "files": [pin]}))

    async def exercise() -> None:
        async with ui.run_test(size=(80, 24)) as pilot:
            await settle(pilot)
            dialog = discovery(backend, models, ui)
            await ui.push_screen(dialog)
            dialog.query_one(Input).value = str(source)
            await pilot.press("enter")
            await settle(pilot)
            assert "file.gguf" in rendered(ui)
            assert await pilot.click("#discover-download")
            await settle(pilot)
            assert "Offline: missing file.gguf" in rendered(ui)
            review = ui.screen
            assert isinstance(review, ReviewScreen)
            assert review.guard
            assert not review.query_one("#review-download").display
            pin["sha256"] = "b" * 64
            source.write_text(json.dumps({"schema": 1, "files": [pin]}))
            await pilot.press("r")
            await settle(pilot)
            assert "Approval unavailable" in rendered(ui)
            assert not backend.jobs.recent()

    asyncio.run(exercise())
