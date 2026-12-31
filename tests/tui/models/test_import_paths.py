"""Mounted I01 entry, inspection and return through the existing importer."""

import asyncio
import shlex
from pathlib import Path
from threading import Event

import pytest
from textual import events

from llm_recipes.application.catalog import Kind
from llm_recipes.application.contracts import Workspace
from llm_recipes.application.models.naming import Discovery
from llm_recipes.application.models.registration import Models
from llm_recipes.tui.workspaces.models import import_model
from llm_recipes.tui.workspaces.models.import_model import ImportModel
from llm_recipes.tui.workspaces.profiles.editor import Editor
from tests.models.fixtures import gguf, split_gguf
from tests.tui.instances.test_managed import activate
from tests.tui.models.test_import_gguf import setup_import, wait_for_text
from tests.tui.navigation import select_workspace
from tests.tui.reviews.test_proposal_c import caption_cell, reference_palette, visible_evidence
from tests.tui.shell.test_shell import PRINCIPAL, check_bar, click_action, rendered
from tests.tui.waits import wait_until


def path_evidence(screen: ImportModel) -> str:
    svg = screen.app.export_screenshot()
    return "".join(visible_evidence(svg, screen.viewport.content_region).split())


def check_path_focus(screen: ImportModel, mode: str) -> None:
    assert screen.focused is screen.path
    field = screen.path.content_region
    style = screen.get_style_at(field.x + 1, field.y)
    if mode == "mono":
        assert style.reverse
    else:
        palette = reference_palette(mode)
        assert style.bgcolor is not None
        assert style.bgcolor.get_truecolor().hex == palette["focus"]
        assert style.color is not None
        assert style.color.get_truecolor().hex == palette["on-focus"]


def check_path_panel(screen: ImportModel) -> None:
    columns = screen.app.size.width
    expected_width = min(columns - 4, 94)
    panel = screen.inputs.region
    assert panel.width == expected_width
    assert panel.x == (columns - expected_width) // 2
    assert screen.path_heading.region.x == panel.x
    assert screen.bar.buttons[0].region.x == panel.x
    if not screen.app.no_color:
        canvas = screen.get_style_at(0, 1).bgcolor
        assert screen.get_style_at(panel.x + 1, screen.sheet.region.y).bgcolor != canvas
        assert screen.get_style_at(panel.x + 1, panel.bottom).bgcolor != canvas
        assert screen.get_style_at(panel.x + 1, panel.bottom + 1).bgcolor == canvas
    assert screen.viewport.region.x == panel.x
    assert screen.viewport.region.width == panel.width


@pytest.mark.layout
@pytest.mark.parametrize("size", PRINCIPAL)
@pytest.mark.parametrize("mode", ["dark", "light", "mono"])
def test_import_paths_preserves_the_editable_entry_without_echo_during_inspection(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, size: tuple[int, int], mode: str
) -> None:
    if mode == "mono":
        monkeypatch.setenv("NO_COLOR", "1")
    else:
        monkeypatch.delenv("NO_COLOR", raising=False)
    backend, app = setup_import(tmp_path)
    app.theme = "textual-light" if mode == "light" else "textual-dark"
    source = tmp_path / "folder with spaces" / "[source]" / ("atlas-" + "a" * 164 + "-end")
    source.mkdir(parents=True)
    first = source / "tiny-00001-of-00002.gguf"
    second = source / "tiny-00002-of-00002.gguf"
    first.write_bytes(split_gguf(0))
    second.write_bytes(split_gguf(1))
    paths = (first, second) if mode == "light" else (source,)
    lexeme = shlex.join(map(str, paths))
    started, release = Event(), Event()
    discover = import_model._discover
    requests: list[tuple[Path, ...]] = []

    def hold(models: Models, paths: tuple[Path, ...]) -> Discovery:
        requests.append(paths)
        started.set()
        if not release.wait(5):
            raise AssertionError("Test did not release inspection")
        return discover(models, paths)

    monkeypatch.setattr(import_model, "_discover", hold)
    monkeypatch.setattr(import_model, "DEBOUNCE_SECONDS", 10)

    async def exercise() -> None:
        async with app.run_test(size=size) as pilot:
            await wait_until(pilot, lambda: app.focused is app.first_use, "first-use menu")
            if mode == "light":
                assert await pilot.click(app.first_use, offset=(3, 2))
            else:
                await pilot.press("down", "enter")
            screen = app.screen
            assert isinstance(screen, ImportModel)
            initial = app.export_screenshot()
            _, heading_y = caption_cell(initial, "Local paths", screen.inputs.region)
            assert heading_y < screen.path.region.y
            assert heading_y == screen.sheet.region.y + 1
            assert "Enter absolute paths. Quote paths with spaces." in rendered(app)
            assert "Esc Back" in check_bar(app)
            assert "press Enter to inspect. This does not import." in rendered(app)
            check_path_panel(screen)
            check_path_focus(screen, mode)

            try:
                assert app.post_message(events.Paste(lexeme))
                await wait_for_text(pilot, "Waiting to inspect")
                assert screen.path.value == lexeme
                assert "atlas-" not in path_evidence(screen)
                await pilot.press("home", "end")
                caption_cell(app.export_screenshot(), f"{paths[-1].name[-9:]}'", screen.path.region)
                assert not requests
                assert not backend.jobs.recent()

                await pilot.press("enter")
                await wait_until(pilot, started.is_set, "held inspection")
                await wait_for_text(pilot, "Inspecting local paths")
                assert screen.path.value == lexeme
                assert "atlas-" not in path_evidence(screen)
                check_path_focus(screen, mode)
                check_path_panel(screen)
                assert "Esc Back" in check_bar(app)
                assert not backend.jobs.recent()
                assert first.is_file()
                assert second.is_file()
                assert requests == [paths]

                if size == PRINCIPAL[-1]:
                    await pilot.resize_terminal(160, 45)
                    assert screen.path.value == lexeme
                    assert "atlas-" not in path_evidence(screen)
                    check_path_panel(screen)
                    check_path_focus(screen, mode)
                    assert "Esc Back" in check_bar(app)
            finally:
                release.set()

    asyncio.run(exercise())


@pytest.mark.layout
def test_import_paths_shows_one_editable_entry_for_short_and_long_paths(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(import_model, "DEBOUNCE_SECONDS", 10)
    backend, app = setup_import(tmp_path)
    entries = [f"/not-inspected/{index:02d}-{'x' * 128}" for index in range(12)]
    path_text = " ".join((*entries, "relative-last"))

    async def exercise() -> None:
        async with app.run_test(size=(80, 24)) as pilot:
            await wait_until(pilot, lambda: app.focused is app.first_use, "first-use menu")
            await pilot.press("down", "enter")
            screen = app.screen
            assert isinstance(screen, ImportModel)

            await pilot.resize_terminal(216, 56)
            assert app.post_message(events.Paste("/local/model-folder"))
            await wait_for_text(pilot, "Waiting to inspect")
            assert rendered(app).count("/local/model-folder") == 1
            check_path_panel(screen)

            await pilot.resize_terminal(80, 24)
            await pilot.press("ctrl+shift+a")
            assert app.post_message(events.Paste(path_text))
            await wait_for_text(pilot, "Check the paths")
            assert "/not-inspected/" not in path_evidence(screen)
            await pilot.press("home")
            field = screen.path.region
            assert "/not-inspected/00-" in visible_evidence(app.export_screenshot(), field)
            await pilot.press("end")
            assert "relative-last" in visible_evidence(app.export_screenshot(), field)
            assert screen.path.value == path_text
            assert "Enterabsolutepaths,quotingeachpath" in path_evidence(screen)

            assert "Esc Back" in check_bar(app)
            assert not backend.jobs.recent()
            assert await click_action(pilot, "#import_gguf-back")
            assert app.focused is app.first_use

    asyncio.run(exercise())


@pytest.mark.parametrize("size", PRINCIPAL)
@pytest.mark.parametrize("pointer", [False, True], ids=["keyboard", "pointer"])
def test_import_paths_refuses_incomplete_input_and_restores_the_originating_draft(
    tmp_path: Path, size: tuple[int, int], pointer: bool
) -> None:
    backend, app = setup_import(tmp_path)
    source = tmp_path / "split model"
    source.mkdir()
    first = source / "tiny-00001-of-00002.gguf"
    second = source / "tiny-00002-of-00002.gguf"
    first.write_bytes(split_gguf(0))
    second.write_bytes(split_gguf(1))
    paths = shlex.join((str(first), str(second)))

    async def exercise() -> None:
        async with app.run_test(size=size) as pilot:
            await wait_until(pilot, lambda: app.focused is app.first_use, "first-use menu")
            await pilot.press("n")
            editor = app.screen
            assert isinstance(editor, Editor)
            editor.name_input.value = "Unsaved profile"
            assert await pilot.click("#profile-more")
            editor.port.value = "6190"
            editor.port.focus()
            await pilot.pause()
            if pointer:
                trigger = editor.query_one("#editor-import_gguf")
                origin = trigger if trigger.display else editor.query_one("#editor-more")
                assert await click_action(pilot, "#editor-import_gguf")
            else:
                origin = editor.port
                await pilot.press("alt+i")
            screen = app.screen
            assert isinstance(screen, ImportModel)
            if pointer:
                assert await pilot.click(screen.path, offset=(3, screen.path.size.height // 2))
            assert app.focused is screen.path

            await pilot.press("x", "enter")
            await wait_for_text(pilot, "Check the paths")
            assert not backend.jobs.recent()
            await pilot.press("ctrl+shift+a")
            assert app.post_message(events.Paste(shlex.quote(str(first))))
            await wait_for_text(pilot, "No complete model variant")
            await pilot.press("ctrl+shift+a")
            assert app.post_message(events.Paste(paths))
            await pilot.press("enter")
            await wait_for_text(pilot, "Copy model")
            assert app.focused is screen.query_one("#import_gguf-approve_copy")

            assert not backend.jobs.recent()
            assert not backend.editor().materials.models.catalog.list(Kind.MODEL)
            assert first.read_bytes() == split_gguf(0)
            assert second.read_bytes() == split_gguf(1)
            await activate(pilot, pointer, "#import_gguf-back", "escape")
            assert app.focused is screen.path
            assert screen.path.value == paths
            assert app.screen is screen
            if pointer:
                back = screen.query_one("#import_gguf-back")
                await wait_until(pilot, lambda: not back.has_class("-active"), "Back to release")
            await activate(pilot, pointer, "#import_gguf-back", "escape")

            await wait_until(pilot, lambda: app.screen is editor, "originating editor")
            assert app.focused is origin
            assert editor.name_input.value == "Unsaved profile"
            assert editor.port.value == "6190"
            assert not editor.selected
            assert not backend.editor().materials.models.catalog.list(Kind.PROFILE)

    asyncio.run(exercise())


def test_import_paths_ignores_an_older_inspection_after_the_source_changes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    backend, app = setup_import(tmp_path)
    old = tmp_path / "old.gguf"
    new = tmp_path / "new.gguf"
    old.write_bytes(gguf("old"))
    new.write_bytes(gguf("new"))
    started, release, finished = Event(), Event(), Event()
    discover = import_model._discover

    def inspect(models: Models, paths: tuple[Path, ...]) -> Discovery:
        result = discover(models, paths)
        if paths == (old,):
            started.set()
            if not release.wait(5):
                raise AssertionError("Test did not release the old inspection")
            finished.set()
        return result

    monkeypatch.setattr(import_model, "_discover", inspect)

    async def exercise() -> None:
        async with app.run_test(size=PRINCIPAL[0]) as pilot:
            await select_workspace(pilot, app, Workspace.MODELS)
            await pilot.press("alt+i")
            screen = app.screen
            assert isinstance(screen, ImportModel)
            assert app.post_message(events.Paste(shlex.quote(str(old))))
            try:
                await wait_until(pilot, started.is_set, "old inspection")
                await pilot.press("ctrl+shift+a")
                assert app.post_message(events.Paste(shlex.quote(str(new))))
                await wait_for_text(pilot, "Model: new")
                await wait_for_text(pilot, "Copy model")
            finally:
                release.set()
            await wait_until(pilot, finished.is_set, "old inspection completed")

            text = rendered(app)
            assert "Model: new" in text
            assert "Model: old" not in text
            assert app.focused is screen.path
            assert not backend.jobs.recent()

    asyncio.run(exercise())
