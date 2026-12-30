"""Keep editor observations and Save bound to the selected catalog entries."""

import asyncio
from dataclasses import replace
from pathlib import Path
from threading import Event

import pytest
from textual.widgets import Input

from llm_recipes.application.catalog import Kind
from llm_recipes.application.contracts import GPU, Row, Snapshot, Workspace
from llm_recipes.application.profiles.workspace import ProfileWorkspace
from llm_recipes.bootstrap import Launcher
from llm_recipes.tui.workspaces.profiles.editor import Editor
from tests.instances.external import DEVICE, External, Hardware
from tests.instances.test_prepare import selected
from tests.instances.test_providers import release
from tests.tui.instances.test_managed import settle
from tests.tui.navigation import activate_action
from tests.tui.profiles.test_editor import highlight_runtime, select, ui
from tests.tui.waits import wait_for_profile


def test_editor_applies_new_runtime_when_context_changes_during_catalog_read(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    backend, profile = selected(tmp_path, External())
    other = release(backend, "tabbyapi", tmp_path / "tabby")
    backend.profiles().edit(profile.id, 1, replace(profile.draft, release=other))
    delayed, started, resume = Event(), Event(), Event()

    def inventory(_host: Hardware) -> tuple[GPU, ...]:
        if delayed.is_set():
            delayed.clear()
            started.set()
            assert resume.wait(5)
        return (DEVICE,)

    monkeypatch.setattr(Hardware, "gpus", inventory)
    app = ui(backend)

    async def exercise() -> None:
        async with app.run_test(size=(80, 24)) as pilot:
            await settle(pilot)
            await pilot.press("u")
            await settle(pilot)
            editor = app.screen
            assert isinstance(editor, Editor)
            assert "tabbyapi" in str(editor.selectors["release"].label)
            await pilot.press("f3")
            await settle(pilot)
            await highlight_runtime(pilot, profile.draft.release)
            delayed.set()

            try:
                await pilot.press("enter")
                assert await asyncio.to_thread(started.wait, 2)
                editor.context_input.value = "4096"
                await pilot.pause()
            finally:
                resume.set()
            async with asyncio.timeout(5):
                while "context 4096" not in str(editor.body.content):
                    await pilot.pause()

            assert "strata" in str(editor.selectors["release"].label)
            assert editor.context_input.placeholder == "Release default: 8192"
            await pilot.press("f7")
            await settle(pilot)
            assert app.screen.id == "picker"

    asyncio.run(exercise())
    assert backend.profiles().get(profile.id).draft.release == other


@pytest.mark.parametrize("when", ["picker", "typing", "save", "edit"])
def test_save_refuses_replaced_gpu_with_same_claim_after_selection(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, when: str
) -> None:
    backend, profile = selected(tmp_path, External())
    chosen = replace(DEVICE, pci="0000:05:00.0", unique_id=43) if when == "edit" else DEVICE
    observed = chosen
    delay_refresh, refresh_started, resume_refresh = Event(), Event(), Event()
    observe = Launcher.observe

    def observe_profiles(launcher: Launcher, scope: Workspace, subject: str = "") -> Snapshot:
        if scope == Workspace.PROFILES and not subject and delay_refresh.is_set():
            refresh_started.set()
            assert resume_refresh.wait(5), "Post-save Profiles observation was not released"
        return observe(launcher, scope, subject)

    monkeypatch.setattr(Hardware, "gpus", lambda _host: (observed,))
    monkeypatch.setattr(Launcher, "observe", observe_profiles)
    app = ui(backend)

    async def exercise() -> None:
        nonlocal observed
        async with app.run_test(size=(80, 24)) as pilot:
            await settle(pilot)
            await pilot.press("u" if when == "edit" else "n")
            await settle(pilot)
            editor = app.screen
            assert isinstance(editor, Editor)
            if when != "edit":
                editor.name_input.value = "New local profile"
                await select(pilot, "f2")
                await select(pilot, "f3")
            await pilot.press("f4")
            await settle(pilot)
            assert app.screen.id == "picker"
            replacement = replace(chosen, unique_id=113)
            if when == "picker":
                observed = replacement
            await pilot.press("end", "enter")
            await settle(pilot)
            if when != "picker":
                assert editor.query_one("#editor-save").display
                observed = replacement
            if when == "typing":
                editor.context_input.value = "4096"
                await settle(pilot)

            await pilot.press("ctrl+s")
            await settle(pilot)

            assert app.screen.id == "editor"
            assert "device was replaced" in str(editor.body.content)
            assert not editor.query_one("#editor-save").display
            assert backend.profiles().get(profile.id) == profile
            assert len(backend.profiles().catalog.list(Kind.PROFILE)) == 1

            await pilot.press("f4")
            await settle(pilot)
            await pilot.press("end", "enter")
            await settle(pilot)
            assert editor.query_one("#editor-save").display
            delay_refresh.set()
            try:
                await pilot.press("ctrl+s")
                assert await asyncio.to_thread(refresh_started.wait, 5), (
                    "Post-save Profiles observation did not start"
                )

                # The editor closes before the shell replaces the old selection.
                assert len(app.screen_stack) == 1
                stale = app.table.selected
                assert stale is not None
                assert (stale.key, stale.revision) == (profile.id, str(profile.revision))

                profiles = backend.profiles()
                saved_id = profile.id
                if when != "edit":
                    (saved_id,) = (
                        record.id
                        for record in profiles.catalog.list(Kind.PROFILE)
                        if record.id != profile.id
                    )
                saved = profiles.get(saved_id)
            finally:
                resume_refresh.set()

            await wait_for_profile(pilot, app, saved.id, saved.revision)
            assert saved.hardware == replacement

    asyncio.run(exercise())


@pytest.mark.parametrize("key", ["u", "n"])
def test_editor_defers_typing_until_catalog_establishes_the_draft_baseline(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, key: str
) -> None:
    backend, profile = selected(tmp_path, External())
    started, resume = Event(), Event()

    choices = ProfileWorkspace.choices

    def inventory(service: ProfileWorkspace, role: str) -> tuple[Row, ...]:
        if role == "model":
            started.set()
            assert resume.wait(5)
        return choices(service, role)

    monkeypatch.setattr(ProfileWorkspace, "choices", inventory)
    app = ui(backend)

    async def exercise() -> None:
        async with app.run_test(size=(80, 24)) as pilot:
            await settle(pilot)
            try:
                await pilot.press(key)
                assert await asyncio.to_thread(started.wait, 2)
                editor = app.screen
                assert isinstance(editor, Editor)
                await pilot.press("z")
                assert editor.name_input.value == ""
                assert all(control.disabled for control in editor.controls)
            finally:
                resume.set()
            await settle(pilot)

            assert editor.name_input.value == (profile.draft.name if key == "u" else "")
            assert app.focused is editor.name_input
            await pilot.press("end", "x", "escape")
            await settle(pilot)
            assert editor.name_input.value.endswith("x")
            assert app.screen.id == "discard"
            assert app.focused is app.screen.query_one("#discard-back")

    asyncio.run(exercise())
    assert backend.profiles().get(profile.id) == profile


def test_edit_focuses_device_when_saved_gpu_needs_replacement(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    backend, profile = selected(tmp_path, External())
    monkeypatch.setattr(Hardware, "gpus", lambda _: (replace(DEVICE, unique_id=206),))
    app = ui(backend)

    async def exercise() -> None:
        async with app.run_test(size=(80, 24)) as pilot:
            await wait_for_profile(pilot, app, profile.id, profile.revision)
            assert app.table.snapshot
            assert app.table.target
            editor = Editor(
                app.reads,
                backend.editor(),
                app.table.snapshot,
                target=app.table.target,
                pick_release=lambda _: pytest.fail("Unexpected runtime selection"),
                focus_blocker=True,
            )

            await app.push_screen(editor)
            await settle(pilot)

            assert app.focused is editor.query_one("#profile-device")
            assert not editor.query_one("#editor-save").display
            await pilot.press("enter")
            await settle(pilot)
            assert app.screen.id == "picker"

    asyncio.run(exercise())
    assert backend.profiles().get(profile.id) == profile


@pytest.mark.parametrize("replaced_again", [False, True])
def test_edit_binds_reselected_gpu_at_same_pci_address_through_save(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, replaced_again: bool
) -> None:
    backend, profile = selected(tmp_path, External())
    current = replace(DEVICE, unique_id=206)
    monkeypatch.setattr(Hardware, "gpus", lambda _host: (current,))
    app = ui(backend)

    async def exercise() -> None:
        nonlocal current
        async with app.run_test(size=(80, 24)) as pilot:
            await settle(pilot)
            await pilot.press("u")
            await settle(pilot)
            editor = app.screen
            assert isinstance(editor, Editor)
            assert "device was replaced" in str(editor.body.content)
            assert not editor.query_one("#editor-save").display

            await pilot.press("f4")
            await settle(pilot)
            await pilot.press("end", "enter")
            await settle(pilot)
            assert editor.query_one("#editor-save").display
            assert "Changes: preparation, relaunch, verification" in str(editor.body.content)
            if replaced_again:
                current = replace(current, unique_id=207)
            await pilot.press("ctrl+s")
            await settle(pilot)

            saved = backend.profiles().get(profile.id)
            if replaced_again:
                assert saved == profile
                assert "device was replaced" in str(editor.body.content)
                assert not editor.query_one("#editor-save").display
            else:
                assert saved.hardware == current
                assert saved.revision == 2
                assert saved.draft == profile.draft

    asyncio.run(exercise())


@pytest.mark.parametrize("imported", [True, False])
def test_compare_refuses_ranking_after_selected_gpu_is_replaced(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, imported: bool
) -> None:
    backend, profile = selected(tmp_path, External(), pinned=imported)
    current = DEVICE
    monkeypatch.setattr(Hardware, "gpus", lambda _host: (current,))
    path = tmp_path / "portable.json"
    if imported:
        backend.editor().export(profile.id, 1, path)
        backend.profiles().remove(profile.id, 1)
    app = ui(backend)

    async def exercise() -> None:
        nonlocal current
        async with app.run_test(size=(120, 30)) as pilot:
            await settle(pilot)
            await pilot.press("o" if imported else "u")
            await settle(pilot)
            if imported:
                app.screen.query_one(Input).value = str(path)
                await pilot.press("ctrl+s")
                await settle(pilot)
            editor = app.screen
            assert isinstance(editor, Editor)
            assert editor.query_one("#editor-save").display

            current = replace(current, unique_id=113)
            await activate_action(pilot, app, "editor.rank")
            await settle(pilot)

            assert app.screen.id == "editor"
            assert "device was replaced" in str(editor.body.content)
            assert not editor.query_one("#editor-save").display
            await pilot.press("f4")
            await settle(pilot)
            await pilot.press("end", "enter")
            await settle(pilot)
            await activate_action(pilot, app, "editor.rank")
            await settle(pilot)
            assert app.screen.id == "picker"

    asyncio.run(exercise())
