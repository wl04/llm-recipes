import asyncio
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from dataclasses import replace
from pathlib import Path

import pytest
from textual.pilot import Pilot
from textual.widgets import OptionList

from llm_recipes.application.contracts import Workspace
from llm_recipes.application.runtimes.workspace import Family, RuntimeWorkspace
from llm_recipes.bootstrap import Launcher, launcher
from llm_recipes.tui.app import LauncherApp
from llm_recipes.tui.workspaces.runtimes import Versions
from tests.instances.external import External, Hardware
from tests.instances.test_prepare import selected
from tests.instances.test_runtime import install
from tests.runtimes.test_workspace import release_row, workspace
from tests.tui.shell.test_shell import check_bar, rendered


@asynccontextmanager
async def versions(
    backend: Launcher, size: tuple[int, int] = (80, 24), theme: str = "textual-dark"
) -> AsyncIterator[tuple[LauncherApp, Pilot[None]]]:
    app = LauncherApp(backend, operations=backend.operations(spawn=lambda *_: None))
    app.theme = theme
    snapshot = backend.observe(Workspace.RUNTIMES)
    assert app.commands
    async with asyncio.timeout(15), app.run_test(size=size) as pilot:
        await pilot.pause()
        await app.push_screen(
            Versions(app.reads, app.commands, workspace(backend), snapshot, snapshot.rows[0])
        )
        await pilot.pause()
        yield app, pilot


@pytest.mark.parametrize("size", [(80, 24), (100, 26), (110, 28), (120, 30), (160, 45)])
@pytest.mark.parametrize("theme", ["textual-dark", "textual-light"])
def test_build_reviews_exact_bundle_without_models(
    tmp_path: Path, size: tuple[int, int], theme: str
) -> None:
    run = External()
    backend = launcher(
        None, False, authority=tmp_path / "authority", host=Hardware(tmp_path), run=run
    )
    backend.store.initialize()
    install(backend, tmp_path / "source")
    release = release_row(workspace(backend))

    async def run_ui() -> None:
        async with versions(backend, size, theme) as (app, pilot):
            check_bar(app)
            await pilot.press("i", "b", "g", "y")
            assert app.screen.id == "versions"
            assert "Choose version" in rendered(app)
            assert await pilot.click("#versions-select")
            await pilot.press("escape")
            assert "Build only…" not in rendered(app)
            await pilot.press("v", "enter", "r")
            check_bar(app)
            assert release.runtime.bundle in rendered(app)
            assert "No profiles" in rendered(app)
            assert await pilot.click("#versions-build")
            await pilot.pause()
            check_bar(app)
            text = rendered(app)
            assert "Approve build only" in text
            assert release.runtime.bundle in text
            await pilot.press("shift+tab", "end")
            effects = rendered(app)
            assert "pull-base" in effects
            assert "build-image" in effects
            assert "Transfer: unknown" in effects
            await pilot.press("escape", "?", "escape")
            assert release.runtime.bundle in rendered(app)
            await pilot.press("escape")
            assert len(app.screen_stack) == 1

    asyncio.run(run_ui())
    assert not run.effects


def test_install_shows_prebuilt_limit_and_offline_blocker_without_fallback(tmp_path: Path) -> None:
    backend, _ = selected(tmp_path, External())

    async def run_ui() -> None:
        async with versions(replace(backend, offline=True)) as (app, pilot):
            await pilot.press("v", "enter")
            assert await pilot.click("#install-strategy #label")
            options = app.screen.query_one("#install-strategy OptionList", OptionList)
            assert "Build locally" in rendered(app)
            assert await pilot.click(options, offset=(1, 1))
            await pilot.press("i")
            assert "No trusted published" in rendered(app)
            assert "Approve build only" not in rendered(app)
            await pilot.press("escape", "b")
            assert "Offline" in rendered(app)
            assert "Blocked:" in rendered(app)
            assert "Approve build only" not in rendered(app)

    asyncio.run(run_ui())


def test_refresh_marks_replaced_bundle_unavailable_without_switching(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    backend, _ = selected(tmp_path, External())
    service = workspace(backend)
    family = service.family(backend.observe(Workspace.RUNTIMES).rows[0].key)
    (release,) = family.releases

    def read_family(_workspace: RuntimeWorkspace, key: str) -> Family:
        assert key == family.id
        return family

    monkeypatch.setattr(RuntimeWorkspace, "family", read_family)

    async def run_ui() -> None:
        nonlocal family
        async with versions(backend) as (app, pilot):
            await pilot.press("v", "enter")
            other = replace(release, runtime=replace(release.runtime, bundle="a" * 64))
            family = replace(family, releases=(other,))
            await pilot.press("r", "i", "b", "g")
            assert app.screen.id == "versions"
            assert "Selection unavailable" in rendered(app)
            assert release.runtime.bundle in rendered(app)
            await pilot.press("v", "enter")
            assert app.screen.id == "picker"
            await pilot.press("down", "enter")
            assert other.runtime.bundle in rendered(app)

    asyncio.run(run_ui())


@pytest.mark.parametrize("missing", [True, False])
def test_compare_reports_evidence_without_switching_profiles(tmp_path: Path, missing: bool) -> None:
    backend, profile = selected(tmp_path, External())
    if missing:
        (tmp_path / "model.gguf").unlink()

    async def run_ui() -> None:
        async with versions(backend) as (app, pilot):
            await pilot.press("v", "enter", "c")
            text = rendered(app)
            assert "If switched" in text
            assert "Local" in text
            if missing:
                assert "Cannot compare" in text
            else:
                for label in ("Reuse", "Conversion", "Relaunch", "Verification"):
                    assert label in text
            await pilot.press("r")
            assert "If switched" not in rendered(app)

    asyncio.run(run_ui())
    assert backend.profiles().get(profile.id) == profile
