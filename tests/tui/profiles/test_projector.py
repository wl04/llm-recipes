import asyncio
from dataclasses import replace
from pathlib import Path

import pytest

from llm_recipes import bootstrap
from llm_recipes.application.catalog import Kind
from llm_recipes.application.contracts import JobState, Request
from llm_recipes.tui.reviews.view import ReviewScreen
from tests.instances.external import External
from tests.instances.test_cli import call
from tests.instances.test_prepare import selected
from tests.instances.test_projector import PIN, SOURCE, setup_projector
from tests.instances.test_projector_pins import manifest
from tests.instances.test_runtime import approve, preview
from tests.tui.instances.test_managed import settle
from tests.tui.profiles.test_editor import ui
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


@pytest.mark.parametrize("size", [(80, 24), (120, 30), (160, 45)])
@pytest.mark.parametrize("mode", ["dark", "light", "mono"])
def test_prepare_reviews_only_missing_projector_conversion_when_other_inputs_are_verified(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, size: tuple[int, int], mode: str
) -> None:
    run = External()
    backend, profile, transfer = setup_projector(tmp_path, monkeypatch, run, enabled=False)
    request = Request("prepare", profile.id)
    seed = approve(backend, preview(backend, request), "seed-installed-runtime-and-pack")
    assert backend.run_worker(seed, 1).state == JobState.SUCCEEDED
    blobs = backend.store.roots.data / "blobs"
    blobs.mkdir(mode=0o700, exist_ok=True)
    projector = blobs / PIN.sha256
    projector.write_bytes(SOURCE)
    projector.chmod(0o600)
    draft = replace(profile.draft, settings=(("vision", True),))
    saved = backend.profiles().edit(profile.id, profile.revision, draft)
    review = preview(backend, request)
    (step,) = review.steps
    assert step.kind == "convert"
    assert dict(step.inputs)["role"] == "projector"
    effects = tuple(run.effects)
    if mode == "mono":
        monkeypatch.setenv("NO_COLOR", "1")
    else:
        monkeypatch.delenv("NO_COLOR", raising=False)
    app = ui(backend)
    app.theme = "textual-light" if mode == "light" else "textual-dark"

    async def exercise() -> None:
        async with app.run_test(size=size) as pilot:
            await wait_for_profile(pilot, app, saved.id, saved.revision)
            app.save_screenshot("P05.svg", path=str(tmp_path))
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
            assert "Reuse verified runtime image and conversion" in decision
            assert "network not planned" in decision
            assert "Download base" not in decision
            assert "Build image" not in decision
            assert "No service will start" in decision
            app.save_screenshot("P06.svg", path=str(tmp_path))
            await pilot.press("s")
            app.save_screenshot("P06-details.svg", path=str(tmp_path))

    asyncio.run(exercise())
    assert tuple(run.effects) == effects
    assert not transfer.offsets
