import asyncio
from dataclasses import replace
from pathlib import Path

import pytest

from llm_recipes import bootstrap
from llm_recipes.application.catalog import Kind
from llm_recipes.tui.reviews.view import ReviewScreen
from tests.instances.external import External
from tests.instances.test_cli import call
from tests.instances.test_prepare import selected
from tests.instances.test_projector_pins import manifest
from tests.tui.instances.test_managed import settle
from tests.tui.profiles.test_editor import ui
from tests.tui.shell.test_shell import check_bar
from tests.tui.waits import wait_for_profile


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
            assert "download" in str(screen.body.content)
            assert "build-image" in str(screen.body.content)
            assert "convert" in str(screen.body.content)
            assert screen.query_one("#review-prepare").display
            check_bar(app)

    asyncio.run(exercise())
    assert not run.effects
    assert not (backend.store.roots.data / "blobs").exists()
