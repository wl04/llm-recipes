import asyncio
from dataclasses import replace
from pathlib import Path
from threading import Event

import pytest
from textual.widgets import Static

from llm_recipes import bootstrap
from llm_recipes.application.catalog import Kind
from llm_recipes.application.contracts import JobState, Request
from tests.instances.external import DEVICE, External, Hardware, Process
from tests.instances.test_cli import call
from tests.instances.test_prepare import selected
from tests.instances.test_projector import PIN, SOURCE, setup_projector
from tests.instances.test_projector_pins import manifest
from tests.instances.test_runtime import approve, preview
from tests.tui.instances.test_managed import settle
from tests.tui.profiles.test_editor import ui
from tests.tui.profiles.test_editor_frames import capture_frame, mounted_editor
from tests.tui.shell.test_shell import check_bar, rendered
from tests.tui.waits import wait_for_profile, wait_until


@pytest.mark.parametrize("size", [(80, 24), (120, 30)])
def test_projector_selects_pin_and_reviews_same_combined_plan_as_cli(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, size: tuple[int, int]
) -> None:
    from llm_recipes.application.models.sources import PinnedFile

    run = External()
    backend, profile = selected(tmp_path, run)
    monkeypatch.setattr(bootstrap, "launcher", lambda *a, **kw: backend)
    pin = PinnedFile(
        "vision.gguf",
        "https://example.invalid/v1/vision.gguf",
        907543008,
        "b1a82259702816a5330d7bd7607cd9676b11780e79ff7348c21103ff3ce49bd0",
    )
    models = backend.editor().materials.models
    key = models.pin_projector(manifest(tmp_path / "pin.json", pin))
    draft = replace(profile.draft, settings=(("vision", True),))
    backend.profiles().edit(profile.id, 1, draft)
    app = ui(backend)

    async def exercise() -> None:
        async with app.run_test(size=size) as pilot:
            await settle(pilot)
            await pilot.press("u")
            await settle(pilot)
            await pilot.press("f7")
            await settle(pilot)
            assert app.screen.id == "picker"
            await pilot.press("end", "enter")
            await settle(pilot)
            assert app.screen.id == "editor"
            await pilot.press("ctrl+s")
            await settle(pilot)
            saved = backend.profiles().get(profile.id)
            assert saved.draft.assets == (("projector", key),)
            await wait_for_profile(pilot, app, saved.id, saved.revision)
            assert not models.catalog.list(Kind.ARTIFACT)[-1].ownership
            review = call(tmp_path, "prepare", profile.id)
            await wait_until(pilot, lambda: "Enter Prepare" in rendered(app), "Prepare review")
            assert app.profile_flow
            assert app.profile_flow.attempt
            assert app.profile_flow.attempt.review.digest == review["digest"]
            assert not app.profile_flow.attempt.review.blockers
            decision = " ".join(check_bar(app).split())
            assert "Download asset" in decision
            assert "Build image" in decision
            assert "Convert projector" in decision
            assert "Enter Prepare" in decision

            await pilot.press("i")
            await settle(pilot)
            evidence = str(app.screen.query_one("#profile-facts", Static).content)
            assert pin.url in evidence
            assert pin.sha256 in evidence
            assert f"/blobs/{pin.sha256} → /model/vision.gguf (read-only)" in evidence
            assert "/conversions/{intent} → /output (read-write)" in evidence
            assert "→ /runtime (read-only)" in evidence

    asyncio.run(exercise())
    assert not run.effects
    assert not (backend.store.roots.data / "blobs").exists()


def cache_projector_source(root: Path) -> None:
    blobs = root / "blobs"
    blobs.mkdir(mode=0o700, exist_ok=True)
    projector = blobs / PIN.sha256
    projector.write_bytes(SOURCE)
    projector.chmod(0o600)


@pytest.mark.parametrize(
    "size", [(80, 24), (120, 30), (160, 45)], ids=["80x24", "120x30", "160x45"]
)
@pytest.mark.parametrize("mode", ["dark", "light", "mono"])
def test_prepare_reviews_only_missing_projector_conversion_when_other_inputs_are_verified(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, size: tuple[int, int], mode: str
) -> None:
    run = External()
    backend, profile, transfer = setup_projector(tmp_path, monkeypatch, run, enabled=False)
    request = Request("prepare", profile.id)
    seed = approve(backend, preview(backend, request), "seed-installed-runtime-and-pack")
    assert backend.run_worker(seed, 1).state == JobState.SUCCEEDED
    cache_projector_source(backend.store.roots.data)
    draft = replace(profile.draft, settings=(("vision", True),))
    saved = backend.profiles().edit(profile.id, profile.revision, draft)
    review = preview(backend, request)
    (step,) = review.steps
    assert step.kind == "convert"
    assert dict(step.inputs)["role"] == "projector"
    effects = tuple(run.effects)
    conversions_before = set(run.processes)
    converting = Event()
    release_conversion = Event()
    convert = Process.convert

    def hold_conversion(process: Process) -> None:
        assert process.args[-1] == "projector"
        converting.set()
        assert release_conversion.wait(20), "Projector conversion was not released"
        convert(process)

    monkeypatch.setattr(Process, "convert", hold_conversion)
    app = mounted_editor(backend, monkeypatch, mode)
    captures = tmp_path / f"{size[0]}x{size[1]}-{mode}"
    captures.mkdir()

    async def exercise() -> None:
        async with app.run_test(size=size) as pilot:
            await wait_for_profile(pilot, app, saved.id, saved.revision)
            await wait_until(pilot, lambda: "Enter Prepare" in rendered(app), "Prepare review")
            origin = app.screen
            assert app.profile_flow
            assert app.profile_flow.attempt
            assert app.profile_flow.attempt.review == review
            assert app.table.has_focus
            assert not app.screen.query_one("#shell-start").display
            decision = capture_frame(
                app,
                captures,
                mode,
                "P06",
                saved.draft.name,
                saved.draft.device,
                f"r{saved.revision}",
                "Convert projector",
                "Q8_0 CPU projector",
                "GiB (fits) at start",
                "Reuse verified runtime image, conversion, model, projector source",
                "network not planned",
                "No service will start",
                "Enter Prepare",
            )
            assert "Download base" not in decision
            assert "Build image" not in decision
            await pilot.press("i")
            await settle(pilot)
            evidence = str(app.screen.query_one("#profile-facts", Static).content)
            assert saved.id in evidence
            assert review.digest in evidence
            app.save_screenshot("P06-details.svg", path=str(captures))
            await pilot.press("escape")
            await wait_until(pilot, lambda: "Enter Prepare" in rendered(app), "return from Details")
            assert tuple(run.effects) == effects
            assert await pilot.click("#shell-prepare")
            await wait_until(pilot, lambda: "Queued" in rendered(app), "Prepare receipt")
            (job,) = [j for j in backend.jobs.recent() if j.review == review]
            assert job.state == JobState.QUEUED

            worker = asyncio.create_task(
                asyncio.to_thread(backend.run_worker, job.id, job.revision)
            )
            try:
                await wait_until(
                    pilot,
                    lambda: converting.is_set() and "Running" in rendered(app),
                    "running projector conversion",
                )
                running = " ".join(rendered(app).split())
                assert app.screen is origin
                assert app.table.has_focus
                assert f"Revision {saved.revision}" in running
                assert "View job" in running
                assert "%" not in running
                capture_frame(
                    app, captures, mode, "P06A", saved.draft.name, "Running", "Convert projector"
                )
                await pilot.press("j")
                await wait_until(pilot, lambda: job.id in rendered(app), "projector Job")
                assert app.screen.id == "job"
                assert "0 of 1 steps complete" in " ".join(rendered(app).split())
                await pilot.press("escape")
                await wait_until(pilot, lambda: app.screen is origin, "projector progress")
            finally:
                release_conversion.set()
                finished = await worker

            assert finished.state == JobState.SUCCEEDED, finished.progress
            await wait_until(pilot, lambda: "Enter Start" in rendered(app), "prepared profile")
            await wait_for_profile(pilot, app, saved.id, saved.revision)
            assert app.screen is origin
            assert app.table.has_focus
            assert app.profile_flow.attempt
            assert app.profile_flow.attempt.review.operation == "instances.start"
            capture_frame(
                app,
                captures,
                mode,
                "P07",
                saved.draft.name,
                "Prepared",
                "Enter Start",
                "127.0.0.1:5190",
            )
            assert not any(j.review.operation == "instances.start" for j in backend.jobs.recent())

    asyncio.run(exercise())
    assert run.effects[len(effects) :] == ["create", "start"]
    (conversion,) = set(run.processes) - conversions_before
    assert run.processes[conversion].args[-1] == "projector"
    assert not transfer.offsets


@pytest.mark.parametrize("cached_source", [False, True])
def test_prepare_allows_projected_overrun_when_both_conversions_are_missing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, cached_source: bool
) -> None:
    gpu = replace(DEVICE, host="a" * 64, vram_bytes=1 << 30)
    monkeypatch.setattr("tests.instances.test_prepare.DEVICE", gpu)
    monkeypatch.setattr(Hardware, "gpus", lambda _: (gpu,))
    run = External()
    backend, profile, _ = setup_projector(tmp_path, monkeypatch, run)
    if cached_source:
        cache_projector_source(backend.store.roots.data)
    review = preview(backend, Request("prepare", profile.id))
    assert len(review.steps) == (4 if cached_source else 5)
    assert not review.blockers
    app = mounted_editor(backend, monkeypatch, "dark")

    async def exercise() -> None:
        async with app.run_test(size=(80, 24)) as pilot:
            await wait_for_profile(pilot, app, profile.id, profile.revision)
            await wait_until(pilot, lambda: "Enlarge the terminal" in rendered(app), "clipped plan")
            assert "estimated demand" in rendered(app)
            assert not app.query_one("#shell-prepare").display
            await pilot.press("p", "enter")
            await settle(pilot)
            assert not any(j.review.operation == "prepare" for j in backend.jobs.recent())

            await pilot.resize_terminal(120, 30)
            await pilot.press("r")
            await wait_until(pilot, lambda: "Enter Prepare" in rendered(app), "Prepare review")

            decision = capture_frame(
                app,
                tmp_path,
                "dark",
                "P06",
                profile.draft.name,
                gpu.pci,
                "estimated demand",
                "Convert model",
                "Convert projector",
                "Disk peak",
                "Enter Prepare",
            )
            assert ("Download asset" not in decision) == cached_source
            assert await pilot.click("#shell-prepare")
            await wait_until(pilot, lambda: "Queued" in rendered(app), "Prepare receipt")
            (job,) = [job for job in backend.jobs.recent() if job.review.operation == "prepare"]
            assert job.review == review

    asyncio.run(exercise())
    assert not run.effects
