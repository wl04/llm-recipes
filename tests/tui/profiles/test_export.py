import asyncio
from dataclasses import replace
from pathlib import Path

import pytest
from textual.widgets import Input

from tests.instances.external import External
from tests.instances.test_prepare import selected
from tests.tui.instances.test_managed import settle
from tests.tui.profiles.test_editor import ui
from tests.tui.shell.test_shell import check_bar, rendered


@pytest.mark.parametrize("changed", [False, True])
def test_export_requires_separate_confirmation_bound_to_existing_file(
    tmp_path: Path, changed: bool
) -> None:
    backend, profile = selected(tmp_path, External(), pinned=True)
    directory = tmp_path / "private"
    directory.mkdir(mode=0o700)
    target = directory / "export.json"
    backend.editor().export(profile.id, 1, target)
    original = target.read_bytes()
    backend.profiles().edit(profile.id, 1, replace(profile.draft, name="Updated"))
    app = ui(backend)

    async def exercise() -> None:
        async with app.run_test(size=(80, 24)) as pilot:
            await settle(pilot)
            await pilot.press("x")
            await settle(pilot)
            assert app.screen.id == "export"
            app.screen.query_one(Input).value = str(target)
            await pilot.press("ctrl+s")
            await settle(pilot)
            assert "Replace" in rendered(app)
            assert app.focused
            assert app.focused.id == "export-back"
            check_bar(app)
            await pilot.press("ctrl+s")
            await settle(pilot)
            assert target.read_bytes() == original
            if changed:
                target.write_bytes(original + b"\n")
            assert await pilot.click("#export-replace")
            await settle(pilot)
            if changed:
                assert "changed" in rendered(app).lower()
                assert target.read_bytes() == original + b"\n"
            else:
                assert "Updated" in target.read_text()
                assert len(app.screen_stack) == 1

    asyncio.run(exercise())


def test_export_creates_a_portable_document_only_after_submission(tmp_path: Path) -> None:
    backend, profile = selected(tmp_path, External(), pinned=True)
    app = ui(backend)
    path = tmp_path / "portable.json"

    async def exercise() -> None:
        async with app.run_test() as pilot:
            await settle(pilot)
            await pilot.press("x")
            await settle(pilot)
            app.screen.query_one(Input).value = str(path)
            await settle(pilot)
            assert not path.exists()
            assert await pilot.click("#export-confirm")
            await settle(pilot)
            assert len(app.screen_stack) == 1

    asyncio.run(exercise())
    assert profile.draft.name in path.read_text()
    assert profile.id not in path.read_text()
    assert str(tmp_path) not in path.read_text()
