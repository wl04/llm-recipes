import asyncio
from pathlib import Path

import pytest
from textual.widgets import Input

from llm_recipes.application.catalog import Kind
from llm_recipes.application.contracts import JobState, Request
from llm_recipes.bootstrap import launcher
from llm_recipes.tui.components.picker import ResourcePicker
from llm_recipes.tui.workspaces.models import Artifacts
from tests.adapters.strata.fixture import gguf
from tests.instances.external import External, Hardware
from tests.instances.test_runtime import approve, install, preview
from tests.tui.instances.test_managed import settle
from tests.tui.profiles.test_editor import select, ui


@pytest.mark.parametrize("size", [(80, 24), (120, 30)])
def test_artifacts_refreshes_selected_variant_consumers_after_profile_save(
    tmp_path: Path, size: tuple[int, int]
) -> None:
    run = External()
    backend = launcher(
        None, False, authority=tmp_path / "authority", host=Hardware(tmp_path), run=run
    )
    backend.store.initialize()
    install(backend, tmp_path / "runtime")
    root = tmp_path / "models"
    root.mkdir()
    for name in ("first.gguf", "second.gguf"):
        (root / name).write_bytes(gguf())
    job = approve(backend, preview(backend, Request("models.add", str(root))), "register")
    assert backend.run_worker(job, 1).state == JobState.SUCCEEDED
    jobs = backend.jobs.recent()
    app = ui(backend)

    async def exercise() -> None:
        async with app.run_test(size=size) as pilot:
            await settle(pilot)
            await pilot.press("alt+2")
            await settle(pilot)
            origin = app.table.target
            assert origin
            await pilot.press("f")
            await settle(pilot)
            artifacts = app.screen
            assert isinstance(artifacts, Artifacts)
            await pilot.press("v")
            await settle(pilot)
            picker = app.screen
            assert isinstance(picker, ResourcePicker)
            target = picker.targets[1]
            assert target
            await pilot.press("down", "enter")
            await settle(pilot)
            assert artifacts.selected == target
            assert "Profiles: none" in str(artifacts.body.content)

            if size == (80, 24):
                focus = app.focused
                assert focus
                await pilot.press("n")
            else:
                focus = artifacts.query_one("#artifacts-new")
                assert await pilot.click("#artifacts-new")
            await settle(pilot)
            assert app.screen.id == "editor"
            app.screen.query_one("#profile-name", Input).value = "My profile"
            await select(pilot, "f3")
            await select(pilot, "f4")
            await pilot.press("ctrl+s")
            await settle(pilot)

            (profile,) = backend.profiles().catalog.list(Kind.PROFILE)
            assert backend.profiles().get(profile.id).draft.model == target.key
            assert artifacts.selected == target
            assert "Profiles: My profile (model)" in str(artifacts.body.content)
            assert app.screen is artifacts
            assert app.focused is focus
            await pilot.press("escape")
            await settle(pilot)
            assert app.table.target
            assert app.table.target.key == origin.key
            assert app.focused is app.table

    asyncio.run(exercise())
    assert backend.jobs.recent() == jobs
    assert not run.effects
