"""Recipe targets are explicit and independent of dashboard membership."""

import asyncio
from dataclasses import replace
from pathlib import Path

import pytest
from candidate_test_picker import CandidateTestPicker
from recipe_library import CatalogEntry, LibraryObservation
from test_tui import RECIPE
from textual.app import App, ComposeResult
from textual.widgets import Button, Input, SelectionList


def test_select_all_checks_only_compatible_library_members_after_browsing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import candidate_test_picker as picker

    members = {
        "alpha": CatalogEntry(replace(RECIPE, name="alpha")),
        "other-family": CatalogEntry(
            replace(RECIPE, name="other-family", runtime="exllamav3-tabbyapi")
        ),
    }
    catalog = {**members, "historical": CatalogEntry(replace(RECIPE, name="historical"))}
    membership = tuple(members)
    calls: list[str] = []

    def observe_library(*_: object, canonical: bool) -> LibraryObservation:
        assert canonical
        calls.append("library")
        return LibraryObservation(membership, members)

    def observe_catalog(*_: object, canonical: bool) -> LibraryObservation:
        assert canonical
        calls.append("catalog")
        return LibraryObservation(membership, catalog)

    monkeypatch.setattr(picker, "observe_library", observe_library)
    monkeypatch.setattr(picker, "observe_catalog", observe_catalog)
    panel = CandidateTestPicker(tmp_path / "app/recipes", tmp_path, "strata", tmp_path)

    class PickerApp(App[None]):
        def compose(self) -> ComposeResult:
            yield panel

    async def scenario() -> None:
        async with PickerApp().run_test(size=(60, 20)) as pilot:
            selection = panel.query_one(SelectionList)
            async with asyncio.timeout(5):
                while panel.query_one("#candidate-select-library", Button).disabled:
                    await pilot.pause()
            assert not list(panel.selection.recipe_ids)
            assert calls == ["library"]

            assert await pilot.click("#candidate-browse")
            async with asyncio.timeout(5):
                while selection.option_count < 2:
                    await pilot.pause()
            assert await pilot.click("#candidate-select-library")

            assert list(panel.selection.recipe_ids) == ["alpha"]
            assert calls == ["library", "catalog"]
            selection.select("historical")
            assert list(panel.selection.recipe_ids) == ["alpha", "historical"]
            assert not (tmp_path / "preferences").exists()

    asyncio.run(scenario())


def test_browse_reveals_archived_one_off_without_enrolling_or_bulk_selecting(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    members = {
        "alpha": CatalogEntry(replace(RECIPE, name="alpha"), archived=True),
        "beta": CatalogEntry(replace(RECIPE, name="beta")),
    }
    archived = CatalogEntry(replace(RECIPE, name="old"), archived=True)
    monkeypatch.setattr(
        "candidate_test_picker.observe_library",
        lambda *_, **__: LibraryObservation(tuple(members), members),
    )
    monkeypatch.setattr(
        "candidate_test_picker.observe_catalog",
        lambda *_, **__: LibraryObservation(tuple(members), {**members, "old": archived}),
    )
    panel = CandidateTestPicker(tmp_path / "app/recipes", tmp_path, "strata", tmp_path)

    class PickerApp(App[None]):
        def compose(self) -> ComposeResult:
            yield panel

    async def scenario() -> None:
        async with PickerApp().run_test(size=(54, 7)) as pilot:
            choices = panel.query_one(SelectionList)
            async with asyncio.timeout(5):
                while panel.query_one("#candidate-select-library", Button).disabled:
                    await pilot.pause()

            assert panel.size.height <= 7
            assert choices.content_size.height >= 2
            assert "Archived" in str(choices.get_option_at_index(0).prompt)
            root = panel.query_one("#candidate-data-root", Input)
            root.focus()
            await pilot.press("end", "x")
            assert panel.selection.data_root == f"{tmp_path}x"
            assert await pilot.click("#candidate-browse")
            async with asyncio.timeout(5):
                while not panel.query_one("#candidate-archived", Button).display:
                    await pilot.pause()
            assert choices.option_count == 2
            assert await pilot.click("#candidate-archived")
            assert choices.option_count == 3
            assert "Archived" in str(choices.get_option_at_index(2).prompt)
            assert await pilot.click("#candidate-select-library")
            assert list(panel.selection.recipe_ids) == ["alpha", "beta"]
            choices.select("old")
            assert list(panel.selection.recipe_ids) == ["alpha", "beta", "old"]
            assert not (tmp_path / "preferences").exists()

    asyncio.run(scenario())
