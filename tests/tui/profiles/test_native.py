import asyncio
from dataclasses import replace
from pathlib import Path

import pytest
from textual.widgets import Checkbox, Input

from llm_recipes.application.catalog import Kind
from llm_recipes.application.contracts import JobState
from llm_recipes.application.models.importing import import_request
from llm_recipes.tui.settings.editor import SettingsEditor
from llm_recipes.tui.workspaces.profiles.editor import Editor
from tests.adapters.tabbyapi.fixture import write_model
from tests.instances.external import External
from tests.instances.test_providers import configured
from tests.instances.test_runtime import approve, preview
from tests.tui.instances.test_managed import settle
from tests.tui.profiles.test_editor import ui
from tests.tui.shell.test_shell import PRINCIPAL, rendered
from tests.tui.waits import wait_until


@pytest.mark.parametrize("family", ["strata", "tabbyapi", "radiance"])
@pytest.mark.parametrize("size", PRINCIPAL)
def test_save_preserves_sparse_context_after_settings_round_trip(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, family: str, size: tuple[int, int]
) -> None:
    run = External()
    backend, profile, _ = configured(tmp_path, family, run, monkeypatch)
    app = ui(backend)

    async def exercise() -> None:
        async with app.run_test(size=size) as pilot:
            await settle(pilot)
            await pilot.press("u")
            await settle(pilot)
            editor = app.screen
            assert isinstance(editor, Editor)
            context = editor.query_one("#profile-context", Input)
            context.focus()
            await pilot.press("ctrl+a", "ctrl+k", "2", "0", "4", "8")
            await settle(pilot)
            assert context.value == "2048"
            for back in (True, False):
                await pilot.press("f5")
                await settle(pilot)
                modal = app.screen
                assert isinstance(modal, SettingsEditor)
                assert "context" not in modal.fields
                if back:
                    await pilot.press("escape")
                else:
                    assert await pilot.click("#settings-apply")
                await settle(pilot)
                assert context.value == "2048"
                assert editor.options() == (("context", 2048),)
                assert app.screen.id == "editor"
                assert backend.profiles().get(profile.id) == profile
            await pilot.press("ctrl+s")
            await settle(pilot)
            saved = backend.profiles().get(profile.id)
            assert saved.draft == replace(profile.draft, settings=(("context", 2048),))
            assert dict(saved.effective)["context"] == 2048
            await pilot.press("u")
            await settle(pilot)
            assert app.screen.query_one("#profile-context", Input).value == "2048"
            assert "Saved" in rendered(app)

    asyncio.run(exercise())
    assert not run.effects


@pytest.mark.parametrize("native", [True, False])
def test_settings_offers_conversion_only_for_unquantized_draft(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, native: bool
) -> None:
    run = External()
    backend, profile, _ = configured(tmp_path, "tabbyapi", run, monkeypatch)
    source = write_model(tmp_path / "draft", native=native, split=True)
    job = approve(backend, preview(backend, import_request((source,), "symlink")), "draft")
    assert backend.run_worker(job, 1).state == JobState.SUCCEEDED
    variants = backend.materials(backend.store.identity()).models.catalog.list(Kind.VARIANT)
    (asset,) = (v for v in variants if v.id != profile.draft.model)
    draft = replace(profile.draft, assets=(("draft", asset.id),))
    saved = backend.profiles().edit(profile.id, 1, draft)
    app = ui(backend)

    async def exercise() -> None:
        async with app.run_test(size=(120, 30)) as pilot:
            await settle(pilot)
            await pilot.press("u")
            await settle(pilot)
            assert not app.screen.query_one("#profile-draft", Checkbox).value
            assert await pilot.click("#profile-draft")
            await settle(pilot)
            assert ("Native EXL3" if native else "Unquantized") in rendered(app)
            await pilot.press("f5")
            await settle(pilot)
            assert isinstance(app.screen, SettingsEditor)
            precision = app.screen.fields.get("draft_bits")
            assert bool(precision and precision.display) is not native
            await pilot.press("escape")
            await settle(pilot)
            assert backend.profiles().get(profile.id) == saved

    asyncio.run(exercise())
    assert not run.effects


@pytest.mark.parametrize("size", PRINCIPAL)
def test_reset_preserves_selected_draft_and_cache_after_disabling_drafting(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, size: tuple[int, int]
) -> None:
    run = External()
    backend, profile, _ = configured(tmp_path, "tabbyapi", run, monkeypatch)
    original = replace(
        profile.draft,
        settings=(("context", 4096), ("cache_bits", 6), ("draft", True), ("draft_bits", 5)),
        assets=(("draft", profile.draft.model),),
    )
    saved = backend.profiles().edit(profile.id, 1, original)
    app = ui(backend)

    async def exercise() -> None:
        async with app.run_test(size=size) as pilot:
            await settle(pilot)
            await pilot.press("u")
            await settle(pilot)
            assert await pilot.click("#profile-draft")
            await settle(pilot)
            assert "F5" in rendered(app)
            await pilot.press("ctrl+s", "f5")
            await settle(pilot)
            assert "Requires Draft model" in rendered(app)
            assert await pilot.click("#settings-apply")
            await settle(pilot)
            assert app.focused is app.screen.query_one(".setting-reset")
            await pilot.press("enter")
            await settle(pilot)
            await wait_until(
                pilot,
                lambda: not app.screen.query_one("#settings-apply").has_class("-active"),
                "Apply button released after refusal",
            )
            assert await pilot.click("#settings-apply")
            await settle(pilot)
            assert backend.profiles().get(profile.id) == saved
            await pilot.press("ctrl+s")
            await settle(pilot)
            result = backend.profiles().get(profile.id)
            assert result.draft == replace(
                original, settings=(("cache_bits", 6), ("context", 4096), ("draft", False))
            )
            assert dict(result.effective)["draft_bits"] == 4

    asyncio.run(exercise())
    assert not run.effects


def test_save_refuses_invalid_context_and_stale_revision_after_repair(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    backend, profile, _ = configured(tmp_path, "strata", External(), monkeypatch)
    app = ui(backend)

    async def exercise() -> None:
        async with app.run_test(size=(80, 24)) as pilot:
            await settle(pilot)
            await pilot.press("u")
            await settle(pilot)
            context = app.screen.query_one("#profile-context", Input)
            context.value = "2049"
            await settle(pilot)
            assert "multiple of 256" in rendered(app)
            await pilot.press("ctrl+s")
            assert backend.profiles().get(profile.id) == profile
            context.value = "2048"
            await settle(pilot)
            await pilot.press("f5")
            await settle(pilot)
            updated = backend.profiles().edit(profile.id, 1, replace(profile.draft, name="Other"))
            assert await pilot.click("#settings-apply")
            await settle(pilot)
            await pilot.press("ctrl+s")
            await settle(pilot)
            assert context.value == "2048"
            assert "changed" in rendered(app).lower()
            assert backend.profiles().get(profile.id) == updated

    asyncio.run(exercise())


@pytest.mark.parametrize("size", PRINCIPAL)
def test_choose_mtp_preserves_disabled_switch_until_explicit_edit(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, size: tuple[int, int]
) -> None:
    run = External()
    backend, profile, _ = configured(tmp_path, "strata", run, monkeypatch)
    app = ui(backend)

    async def exercise() -> None:
        async with app.run_test(size=size) as pilot:
            await settle(pilot)
            await pilot.press("u")
            await settle(pilot)
            editor = app.screen
            assert isinstance(editor, Editor)
            mtp = editor.query_one("#profile-mtp", Checkbox)
            await pilot.press("f8")
            await settle(pilot)
            await pilot.press("enter")
            await settle(pilot)
            assert not mtp.value
            assert editor.draft().assets == (("mtp", profile.draft.model),)

            assert await pilot.click(mtp)
            await settle(pilot)
            assert "F8 Choose MTP tensors" in rendered(app)
            await pilot.press("tab", "tab", "enter")
            await settle(pilot)
            assert not mtp.value
            assert editor.draft() == replace(profile.draft, assets=(("mtp", profile.draft.model),))
            assert backend.profiles().get(profile.id) == profile

    asyncio.run(exercise())
    assert not run.effects
