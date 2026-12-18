import asyncio
from dataclasses import replace
from pathlib import Path

import pytest
from textual.pilot import Pilot
from textual.widgets import Input

from llm_recipes.application.models.sources import PinnedFile
from llm_recipes.bootstrap import Launcher, launcher
from llm_recipes.tui.app import LauncherApp
from llm_recipes.tui.components.bar import ActionButton
from llm_recipes.tui.reviews.view import ReviewScreen
from llm_recipes.tui.workspaces.models import Discover
from tests.instances.external import External, Hardware
from tests.instances.test_prepare import selected
from tests.instances.test_projector_pins import PIN, manifest
from tests.models.test_downloads import Transfer
from tests.tui.instances.test_managed import settle
from tests.tui.models.test_discover import discovery
from tests.tui.profiles.test_editor import ui
from tests.tui.shell.test_shell import PRINCIPAL, check_bar, click_action, rendered


@pytest.fixture
def offline(tmp_path: Path) -> Launcher:
    backend = launcher(
        None,
        True,
        authority=tmp_path / "authority",
        host=Hardware(tmp_path),
        run=External(),
        fetch=Transfer(),
    )
    backend.store.initialize()
    return backend


async def inspect_manifest(
    backend: Launcher, app: LauncherApp, pilot: Pilot[None], source: Path
) -> Discover:
    await settle(pilot)
    dialog = discovery(backend, backend.editor().materials.models, app)
    await app.push_screen(dialog)
    dialog.query_one(Input).value = str(source)
    await pilot.press("enter")
    await settle(pilot)
    assert dialog.query_one("#discover-download").display
    return dialog


@pytest.mark.parametrize("size", PRINCIPAL)
@pytest.mark.parametrize("pointer", [False, True], ids=["keyboard", "pointer"])
def test_pin_projector_saves_only_inspected_metadata_on_explicit_action(
    tmp_path: Path, size: tuple[int, int], pointer: bool
) -> None:
    backend, profile = selected(tmp_path, External())
    transfer = Transfer()
    backend = replace(backend, fetch=transfer)
    jobs = backend.jobs.recent()
    choices = backend.editor().choices("projector")
    source = manifest(tmp_path / "pin.json", PIN)
    app = ui(backend)

    async def exercise() -> None:
        async with app.run_test(size=size) as pilot:
            dialog = await inspect_manifest(backend, app, pilot, source)
            assert PIN.sha256 in str(dialog.body.content)
            assert backend.editor().choices("projector") == choices
            pin_button = dialog.query_one("#discover-pin", ActionButton)
            assert pin_button.display or pin_button.item in dialog.bar.layout_result.overflow
            check_bar(app)

            if pointer:
                assert await click_action(pilot, "#discover-pin")
            else:
                await pilot.press("ctrl+k")
            await settle(pilot)

            assert app.screen is dialog
            assert "Projector pin saved" in str(dialog.body.content)
            (pin,) = [row for row in backend.editor().choices("projector") if row not in choices]
            assert pin.label == PIN.name
            assert PIN.sha256 in pin.summary
            assert PIN.url in pin.summary
            assert backend.profiles().get(profile.id) == profile
            assert backend.jobs.recent() == jobs
            assert not transfer.offsets
            assert not (backend.store.roots.data / "blobs").exists()

    asyncio.run(exercise())


def test_pin_projector_refuses_manifest_changed_after_inspection(
    tmp_path: Path, offline: Launcher
) -> None:
    source = manifest(tmp_path / "pin.json", PIN)
    app = ui(offline)

    async def exercise() -> None:
        async with app.run_test() as pilot:
            dialog = await inspect_manifest(offline, app, pilot, source)
            assert PIN.sha256 in str(dialog.body.content)
            manifest(source, replace(PIN, sha256="c" * 64))

            await pilot.press("ctrl+k")
            await settle(pilot)

            assert app.screen is dialog
            assert "changed" in str(dialog.body.content).lower()
            assert not offline.editor().choices("projector")
            assert not offline.jobs.recent()

    asyncio.run(exercise())


@pytest.mark.parametrize(
    "files",
    [(replace(PIN, name="other.bin"),), (PIN, replace(PIN, name="other.gguf", sha256="a" * 64))],
    ids=["non-gguf", "multiple"],
)
def test_pin_projector_is_unavailable_for_ineligible_manifests(
    tmp_path: Path, offline: Launcher, files: tuple[PinnedFile, ...]
) -> None:
    source = manifest(tmp_path / "pin.json", *files)
    app = ui(offline)

    async def exercise() -> None:
        async with app.run_test() as pilot:
            dialog = await inspect_manifest(offline, app, pilot, source)
            button = dialog.query_one("#discover-pin")
            assert not button.display or button.disabled

            await pilot.press("ctrl+k")
            await settle(pilot)

            assert app.screen is dialog
            assert not offline.editor().choices("projector")
            assert not offline.jobs.recent()

    asyncio.run(exercise())


def test_download_opens_acquisition_review_without_saving_projector_pin(
    tmp_path: Path, offline: Launcher
) -> None:
    source = manifest(tmp_path / "pin.json", PIN)
    app = ui(offline)

    async def exercise() -> None:
        async with app.run_test() as pilot:
            await inspect_manifest(offline, app, pilot, source)

            await pilot.press("ctrl+d")
            await settle(pilot)

            assert isinstance(app.screen, ReviewScreen)
            assert "Offline: missing vision.gguf" in rendered(app)
            assert not offline.editor().choices("projector")
            assert not offline.jobs.recent()

    asyncio.run(exercise())
