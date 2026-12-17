import asyncio
from pathlib import Path

import pytest
from textual.widgets import Input, Static

from llm_recipes.application.catalog import Kind
from llm_recipes.bootstrap import launcher
from llm_recipes.domain.contracts import Problem, Reason
from tests.instances.external import External, Hardware
from tests.instances.test_prepare import selected
from tests.tui.instances.test_managed import settle
from tests.tui.profiles.test_editor import ui
from tests.tui.shell.test_shell import check_bar, rendered
from tests.tui.waits import wait_for_profile


@pytest.mark.parametrize("denied", [False, True])
def test_import_preserves_missing_roles_without_creating_data_on_empty_offline_store(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    denied: bool,
) -> None:
    path = tmp_path / "portable.json"
    source, profile = selected(tmp_path, External(), pinned=True)
    source.editor().export(profile.id, 1, path)
    for kind in ("STATE", "CACHE", "CONFIG", "DATA"):
        monkeypatch.setenv(f"XDG_{kind}_HOME", str(tmp_path / "second" / kind))
    run = External()
    if denied:

        def refuse_probe(_host: Hardware) -> None:
            raise Problem(Reason.DENIED, "Device inventory denied")

        monkeypatch.setattr(Hardware, "gpus", refuse_probe)
    backend = launcher(
        tmp_path / "separate",
        True,
        authority=tmp_path / "authority-2",
        host=Hardware(tmp_path),
        run=run,
    )
    backend.store.initialize()
    app = ui(backend)

    async def exercise() -> None:
        async with app.run_test(size=(80, 24)) as pilot:
            await settle(pilot)
            await pilot.press("o")
            await settle(pilot)
            assert app.screen.id == "portable"
            app.screen.query_one(Input).value = str(path)
            await pilot.press("ctrl+s")
            await settle(pilot)
            assert app.screen.id == "editor"
            assert app.screen.query_one("#profile-name", Input).value == profile.draft.name
            assert app.screen.query_one("#profile-context", Input).value == "8192"
            text = str(app.screen.query_one("#profile-estimate", Static).content)
            assert "Missing model" in text
            assert "Missing runtime" in text
            if denied:
                assert "Device inspection denied" in text
                assert "No matching device" not in text
            else:
                assert "gfx1201" in rendered(app)
            assert not app.screen.query_one("#editor-save").display
            check_bar(app)
            await pilot.press("escape")
            await settle(pilot)
            assert len(app.screen_stack) == 1

    asyncio.run(exercise())
    assert backend.editor().welcome()
    assert not run.effects


def test_duplicate_creates_distinct_profile_and_remove_leaves_shared_references(
    tmp_path: Path,
) -> None:
    backend, profile = selected(tmp_path, External())
    app = ui(backend)
    catalog = backend.profiles().catalog
    weights = catalog.list(Kind.ARTIFACT)

    async def exercise() -> None:
        async with app.run_test(size=(80, 24)) as pilot:
            await settle(pilot)
            await pilot.press("y")
            await settle(pilot)
            assert app.screen.id == "duplicate"
            name = app.screen.query_one(Input)
            name.value = profile.draft.name
            await pilot.press("ctrl+s")
            await settle(pilot)
            assert "conflict" in rendered(app).lower()
            name.value = "Copy"
            await pilot.press("ctrl+s")
            await settle(pilot)
            (record,) = (row for row in catalog.list(Kind.PROFILE) if row.id != profile.id)
            copied = backend.profiles().get(record.id)
            await wait_for_profile(pilot, app, copied.id, copied.revision)
            assert app.table.selected
            assert app.table.selected.label == "Copy"
            assert copied.draft.references == profile.draft.references
            assert copied.id != profile.id
            await pilot.press("delete")
            await settle(pilot)
            assert "Copy" in rendered(app)
            assert "shared" in rendered(app)
            assert len(catalog.list(Kind.PROFILE)) == 2
            assert await pilot.click("#remove-confirm")
            await settle(pilot)
            assert len(app.screen_stack) == 1

    asyncio.run(exercise())
    assert catalog.list(Kind.PROFILE) == (profile.record(),)
    assert catalog.list(Kind.ARTIFACT) == weights
