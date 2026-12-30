import asyncio
from dataclasses import replace
from pathlib import Path
from threading import Event

import pytest
from textual.widgets import Checkbox, Input, Select

from llm_recipes.application.catalog import Kind
from llm_recipes.application.contracts import JobState, Row
from llm_recipes.application.models.importing import import_request
from llm_recipes.application.profiles import Profile, Profiles
from llm_recipes.application.profiles.workspace import ProfileWorkspace
from llm_recipes.tui.settings.editor import SettingsEditor
from llm_recipes.tui.workspaces.profiles.editor import Editor
from tests.adapters.tabbyapi.fixture import write_model
from tests.instances.external import External
from tests.instances.test_providers import configured
from tests.instances.test_runtime import approve, preview
from tests.tui.instances.test_managed import settle
from tests.tui.navigation import activate_action
from tests.tui.profiles.test_editor import ui
from tests.tui.shell.test_shell import PRINCIPAL, rendered
from tests.tui.waits import wait_for_profile, wait_until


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
            await pilot.press("alt+t")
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
            await wait_for_profile(pilot, app, profile.id, profile.revision + 1)
            saved = backend.profiles().get(profile.id)
            assert saved.draft == replace(profile.draft, settings=(("context", 2048),))
            assert dict(saved.effective)["context"] == 2048
            await pilot.press("u")
            await settle(pilot)
            await pilot.press("alt+t")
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
            await pilot.press("alt+t")
            editor = app.screen
            assert isinstance(editor, Editor)
            assert not editor.query_one("#profile-draft", Checkbox).value
            started, release = Event(), Event()
            memory = editor.service.memory

            def delayed_memory() -> int:
                started.set()
                assert release.wait(timeout=10)
                return memory()

            editor.service = replace(editor.service, memory=delayed_memory)
            try:
                assert await pilot.click("#profile-draft")
                assert await asyncio.to_thread(started.wait, 2)
                await pilot.press("f5")
                assert app.screen.id == "editor"
                if not native:
                    await activate_action(pilot, app, "editor.reset")
                    assert "Clear overrides" in rendered(app)
                    await pilot.press("f5")
                    assert app.screen.id == "editor"
            finally:
                release.set()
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
            await pilot.press("alt+t")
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
            await pilot.press("alt+t")
            context = app.screen.query_one("#profile-context", Input)
            context.value = "2049"
            await wait_until(pilot, lambda: "multiple of 256" in rendered(app), "invalid context")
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
            await pilot.press("alt+t")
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


def test_reload_disables_native_controls_until_choices_return(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    backend, _, _ = configured(tmp_path, "strata", External(), monkeypatch)
    app = ui(backend)
    started, release = Event(), Event()
    choices = ProfileWorkspace.choices

    def delayed(workspace: ProfileWorkspace, role: str) -> tuple[Row, ...]:
        started.set()
        assert release.wait(timeout=10)
        return choices(workspace, role)

    async def exercise() -> None:
        async with app.run_test(size=(80, 24)) as pilot:
            await settle(pilot)
            await pilot.press("u")
            await settle(pilot)
            await pilot.press("alt+t")
            vision = app.screen.query_one("#profile-vision", Checkbox)
            context = app.screen.query_one("#profile-context", Input)
            port = app.screen.query_one("#profile-port", Input)
            assert await pilot.click(context)
            await pilot.press("f2")
            await settle(pilot)
            monkeypatch.setattr(ProfileWorkspace, "choices", delayed)
            try:
                await pilot.press("escape")
                assert await asyncio.to_thread(started.wait, 2)
                await pilot.click(vision)
                assert not vision.value
                assert await pilot.click(port)
            finally:
                release.set()
            await settle(pilot)
            assert app.focused is port
            assert await pilot.click(vision)
            await settle(pilot)
            assert vision.value

    asyncio.run(exercise())


def test_cache_exposes_retained_invalid_precision_and_accepts_first_valid_choice(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    backend, profile, _ = configured(tmp_path, "tabbyapi", External(), monkeypatch)
    app = ui(backend)
    invalid = replace(profile.draft, settings=(("cache_bits", 5),))

    def retained(_profiles: Profiles, key: str) -> Profile:
        assert key == profile.id
        return replace(profile, draft=invalid)

    async def exercise() -> None:
        async with app.run_test(size=(120, 30)) as pilot:
            await settle(pilot)
            monkeypatch.setattr(Profiles, "get", retained)
            await pilot.press("u")
            await settle(pilot)
            editor = app.screen
            assert isinstance(editor, Editor)
            assert "Invalid: 5" in rendered(app)
            assert "4 bits" not in rendered(app)
            cache = editor.query_one("#profile-cache-bits", Select)
            assert app.focused is cache
            await pilot.click(cache)
            assert cache.expanded
            await pilot.press("home", "enter")
            await settle(pilot)
            assert editor.options() == (("cache_bits", 4),)
            assert "4 bits" in rendered(app)

    asyncio.run(exercise())
