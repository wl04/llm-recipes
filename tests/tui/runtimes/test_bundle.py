import asyncio
from dataclasses import replace
from pathlib import Path

import pytest
from textual.widgets import Input

from llm_recipes.adapters import radiance
from llm_recipes.application.contracts import Workspace
from llm_recipes.application.jobs.operations import Controls
from llm_recipes.bootstrap import launcher
from llm_recipes.domain.contracts import Review
from llm_recipes.tui.app import LauncherApp
from llm_recipes.tui.workspaces.runtimes import RegisterBundle
from tests.instances.external import External, Hardware
from tests.runtimes.test_workspace import RUNTIMES, workspace
from tests.tui.shell.test_shell import check_bar, rendered


def test_register_reviews_only_trusted_source_and_keeps_draft_on_return(tmp_path: Path) -> None:
    run = External()
    backend = launcher(
        None, False, authority=tmp_path / "authority", host=Hardware(tmp_path), run=run
    )
    backend.store.initialize()
    source = tmp_path / "local [bundle]"
    source.mkdir()
    bundle = radiance.stage(RUNTIMES / "radiance", source)

    async def run_ui() -> None:
        app = LauncherApp(backend, operations=backend.operations(spawn=lambda *_: None))
        snapshot = backend.observe(Workspace.RUNTIMES)
        assert app.commands
        async with asyncio.timeout(15), app.run_test(size=(80, 24)) as pilot:
            await pilot.pause()
            await app.push_screen(
                RegisterBundle(app.reads, app.commands, workspace(backend), snapshot)
            )
            await pilot.press("r", "?", "ctrl+s")
            path = app.screen.query_one("#bundle-path", Input)
            assert path.value == "r?"
            assert app.screen.id == "bundle"
            path.value = str(source)
            await pilot.press("enter")
            digest = app.screen.query_one("#bundle-sha256", Input)
            assert digest.has_focus
            digest.value = "0" * 64
            await pilot.press("ctrl+s")
            assert app.screen.id == "review"
            assert "Register bundle" not in rendered(app)
            await pilot.press("escape")
            digest.value = bundle.sha256
            await pilot.pause()
            check_bar(app)
            assert await pilot.click("#bundle-register")
            await pilot.pause()
            text = rendered(app)
            assert "[bundle]" in text
            assert bundle.sha256 in text
            assert "materialize-bundle" in text
            assert "Register bundle" in text
            assert "build-image" not in text
            await pilot.press("escape", "escape")
            assert app.screen.id == "bundle"
            assert path.value == str(source)
            assert digest.value == bundle.sha256
            assert await pilot.click("#bundle-discard")
            assert len(app.screen_stack) == 1

    asyncio.run(run_ui())
    assert not run.effects
    assert {row.state for row in backend.observe(Workspace.RUNTIMES).rows} == {"Available"}


def test_register_blocks_revised_source_even_if_digest_matches(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    backend = launcher(
        None, False, authority=tmp_path / "authority", host=Hardware(tmp_path), run=External()
    )
    backend.store.initialize()
    source = tmp_path / "staged"
    source.mkdir()
    bundle = radiance.stage(RUNTIMES / "radiance", source)

    def substitute(_operations: Controls, review: Review, _submission_id: str) -> Review:
        return replace(bundle, source=tmp_path / "other").review(review.store, offline=False)

    monkeypatch.setattr(Controls, "approve", substitute)

    async def run_ui() -> None:
        app = LauncherApp(backend, operations=backend.operations(spawn=lambda *_: None))
        snapshot = backend.observe(Workspace.RUNTIMES)
        assert app.commands
        async with asyncio.timeout(15), app.run_test(size=(120, 30)) as pilot:
            await pilot.pause()
            await app.push_screen(
                RegisterBundle(app.reads, app.commands, workspace(backend), snapshot)
            )
            path = app.screen.query_one("#bundle-path", Input)
            path.value = str(tmp_path / "unavailable")
            app.screen.query_one("#bundle-sha256", Input).value = bundle.sha256
            await pilot.press("ctrl+s")
            assert app.screen.id == "review"
            assert "Register bundle" not in rendered(app)
            assert await pilot.click("#review-back")
            path.value = str(source)
            await pilot.resize_terminal(79, 24)
            await pilot.press("ctrl+s")
            await pilot.resize_terminal(120, 30)
            assert app.screen.id == "bundle"
            assert path.value == str(source)
            await pilot.press("ctrl+s")
            assert await pilot.click("#review-register_bundle")
            async with asyncio.timeout(5):
                while "Approval unavailable" not in rendered(app):
                    await pilot.pause()
            assert "Bundle registration changed" in rendered(app)
            assert "Register bundle" not in rendered(app)

    asyncio.run(run_ui())
