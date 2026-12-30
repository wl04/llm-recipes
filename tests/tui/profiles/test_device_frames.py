"""Pair mounted GPU choices, recovery and VRAM warnings with Proposal C."""

import asyncio
from dataclasses import replace
from pathlib import Path

import pytest
from textual.widgets import Input, OptionList, Static

from llm_recipes.application.contracts import GPU
from llm_recipes.domain.contracts import Problem, Reason
from scripts.ui_preview import SIZES
from tests.instances.external import DEVICE, External, Hardware
from tests.instances.test_prepare import selected
from tests.instances.test_providers import configured
from tests.tui.instances.test_managed import settle
from tests.tui.profiles.test_editor_frames import capture_frame, mounted_editor
from tests.tui.profiles.test_native_frames import open_editor
from tests.tui.reviews.visual_report import MODES
from tests.tui.shell.test_shell import check_bar

pytestmark = [
    pytest.mark.layout,
    pytest.mark.parametrize("size", SIZES.items()),
    pytest.mark.parametrize("mode", MODES),
]

FIRST = replace(DEVICE, host="a" * 64, unique_id=1234567890123456789)
SECOND = replace(
    FIRST, pci="0000:05:00.0", unique_id=FIRST.unique_id + 1, render="/dev/dri/renderD131"
)


@pytest.mark.parametrize("frame", ["G01", "G03"])
def test_device_picker_keeps_the_choice_explicit_when_previewing_another_gpu(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, size: tuple[int, int], mode: str, frame: str
) -> None:
    backend, original = selected(tmp_path, External())
    devices: tuple[GPU, ...] = (FIRST, SECOND)
    monkeypatch.setattr(Hardware, "gpus", lambda self: devices)
    profile = backend.profiles().edit(
        original.id, original.revision, replace(original.draft, device=FIRST.claim)
    )
    if frame == "G03":
        devices = (SECOND,)
    app = mounted_editor(backend, monkeypatch, mode)

    async def exercise() -> None:
        async with app.run_test(size=size) as pilot:
            await open_editor(pilot, app, profile, device_blocker=frame == "G03")
            editor = app.screen
            name = editor.query_one("#profile-name", Input)
            await pilot.press("end", "x", "f4")
            await settle(pilot)
            picker = app.screen
            assert picker.id == "picker"
            capture_frame(
                app,
                tmp_path,
                mode,
                frame,
                devices[0].pci,
                "Compatible GPUs" if frame == "G01" else "Available replacement",
                FIRST.pci if frame == "G01" else f"{FIRST.pci} unavailable",
                SECOND.pci,
                "Focused device",
                devices[0].render,
                "Estimated VRAM",
                "Enter Use device",
                "Esc Back",
            )
            choices = picker.query_one(OptionList)
            assert app.focused is choices
            if frame == "G01":
                await pilot.press("down")
                await settle(pilot)
            preview = picker.query_one("#device-preview", Static)
            assert SECOND.render in str(preview.content)
            assert SECOND.render in check_bar(app)

            await pilot.resize_terminal(80, 24)
            x, y = picker.query_one("#picker-choose").region.center
            await pilot.resize_terminal(79, 24)
            await pilot.press("enter")
            await pilot.click(offset=(int(x), int(y)))
            assert app.screen.id == "guard"
            await pilot.resize_terminal(*size)
            await settle(pilot)
            assert app.screen is picker
            assert app.focused is choices
            assert SECOND.render in check_bar(app)

            await pilot.press("escape")
            await settle(pilot)
            assert app.screen is editor
            assert name.has_focus
            assert name.value == "Localx"
            assert FIRST.pci in check_bar(app)

            await pilot.press("f4")
            await settle(pilot)
            await pilot.press("end")
            assert await pilot.click("#picker-choose")
            await settle(pilot)
            assert app.screen is editor
            assert name.value == "Localx"
            text = check_bar(app)
            assert SECOND.pci in text
            assert "Estimated VRAM" in text

    asyncio.run(exercise())
    assert backend.profiles().get(profile.id) == profile


@pytest.mark.parametrize(
    ("frame", "blocker"), [("G02", "No compatible GPU"), ("G04", "Cannot inspect GPUs")]
)
def test_device_recheck_restores_the_estimate_when_the_saved_gpu_returns(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    size: tuple[int, int],
    mode: str,
    frame: str,
    blocker: str,
) -> None:
    backend, profile = selected(tmp_path, External())
    devices: tuple[GPU, ...] | None = () if frame == "G02" else None

    def observe(_host: Hardware) -> tuple[GPU, ...]:
        if devices is None:
            raise Problem(Reason.DENIED, "Host access denied")
        return devices

    monkeypatch.setattr(Hardware, "gpus", observe)
    app = mounted_editor(backend, monkeypatch, mode)

    async def exercise() -> None:
        nonlocal devices
        async with app.run_test(size=size) as pilot:
            await open_editor(pilot, app, profile, device_blocker=frame == "G02")
            editor = app.screen
            name = editor.query_one("#profile-name", Input)
            await pilot.press("end", "x")
            await settle(pilot)
            text = capture_frame(app, tmp_path, mode, frame, "Localx", blocker, "F4", "Esc Back")
            assert "Estimated VRAM" not in text

            devices = (DEVICE,)
            await pilot.press("f4")
            await settle(pilot)
            assert app.screen is editor
            assert app.focused is name
            assert name.value == "Localx"
            text = check_bar(app)
            assert blocker not in text
            assert DEVICE.pci in text
            assert "Estimated VRAM" in text

    asyncio.run(exercise())
    assert backend.profiles().get(profile.id) == profile


def test_device_warning_keeps_save_visible_when_projected_use_exceeds_vram(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, size: tuple[int, int], mode: str
) -> None:
    backend, original, _ = configured(tmp_path, "radiance", External(), monkeypatch)
    draft = replace(original.draft, settings=(("context", 32768),))
    profile = backend.profiles().edit(original.id, original.revision, draft)
    app = mounted_editor(backend, monkeypatch, mode)

    async def exercise() -> None:
        async with app.run_test(size=size) as pilot:
            await open_editor(pilot, app, profile)
            await pilot.press("end")
            await settle(pilot)
            capture_frame(
                app,
                tmp_path,
                mode,
                "P12",
                "API",
                DEVICE.pci,
                "16 GiB",
                "Estimated VRAM",
                "Projected GPU",
                "Enter Save profile",
                "Esc Back",
            )

    asyncio.run(exercise())
