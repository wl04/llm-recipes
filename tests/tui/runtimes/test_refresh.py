import asyncio
from dataclasses import replace
from pathlib import Path
from threading import Event

import pytest

from llm_recipes.application.contracts import Workspace
from llm_recipes.application.runtimes.workspace import Family, RuntimeWorkspace
from tests.instances.external import External
from tests.instances.test_prepare import selected
from tests.runtimes.test_workspace import workspace
from tests.tui.runtimes.test_versions import versions
from tests.tui.shell.test_shell import rendered


def test_choose_blocks_previous_release_while_new_selection_is_loading(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    backend, _ = selected(tmp_path, External())
    family = workspace(backend).family(backend.observe(Workspace.RUNTIMES).rows[0].key)
    (release,) = family.releases
    other = replace(release, id="other", runtime=replace(release.runtime, bundle="f" * 64))
    ready = Event()
    ready.set()

    def read_family(_workspace: RuntimeWorkspace, key: str) -> Family:
        assert key == family.id
        assert ready.wait(5)
        return replace(family, releases=(release, other))

    monkeypatch.setattr(RuntimeWorkspace, "family", read_family)

    async def run_ui() -> None:
        async with versions(backend) as (app, pilot):
            await pilot.press("v", "enter", "v", "down")
            ready.clear()
            try:
                await pilot.press("enter", "b")
                assert app.screen.id == "versions"
                assert "Build only…" not in rendered(app)
            finally:
                ready.set()
            async with asyncio.timeout(5):
                while other.runtime.bundle not in rendered(app):
                    await pilot.pause()

    asyncio.run(run_ui())


def test_view_job_keeps_receipt_and_rechecks_origin_when_family_changes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    run = External()
    backend, _ = selected(tmp_path, run)
    family = workspace(backend).family(backend.observe(Workspace.RUNTIMES).rows[0].key)
    (release,) = family.releases

    def read_family(_workspace: RuntimeWorkspace, key: str) -> Family:
        assert key == family.id
        return family

    monkeypatch.setattr(RuntimeWorkspace, "family", read_family)

    async def run_ui() -> None:
        nonlocal family
        async with versions(backend) as (app, pilot):
            await pilot.press("v", "enter", "i")
            assert await pilot.click("#review-build")
            async with asyncio.timeout(5):
                while "View job" not in rendered(app):
                    await pilot.pause()
            family = replace(family, name="changed")
            await pilot.press("j")
            assert app.screen.id == "job"
            assert release.id in rendered(app)
            await pilot.press("escape", "escape", "b")
            assert app.screen.id == "versions"
            assert "Family changed" in rendered(app)
            assert not run.effects

    asyncio.run(run_ui())
