import asyncio
from dataclasses import replace
from pathlib import Path
from threading import Event

import pytest

from llm_recipes import bootstrap
from llm_recipes.application.catalog import Kind
from llm_recipes.application.contracts import JobState, Request
from llm_recipes.tui.reviews.view import ReviewScreen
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
            await pilot.press("p")
            await settle(pilot)
            screen = app.screen
            assert isinstance(screen, ReviewScreen)
            assert screen.submission
            assert screen.submission.review.digest == review["digest"]
            assert not screen.submission.review.blockers
            assert pin.url in str(screen.evidence.content)
            assert pin.sha256 in str(screen.evidence.content)
            evidence = str(screen.evidence.content)
            assert f"/blobs/{pin.sha256} → /model/vision.gguf (read-only)" in evidence
            assert "/conversions/{intent} → /output (read-write)" in evidence
            assert "→ /runtime (read-only)" in evidence
            decision = " ".join(rendered(app).split())
            assert "Download asset" in decision
            assert "Build image" in decision
            assert "Convert projector" in decision
            assert screen.query_one("#review-prepare").display
            check_bar(app)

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
            capture_frame(app, captures, mode, "P05", saved.draft.name, "Review preparation")
            assert app.query_one("#shell-details").has_class("-recommended")
            assert not app.query_one("#shell-start").has_class("-recommended")
            await pilot.press("p")
            await wait_until(
                pilot, lambda: "Approve preparation" in rendered(app), "Prepare review"
            )

            decision = " ".join(rendered(app).split())
            assert isinstance(app.screen, ReviewScreen)
            assert app.screen.submission
            assert app.screen.submission.review == review
            assert app.focused is app.screen.query_one("#review-back")
            assert "Convert projector" in decision
            assert "Q8_0 CPU projector" in decision
            assert "GPU at start: ~" in decision
            assert "Reuse verified runtime image, conversion, model" in decision
            assert "network not planned" in decision
            assert "Download base" not in decision
            assert "Build image" not in decision
            assert "No service will start" in decision
            capture_frame(
                app,
                captures,
                mode,
                "P06",
                "Back",
                saved.draft.name,
                saved.draft.device,
                saved.id,
                f"r{saved.revision}",
                "projector source",
                "Approve preparation",
            )
            await pilot.press("s")
            app.save_screenshot("P06-details.svg", path=str(captures))
            await pilot.press("escape")
            assert tuple(run.effects) == effects
            assert await pilot.click("#review-prepare")
            await wait_until(pilot, lambda: "View job" in rendered(app), "Prepare receipt")
            origin = app.screen
            (job,) = [j for j in backend.jobs.recent() if j.review == review]
            assert job.state == JobState.QUEUED

            worker = asyncio.create_task(
                asyncio.to_thread(backend.run_worker, job.id, job.revision)
            )
            try:
                await wait_until(
                    pilot,
                    lambda: converting.is_set() and "Running: Convert projector" in rendered(app),
                    "running projector conversion",
                )
                running = " ".join(rendered(app).split())
                back = origin.query_one("#review-back")
                assert app.focused is back
                assert f"Prepare {saved.id} / r{saved.revision}" in running
                assert job.id in running
                assert "0 of 1 steps complete" in running
                assert "View job" in running
                assert "Details" in running
                assert "%" not in running
                capture_frame(app, captures, mode, "P06A", "Back", job.id, "Convert projector")
            finally:
                release_conversion.set()
                finished = await worker

            assert finished.state == JobState.SUCCEEDED, finished.progress
            await wait_until(
                pilot, lambda: "Preparation complete" in rendered(app), "Prepare outcome"
            )
            done = " ".join(rendered(app).split())
            assert app.screen is origin
            assert app.focused is back
            assert job.id in done
            assert "1 of 1 steps complete" in done
            assert "No persistent service was started" in done
            assert "View job" in done
            capture_frame(app, captures, mode, "P07", "Back", "Preparation complete", job.id)

            await pilot.press("escape")
            await wait_for_profile(pilot, app, saved.id, saved.revision)
            await wait_until(
                pilot,
                lambda: "Prepared. Review the saved profile." in rendered(app),
                "prepared profile",
            )
            assert "Review start" in rendered(app)
            assert app.query_one("#shell-details").has_class("-recommended")
            app.save_screenshot("P07-profile.svg", path=str(captures))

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
            await pilot.press("p")
            await settle(pilot)

            decision = capture_frame(
                app,
                tmp_path,
                "dark",
                "P06",
                "Back",
                gpu.pci,
                "estimated demand",
                "Convert model",
                "Convert projector",
                "Disk peak",
                "Approve preparation",
            )
            assert ("Download asset" not in decision) == cached_source
            assert not app.screen.query_one("#review-prepare").disabled
            assert await pilot.click("#review-prepare")
            await wait_until(pilot, lambda: "View job" in rendered(app), "Prepare receipt")
            (job,) = [job for job in backend.jobs.recent() if job.review.operation == "prepare"]
            assert job.review == review

    asyncio.run(exercise())
    assert not run.effects
