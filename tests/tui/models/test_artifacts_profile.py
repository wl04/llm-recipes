import asyncio
from pathlib import Path
from threading import Event

import pytest
from textual.widgets import Input

from llm_recipes.application.catalog import Kind
from llm_recipes.application.contracts import JobState, Request, Workspace
from llm_recipes.application.models.workspace import Registration
from llm_recipes.bootstrap import launcher
from llm_recipes.tui.components.picker import ResourcePicker
from llm_recipes.tui.workspaces.models import Artifacts
from tests.adapters.strata.fixture import TENSORS, gguf
from tests.instances.external import External, Hardware
from tests.instances.test_runtime import approve, install, preview
from tests.models.import_fixture import cached_manifest
from tests.tui.instances.test_managed import settle
from tests.tui.navigation import select_workspace
from tests.tui.profiles.test_editor import select, ui
from tests.tui.waits import wait_until


@pytest.mark.parametrize("size", [(80, 24), (120, 30)])
def test_artifacts_refreshes_selected_variant_consumers_after_profile_save(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, size: tuple[int, int]
) -> None:
    run = External()
    backend = launcher(
        None, False, authority=tmp_path / "authority", host=Hardware(tmp_path), run=run
    )
    backend.store.initialize()
    install(backend, tmp_path / "runtime")
    alternate = (*TENSORS[:-1], ("output.weight", 1, (4, 4)), TENSORS[-1])
    manifest = cached_manifest(
        backend,
        tmp_path / "models.json",
        {"first.gguf": gguf(), "second.gguf": gguf(tensors=alternate)},
    )
    job = approve(backend, preview(backend, Request("models.acquire", str(manifest))), "register")
    assert backend.run_worker(job, 1).state == JobState.SUCCEEDED
    jobs = backend.jobs.recent()
    app = ui(backend)

    async def exercise() -> None:
        async with app.run_test(size=size) as pilot:
            await settle(pilot)
            await select_workspace(pilot, app, Workspace.MODELS)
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

            refresh_started, resume_refresh = Event(), Event()
            query = artifacts.query_result

            def delayed_registration() -> Registration:
                registration = query()
                refresh_started.set()
                assert resume_refresh.wait(5), "Artifacts refresh was not released"
                return registration

            monkeypatch.setattr(artifacts, "query_result", delayed_registration)
            try:
                await pilot.press("ctrl+s")
                assert await asyncio.to_thread(refresh_started.wait, 5), (
                    "Post-save Artifacts refresh did not start"
                )
                (profile,) = backend.profiles().catalog.list(Kind.PROFILE)
                assert backend.profiles().get(profile.id).draft.model == target.key
                assert app.screen.id == "artifacts"
                assert "Profiles: none" in str(artifacts.body.content)
            finally:
                resume_refresh.set()

            await wait_until(
                pilot,
                lambda: "Profiles: My profile (model)" in str(artifacts.body.content),
                "the saved profile in the selected variant's consumers",
            )
            assert artifacts.selected == target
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
