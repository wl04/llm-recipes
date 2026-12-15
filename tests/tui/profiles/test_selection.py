"""Keep editor observations and Save bound to the selected catalog entries."""

import asyncio
from dataclasses import replace
from pathlib import Path
from threading import Event

import pytest

from llm_recipes.application.contracts import GPU
from llm_recipes.tui.components.picker import ResourcePicker
from llm_recipes.tui.workspaces.profiles.editor import Editor
from tests.instances.external import DEVICE, External, Hardware
from tests.instances.test_prepare import selected
from tests.instances.test_providers import release
from tests.tui.instances.test_managed import settle
from tests.tui.profiles.test_editor import ui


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
            assert "tabbyapi" in str(editor.resources.content)
            await pilot.press("f3")
            await settle(pilot)
            picker = app.screen
            assert isinstance(picker, ResourcePicker)
            index = next(
                i for i, t in enumerate(picker.targets) if t and t.key == profile.draft.release
            )
            picker.choices.highlighted = index
            delayed.set()

            try:
                await pilot.press("enter")
                assert await asyncio.to_thread(started.wait, 2)
                editor.context_input.value = "4096"
                await pilot.pause()
            finally:
                resume.set()
            await settle(pilot)

            assert "strata" in str(editor.resources.content)
            assert editor.context_input.placeholder == "Release default: 8192"
            assert "context 4096" in str(editor.body.content)
            await pilot.press("f7")
            await settle(pilot)
            assert app.screen.id == "picker"

    asyncio.run(exercise())
    assert backend.profiles().get(profile.id).draft.release == other
