"""Pair mounted runtime settings with Proposal C's native profile frames."""

import asyncio
import re
from dataclasses import replace
from functools import partial
from pathlib import Path

import pytest
from textual.pilot import Pilot
from textual.widgets import Button, Checkbox, Input, Select

from llm_recipes.application.catalog import Kind
from llm_recipes.application.contracts import JobState
from llm_recipes.application.profiles import Profile
from llm_recipes.tui.app import LauncherApp
from scripts.ui_preview import SIZES
from tests.adapters.tabbyapi.fixture import write_model
from tests.instances.external import DEVICE, External, Hardware
from tests.instances.test_projector import PIN, SOURCE, setup_projector
from tests.instances.test_providers import configured
from tests.models.import_fixture import queue_import
from tests.tui.instances.test_managed import settle
from tests.tui.navigation import focus_control
from tests.tui.profiles.test_editor_frames import capture_frame, mounted_editor
from tests.tui.reviews.visual_report import MODES
from tests.tui.waits import wait_for_profile

pytestmark = [
    pytest.mark.layout,
    pytest.mark.parametrize("size", SIZES.items()),
    pytest.mark.parametrize("mode", MODES),
]


async def open_editor(
    pilot: Pilot[None], app: LauncherApp, profile: Profile, *, device_blocker: bool = False
) -> None:
    await wait_for_profile(pilot, app, profile.id, profile.revision)
    await settle(pilot)
    await pilot.press("u")
    await settle(pilot)
    if device_blocker:
        assert app.focused is app.screen.query_one("#profile-device")
        assert await pilot.click("#profile-name")
    assert app.focused is app.screen.query_one("#profile-name")


def test_strata_frames_show_the_vision_dependency_until_a_projector_is_chosen(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, size: tuple[int, int], mode: str
) -> None:
    run = External()
    backend, original, transfer = setup_projector(tmp_path, monkeypatch, run, enabled=False)
    blobs = backend.store.roots.data / "blobs"
    blobs.mkdir(mode=0o700, exist_ok=True)
    projector = blobs / PIN.sha256
    projector.write_bytes(SOURCE)
    projector.chmod(0o600)
    draft = replace(original.draft, assets=(), settings=())
    profile = backend.profiles().edit(original.id, original.revision, draft)
    app = mounted_editor(backend, monkeypatch, mode)
    capture = partial(capture_frame, app, tmp_path, mode)

    async def exercise() -> None:
        async with app.run_test(size=size) as pilot:
            await open_editor(pilot, app, profile)
            assert await pilot.click("#profile-more")
            editor = app.screen
            context = editor.query_one("#profile-context", Input)
            await focus_control(pilot, context)
            await pilot.press(*"16384")
            await settle(pilot)
            capture(
                "P02",
                "16384",
                "Strata settings",
                "tokens · Draft",
                "step 256",
                "CPU vision",
                "MTP drafting",
                "Enter Save profile",
                "Esc Back",
            )
            vision = editor.query_one("#profile-vision", Checkbox)
            mtp = editor.query_one("#profile-mtp", Checkbox)
            assert not vision.value
            assert not mtp.value

            assert await pilot.click(vision)
            await settle(pilot)
            assert app.focused is vision
            assert vision.value
            capture("P03", "CPU vision", "On · Draft", "F7 Choose projector", "MTP drafting")

            await pilot.resize_terminal(80, 24)
            x, y = vision.region.offset
            await pilot.resize_terminal(79, 23)
            await pilot.press("f5", "f7")
            await pilot.click(offset=(int(x), int(y)))
            assert app.screen.id == "guard"
            assert vision.value
            for width, height in ((120, 29), (120, 30), (160, 24), size):
                await pilot.resize_terminal(width, height)
                await settle(pilot)
                assert app.screen is editor
                assert app.focused is vision
                assert context.value == "16384"
                assert editor.get_widget_at(*vision.region.offset)[0] is vision

            await pilot.press("f7")
            await settle(pilot)
            assert app.screen.id == "picker"
            await pilot.press("end", "enter")
            await settle(pilot)
            assert app.screen is editor
            await focus_control(pilot, vision)
            capture("P04", "CPU vision", "BF16", "16384", "MTP drafting", "Ctrl+S Save", "Esc Back")
            assert vision.value
            assert not mtp.value

    asyncio.run(exercise())
    assert backend.profiles().get(profile.id) == profile
    assert not transfer.offsets
    assert not run.effects


@pytest.mark.parametrize("family", ["tabbyapi", "radiance"])
def test_runtime_frames_show_only_applicable_controls_when_reopening_a_saved_profile(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, size: tuple[int, int], mode: str, family: str
) -> None:
    if family == "radiance":
        gpu = replace(DEVICE, vram_bytes=32 << 30)
        monkeypatch.setattr(Hardware, "gpus", lambda _: (gpu,))
    backend, original, _ = configured(tmp_path, family, External(), monkeypatch)
    if family == "tabbyapi":
        draft = replace(original.draft, settings=(("context", 8192), ("cache_bits", 6)))
    else:
        draft = replace(original.draft, settings=(("context", 32768),))
    profile = backend.profiles().edit(original.id, original.revision, draft)
    app = mounted_editor(backend, monkeypatch, mode)
    capture = partial(capture_frame, app, tmp_path, mode)

    async def exercise() -> None:
        async with app.run_test(size=size) as pilot:
            await open_editor(pilot, app, profile)
            assert await pilot.click("#profile-more")
            context = app.screen.query_one("#profile-context", Input)
            assert await pilot.click(context)
            await pilot.press("end")
            if family == "tabbyapi":
                await focus_control(pilot, app.screen.query_one("#profile-cache-bits", Select))
                text = capture(
                    "P08",
                    "6 bits",
                    "TabbyAPI settings",
                    "8192",
                    "tokens · Saved",
                    "KV cache precision",
                    "Draft model",
                    "Off",
                )
            else:
                assert app.focused is context
                text = capture(
                    "P09", "32768", "Radiance settings", "tokens · Saved", "i8", "One text slot"
                )
                assert "Estimated VRAM" in text
                assert "32 GiB" in text
                assert "exceeds VRAM" not in text
                assert "KV cache precision" not in text
                assert "Draft model" not in text
            assert "CPU vision" not in text
            assert "MTP drafting" not in text
            assert ("Ctrl+S Save" if family == "tabbyapi" else "Enter Save profile") in text
            assert "Esc Back" in text

    asyncio.run(exercise())


def test_repair_frame_keeps_the_precision_reset_reachable_when_drafting_is_disabled(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, size: tuple[int, int], mode: str
) -> None:
    backend, original, _ = configured(tmp_path, "tabbyapi", External(), monkeypatch)
    source = write_model(tmp_path / "draft", native=False, split=True)
    job = queue_import(backend, source, "draft")
    assert backend.run_worker(job.job_id, 1).state == JobState.SUCCEEDED
    variants = backend.editor().materials.models.catalog.list(Kind.VARIANT)
    (asset,) = (model for model in variants if model.id != original.draft.model)
    draft = replace(
        original.draft,
        assets=(("draft", asset.id),),
        settings=(("context", 8192), ("cache_bits", 6), ("draft", True), ("draft_bits", 5)),
    )
    profile = backend.profiles().edit(original.id, original.revision, draft)
    app = mounted_editor(backend, monkeypatch, mode)

    async def exercise() -> None:
        async with app.run_test(size=size) as pilot:
            await open_editor(pilot, app, profile)
            assert await pilot.click("#profile-more")
            editor = app.screen
            toggle = editor.query_one("#profile-draft", Checkbox)
            assert toggle.value
            assert await pilot.click(toggle)
            await settle(pilot)
            assert not toggle.value
            await pilot.press("f5")
            await settle(pilot)
            assert app.screen.id == "settings"
            reset = app.screen.query_one(".setting-reset", Button)
            await focus_control(pilot, reset)
            text = capture_frame(
                app,
                tmp_path,
                mode,
                "P11",
                "Reset this value",
                "Draft conversion precision",
                "Requires Draft model",
                "Apply draft",
                "Back",
            )
            assert re.search(r"\b5\b", text)
            assert not app.screen.query("Input")
            assert app.screen.get_widget_at(*reset.region.offset)[0] is reset
            assert await pilot.click("#settings-back")
            await settle(pilot)
            assert app.screen is editor
            assert app.focused is toggle
            assert not toggle.value
            assert editor.query_one("#profile-context", Input).value == "8192"

    asyncio.run(exercise())
    assert backend.profiles().get(profile.id) == profile
