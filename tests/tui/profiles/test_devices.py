"""GPU evidence and draft-only decisions in the mounted profile editor."""

import asyncio
from dataclasses import replace
from pathlib import Path
from threading import Event

import pytest
from textual.widgets import Static

from llm_recipes.application.catalog import Kind
from llm_recipes.application.contracts import GPU, JobState, Request
from llm_recipes.application.models.importing import import_request
from llm_recipes.domain.contracts import Problem, Reason
from llm_recipes.tui.components.picker import ResourcePicker
from llm_recipes.tui.workspaces.profiles.editor import Editor
from tests.instances.external import DEVICE, External, Hardware
from tests.instances.test_prepare import selected
from tests.instances.test_providers import release
from tests.instances.test_runtime import approve, preview
from tests.models.fixtures import gguf as unsupported_gguf
from tests.tui.instances.test_managed import settle
from tests.tui.profiles.test_editor import highlight_runtime, select, ui
from tests.tui.profiles.test_editor_frames import capture_frame, mounted_editor
from tests.tui.shell.test_shell import PRINCIPAL, rendered
from tests.tui.waits import wait_for_profile, wait_until

OTHER = replace(DEVICE, unique_id=43, pci="0000:05:00.0", render="/dev/dri/renderD131")
UNSUPPORTED = replace(OTHER, gfx="gfx1100")


@pytest.mark.parametrize("size", PRINCIPAL)
@pytest.mark.parametrize("compatible", [True, False])
def test_save_requires_compatible_gpu_when_inventory_contains_unsupported_device(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, size: tuple[int, int], compatible: bool
) -> None:
    backend, original = selected(tmp_path, External())
    backend.profiles().remove(original.id, original.revision)
    devices = (UNSUPPORTED, DEVICE) if compatible else (UNSUPPORTED,)
    monkeypatch.setattr(Hardware, "gpus", lambda _: devices)
    jobs = backend.jobs.recent()
    app = ui(backend)

    async def exercise() -> None:
        async with app.run_test(size=size) as pilot:
            await settle(pilot)
            await pilot.press("n")
            await settle(pilot)
            editor = app.screen
            assert isinstance(editor, Editor)
            editor.name_input.value = "New local profile"
            await select(pilot, "f3")
            await select(pilot, "f2")
            if compatible:
                assert "Estimated VRAM" in rendered(app)
                assert DEVICE.pci in rendered(app)
            else:
                await pilot.press("f4")
                await settle(pilot)
                assert app.screen is editor
                assert "No compatible GPU" in rendered(app)
            await pilot.press("ctrl+s")
            await settle(pilot)

            records = backend.profiles().catalog.list(Kind.PROFILE)
            if compatible:
                (record,) = records
                assert backend.profiles().get(record.id).hardware == DEVICE
            else:
                assert not records
                assert app.screen is editor
            assert backend.jobs.recent() == jobs

    asyncio.run(exercise())


@pytest.mark.parametrize("denied", [True, False])
def test_recheck_preserves_edits_when_original_device_returns(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, denied: bool
) -> None:
    backend, profile = selected(tmp_path, External())
    restored = False

    def inventory(_: Hardware) -> tuple[GPU, ...]:
        if restored:
            return (DEVICE,)
        if denied:
            raise Problem(Reason.DENIED, "Device inventory denied")
        return ()

    monkeypatch.setattr(Hardware, "gpus", inventory)
    app = ui(backend)

    async def exercise() -> None:
        nonlocal restored
        async with app.run_test(size=(80, 24)) as pilot:
            await settle(pilot)
            await pilot.press("u")
            await settle(pilot)
            editor = app.screen
            assert isinstance(editor, Editor)
            editor.name_input.value = "Keep me"
            editor.context_input.value = "2048"
            await settle(pilot)
            assert ("Cannot inspect GPUs" if denied else "No compatible GPU") in rendered(app)
            await pilot.press("ctrl+s")
            await settle(pilot)
            assert app.screen is editor
            assert backend.profiles().get(profile.id) == profile

            restored = True
            await pilot.press("f4")
            await settle(pilot)

            assert app.screen is editor
            assert "Estimated VRAM" in rendered(app)
            assert "context 2048" in rendered(app)
            assert editor.name_input.value == "Keep me"
            assert backend.profiles().get(profile.id) == profile

    asyncio.run(exercise())


@pytest.mark.parametrize("size", PRINCIPAL)
def test_device_picker_binds_only_confirmed_gpu_when_labels_match(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, size: tuple[int, int]
) -> None:
    backend, profile = selected(tmp_path, External())
    monkeypatch.setattr(Hardware, "gpus", lambda _: (DEVICE, OTHER))
    jobs = backend.jobs.recent()
    app = ui(backend)

    async def exercise() -> None:
        async with app.run_test(size=size) as pilot:
            await settle(pilot)
            await pilot.press("u")
            await settle(pilot)
            editor = app.screen
            assert isinstance(editor, Editor)
            editor.native["vision"].control.focus()
            editor.context_input.value = "2048"
            await pilot.pause()
            await settle(pilot)
            for confirm in (False, True):
                await pilot.press("f4")
                await settle(pilot)
                await pilot.press("down")
                await settle(pilot)
                device_preview = rendered(app)
                assert OTHER.render in device_preview
                assert "Estimated VRAM" in device_preview
                assert backend.profiles().get(profile.id) == profile
                await pilot.press("enter" if confirm else "escape")
                await settle(pilot)
                assert isinstance(app.screen, Editor)
                assert app.screen is editor
                if confirm:
                    assert app.focused is editor.evidence
                    await pilot.press("enter")
                    await settle(pilot)
                    assert app.screen is editor
                assert (OTHER.pci if confirm else DEVICE.pci) in rendered(app)
                assert editor.context_input.value == "2048"
                assert backend.profiles().get(profile.id) == profile
            await pilot.press("ctrl+s")
            await settle(pilot)

            saved = backend.profiles().get(profile.id)
            assert saved.hardware == OTHER
            assert saved.draft.device == OTHER.claim
            assert saved.draft.settings == (("context", 2048),)
            assert saved.revision == 2
            assert backend.jobs.recent() == jobs
            await wait_for_profile(pilot, app, saved.id, saved.revision)

            await wait_until(pilot, lambda: "Enter Prepare" in rendered(app), "saved decision")
            decision = rendered(app)
            assert OTHER.claim in decision
            assert DEVICE.claim not in decision
            assert saved.draft.name in decision
            assert "r2" in decision
            assert backend.jobs.recent() == jobs
            review = preview(backend, Request("prepare", saved.id))
            assert await pilot.click("#shell-prepare")
            await settle(pilot)
            (job,) = [job for job in backend.jobs.recent() if job not in jobs]
            assert job.review == review
            assert job.state == JobState.QUEUED

    asyncio.run(exercise())


def test_edit_focuses_model_when_registered_release_rejects_its_format(tmp_path: Path) -> None:
    backend, profile = selected(tmp_path, External())
    other = release(backend, "tabbyapi", tmp_path / "other")
    saved = backend.profiles().edit(profile.id, 1, replace(profile.draft, release=other))
    app = ui(backend)

    async def exercise() -> None:
        async with app.run_test(size=(80, 24)) as pilot:
            await settle(pilot)
            await wait_until(pilot, lambda: "Enter Edit profile" in rendered(app), "model blocker")

            await pilot.press("enter")
            await settle(pilot)

            assert app.focused is app.screen.query_one("#profile-model")
            assert "Expected safetensors" in rendered(app)

    asyncio.run(exercise())
    assert backend.profiles().get(profile.id) == saved


@pytest.mark.parametrize("change", ["context", "model", "release"])
def test_editor_ignores_late_estimate_after_draft_change(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, change: str
) -> None:
    backend, profile = selected(tmp_path, External())
    original = profile.draft
    if change == "release":
        other = release(backend, "tabbyapi", tmp_path / "other")
        profile = backend.profiles().edit(profile.id, 1, replace(original, release=other))
    elif change == "model":
        path = tmp_path / "other.gguf"
        path.write_bytes(unsupported_gguf("foreign"))
        request = import_request((path,), "symlink")
        job = approve(backend, preview(backend, request), "another-model")
        assert backend.run_worker(job, 1).state == JobState.SUCCEEDED
        variants = backend.profiles().catalog.list(Kind.VARIANT)
        other = next(v.id for v in variants if v.id != original.model)
        profile = backend.profiles().edit(profile.id, 1, replace(original, model=other))
    started, resume, finished = Event(), Event(), Event()

    def memory(_: Hardware) -> int:
        if not started.is_set():
            started.set()
            assert resume.wait(5)
            finished.set()
            return 1 << 30
        return 64 << 30

    monkeypatch.setattr(Hardware, "memory", memory)
    app = ui(backend)

    async def exercise() -> None:
        async with app.run_test(size=(80, 24)) as pilot:
            await settle(pilot)
            await pilot.press("u")
            try:
                assert await asyncio.to_thread(started.wait, 2)
                editor = app.screen
                assert isinstance(editor, Editor)
                if change == "context":
                    editor.context_input.value = "2048"
                else:
                    await pilot.press("f2" if change == "model" else "f3")
                    await settle(pilot)
                    if change == "release":
                        await highlight_runtime(pilot, original.release)
                    else:
                        picker = app.screen
                        assert isinstance(picker, ResourcePicker)
                        picker.choices.highlighted = next(
                            i
                            for i, item in enumerate(picker.targets)
                            if item and item.key == original.model
                        )
                    await pilot.press("enter")
                await wait_until(pilot, lambda: "Eligible" in rendered(app), "new estimate")
            finally:
                resume.set()
            assert await asyncio.to_thread(finished.wait, 2)
            await settle(pilot)

            assert "Eligible: compatible / fits" in rendered(app)
            assert ("context 2048" if change == "context" else "context 8192") in rendered(app)
            assert backend.profiles().get(profile.id) == profile

    asyncio.run(exercise())


@pytest.mark.parametrize("unknown", [True, False])
def test_save_preserves_references_when_capacity_is_unknown_or_overrun(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, unknown: bool
) -> None:
    gpu = replace(DEVICE, host="a" * 64, vram_bytes=DEVICE.vram_bytes if unknown else 1 << 30)
    monkeypatch.setattr("tests.instances.test_prepare.DEVICE", gpu)
    monkeypatch.setattr(Hardware, "gpus", lambda _: (gpu,))
    backend, profile = selected(tmp_path, External())
    if unknown:
        monkeypatch.setattr(Hardware, "memory", lambda _: None)
    jobs = backend.jobs.recent()
    app = mounted_editor(backend, monkeypatch, "dark")

    async def exercise() -> None:
        async with app.run_test(size=(80, 24)) as pilot:
            await settle(pilot)
            await pilot.press("u")
            await settle(pilot)
            before = rendered(app)
            if unknown:
                assert "Launch blocked" in before
                assert "missing or stale capacity" in before
                assert "0.00 GiB" not in before
            else:
                assert "Projected GPU use exceeds VRAM" in before
            await pilot.press("ctrl+s")
            await settle(pilot)

            saved = backend.profiles().get(profile.id)
            assert saved.hardware == gpu
            assert saved.revision == 2
            assert backend.jobs.recent() == jobs
            await wait_for_profile(pilot, app, saved.id, saved.revision)
            await settle(pilot)

            decision = capture_frame(app, tmp_path, "dark", "P06", "Local", gpu.pci)
            assert "r2" in decision
            if unknown:
                assert "missing or stale capacity" in decision
                assert "Enter Prepare" not in decision
            else:
                assert "estimated demand" in decision
                assert "(warning)" in decision
                assert "Enter Prepare Local" in decision
            assert backend.jobs.recent() == jobs
            await pilot.press("i")
            await settle(pilot)
            assert gpu.claim in str(app.screen.query_one("#profile-facts", Static).content)
            await pilot.press("escape")
            if not unknown:
                await wait_until(
                    pilot, lambda: "Enter Prepare" in rendered(app), "return to Prepare"
                )
                assert await pilot.click("#shell-prepare")
                await settle(pilot)
                (job,) = [job for job in backend.jobs.recent() if job not in jobs]
                assert job.review.operation == "prepare"

    asyncio.run(exercise())


@pytest.mark.parametrize("size", PRINCIPAL)
def test_save_requires_explicit_choice_when_new_draft_has_two_matching_gpus(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, size: tuple[int, int]
) -> None:
    backend, original = selected(tmp_path, External())
    backend.profiles().remove(original.id, original.revision)
    first = replace(DEVICE, host="a" * 64, unique_id=1234567890123456789)
    second = replace(OTHER, host=first.host, unique_id=first.unique_id + 1)
    monkeypatch.setattr(Hardware, "gpus", lambda _: (first, second))
    app = ui(backend)

    async def exercise() -> None:
        async with app.run_test(size=size) as pilot:
            await settle(pilot)
            await pilot.press("n")
            await settle(pilot)
            editor = app.screen
            assert isinstance(editor, Editor)
            name = editor.name_input
            name.value = "Two cards"
            await select(pilot, "f2")
            await select(pilot, "f3")
            for action in ("escape", "enter"):
                await pilot.press("ctrl+s")
                await settle(pilot)
                assert app.screen is editor
                assert not backend.profiles().catalog.list(Kind.PROFILE)
                if action == "escape":
                    assert await pilot.click("#profile-device")
                else:
                    name.focus()
                    await pilot.press("enter")
                await settle(pilot)
                assert "Enter Use device" in rendered(app)
                assert first.pci in rendered(app)
                assert second.pci in rendered(app)
                await pilot.press("down", action)
                await settle(pilot)
            await pilot.press("ctrl+s")
            await settle(pilot)

            (record,) = backend.profiles().catalog.list(Kind.PROFILE)
            assert backend.profiles().get(record.id).hardware == second

    asyncio.run(exercise())


def test_picker_restarts_preview_when_resize_interrupts_replacement_inspection(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    backend, profile = selected(tmp_path, External())
    started, resume = Event(), Event()

    def memory(_: Hardware) -> int:
        if not started.is_set():
            started.set()
            assert resume.wait(5)
        return 64 << 30

    monkeypatch.setattr(Hardware, "gpus", lambda _: (OTHER,))
    monkeypatch.setattr(Hardware, "memory", memory)
    app = ui(backend)

    async def exercise() -> None:
        async with app.run_test(size=(80, 24)) as pilot:
            await settle(pilot)
            await pilot.press("u")
            await settle(pilot)
            try:
                await pilot.press("f4")
                assert await asyncio.to_thread(started.wait, 2)
                await pilot.resize_terminal(80, 23)
                assert app.screen.id == "guard"
                await pilot.resize_terminal(80, 24)
            finally:
                resume.set()
            await settle(pilot)

            assert OTHER.render in rendered(app)
            assert "Estimated VRAM" in rendered(app)
            assert backend.profiles().get(profile.id) == profile

    asyncio.run(exercise())
