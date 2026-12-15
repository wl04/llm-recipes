import asyncio
from dataclasses import replace
from pathlib import Path

from textual.widgets import Select, SelectionList

from llm_recipes.application.runtimes.workspace import Selection
from tests.instances.external import IMAGE, External
from tests.instances.test_prepare import selected
from tests.instances.test_runtime import approve
from tests.runtimes.test_workspace import plan, release_row, workspace
from tests.tui.runtimes.test_versions import versions
from tests.tui.shell.test_shell import check_bar, rendered


def test_build_verify_rejects_changed_second_snapshot_during_approval(tmp_path: Path) -> None:
    run = External()
    backend, profile = selected(tmp_path, run)
    other = backend.profiles().create(replace(profile.draft, name="Other", port=5201))

    async def run_ui() -> None:
        async with versions(backend) as (app, pilot):
            await pilot.press("v", "enter")
            assert await pilot.click("#verify-profiles", offset=(1, 0))
            await pilot.press("down", "space", "r")
            assert len(app.screen.query_one(SelectionList).selected) == 2
            await pilot.press("g")
            text = rendered(app)
            assert "Local" in text
            assert "Other" in text
            assert "Build and verify" in text
            backend.profiles().edit(other.id, 1, replace(other.draft, name="Edited"))
            assert await pilot.click("#review-build_verify")
            async with asyncio.timeout(5):
                while "Approval unavailable" not in rendered(app):
                    await pilot.pause()
            assert "Build and verify" not in rendered(app)
            await pilot.press("escape", "g")
            assert app.screen.id == "versions"
            assert "unavailable" in rendered(app)
            assert not run.effects

    asyncio.run(run_ui())


def test_refresh_retains_primary_and_verification_order_when_another_profile_appears(
    tmp_path: Path,
) -> None:
    backend, profile = selected(tmp_path, External())
    backend.profiles().create(replace(profile.draft, name="Other", port=5201))
    first, second = release_row(workspace(backend)).profiles

    async def run_ui() -> None:
        async with versions(backend) as (app, pilot):
            await pilot.press("v", "enter")
            assert await pilot.click("#verify-profiles", offset=(1, 1))
            await pilot.press("up", "space")
            backend.profiles().create(replace(profile.draft, name="Later", port=5202))
            await pilot.press("r", "g")
            text = rendered(app)
            assert f"prepare: {second.id}" in text
            assert text.index(second.name) < text.index(first.name)
            assert "Later" not in text

    asyncio.run(run_ui())


def test_verify_requires_explicit_image_and_profile_without_rebuilding(tmp_path: Path) -> None:
    backend, profile = selected(tmp_path, External())
    service = workspace(backend)
    review = plan(service, backend, Selection(release_row(service)))
    backend.run_worker(approve(backend, review, "build"), 1)

    async def run_ui() -> None:
        async with versions(backend) as (app, pilot):
            await pilot.press("v", "enter", "y")
            assert app.screen.id == "versions"
            assert await pilot.click("#verify-profiles", offset=(1, 0))
            await pilot.press("y")
            assert app.screen.id == "versions"
            assert await pilot.click("#verify-image #label")
            await pilot.press("end", "enter", "r")
            assert "Verify image" in rendered(app)
            await pilot.press("y")
            assert app.screen.id == "review"
            assert "Verify image" in rendered(app)
            assert IMAGE.removeprefix("sha256:") in rendered(app)
            await pilot.press("shift+tab", "end")
            assert "convert" in rendered(app)
            assert "build-image" not in rendered(app)
            await pilot.press("escape")
            assert app.screen.query_one("#verify-image", Select).value is not Select.NULL
            check_bar(app)
            assert await pilot.click("#versions-more")
            assert "Verify image" in rendered(app)
            await pilot.press("escape")
            assert app.screen.id == "versions"

    asyncio.run(run_ui())
    assert backend.profiles().get(profile.id) == profile
