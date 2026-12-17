import asyncio
import json
from dataclasses import replace
from pathlib import Path

import pytest
from textual.widgets import Input, SelectionList

from llm_recipes.application.contracts import JobState, Workspace
from llm_recipes.application.models.naming import Discovery
from llm_recipes.application.models.registration import Models, selection_key
from llm_recipes.bootstrap import Launcher, launcher
from llm_recipes.domain.contracts import Problem, canonical
from llm_recipes.tui.app import LauncherApp
from llm_recipes.tui.reviews.view import ReviewScreen
from llm_recipes.tui.workspaces.models import Discover
from tests.models.fixtures import gguf
from tests.tui.instances.test_managed import settle
from tests.tui.shell.test_shell import BREAKPOINTS, PRINCIPAL, check_bar, rendered


def setup_models(tmp_path: Path) -> tuple[Launcher, Models, LauncherApp]:
    backend = launcher(None, True, authority=tmp_path / "authority")
    backend.store.initialize()
    models = backend.materials(backend.store.identity()).models
    ui = LauncherApp(backend, operations=backend.operations(spawn=lambda *_: None))
    return backend, models, ui


def discovery(
    backend: Launcher, models: Models, ui: LauncherApp, *, remote: bool = False
) -> Discover:
    assert ui.commands
    return Discover(ui.reads, ui.commands, models, backend.observe(Workspace.MODELS), remote=remote)


def _discovery_root(tmp_path: Path) -> Path:
    root = tmp_path / "local-models"
    root.mkdir()
    (root / "a.rad").write_bytes(b"a")
    (root / "b.rad").write_bytes(b"b")
    return root


@pytest.mark.parametrize("size", PRINCIPAL)
@pytest.mark.parametrize("pointer", [False, True])
def test_discover_reviews_only_checked_variants_after_navigation_and_return(
    tmp_path: Path, size: tuple[int, int], pointer: bool
) -> None:
    backend, models, ui = setup_models(tmp_path)
    ui.theme = "textual-light" if pointer else "textual-dark"
    root = _discovery_root(tmp_path)
    first, second = models.inspect(root).variants
    calls = []

    def observe(path: Path) -> Discovery:
        calls.append(path)
        return models.discover_non_gguf(path)

    async def exercise() -> None:
        async with ui.run_test(size=size) as pilot:
            await settle(pilot)
            dialog = discovery(backend, replace(models, discover_non_gguf=observe), ui)
            await ui.push_screen(dialog)
            field = dialog.query_one(Input)
            field.value = str(root)
            await pilot.press("r", "backspace")
            await settle(pilot)
            assert field.has_focus
            assert field.value == str(root)
            assert not calls
            check_bar(ui)
            if pointer:
                assert await pilot.click("#discover-scan")
            else:
                await pilot.press("enter")
            await settle(pilot)
            choices = dialog.query_one(SelectionList)
            assert calls == [root]
            assert choices.has_focus
            await pilot.press("down", "ctrl+e")
            assert not choices.selected
            assert ui.screen is dialog
            if pointer:
                assert await pilot.click(choices, offset=(1, 1))
            else:
                await pilot.press("space")
            await pilot.press("up", "question_mark")
            assert ui.screen.id == "help"
            await pilot.press("escape")
            await settle(pilot)
            assert choices.selected == [selection_key(second)]
            assert "1 selected" in check_bar(ui)
            name = dialog.query_one("#model-display-name", Input)
            assert name.value == "b"
            assert "local-models" in rendered(ui)
            if pointer:
                assert await pilot.click(name)
            else:
                name.focus()
            await pilot.press("home", "shift+end", "l", "a", "b")
            assert name.value == "lab"
            await settle(pilot)
            if pointer:
                assert await pilot.click("#discover-reference")
            else:
                await pilot.press("tab", "ctrl+e")
            await settle(pilot)
            assert isinstance(ui.screen, ReviewScreen)
            check_bar(ui)
            assert ui.screen.submission
            review = ui.screen.submission.review
            assert review.operation == "models.add"
            assert review.offline
            assert dict(review.steps[-1].inputs)["variants"] == canonical([selection_key(second)])
            assert dict(review.steps[-1].inputs)["display_name"] == "lab"
            assert review.target == str(root)
            assert "lab" in rendered(ui)
            assert selection_key(first) not in str(review)
            assert "b.rad" in rendered(ui)
            await pilot.press("escape")
            await settle(pilot)
            assert field.value == str(root)
            assert choices.selected == [selection_key(second)]
            field.value += "-other"
            await pilot.press("ctrl+e")
            assert not choices.selected
            assert ui.screen is dialog
            assert not backend.jobs.recent()

    asyncio.run(exercise())


@pytest.mark.layout
@pytest.mark.parametrize("size", BREAKPOINTS)
def test_discover_shows_variants_and_reference_review_at_breakpoints(
    tmp_path: Path, size: tuple[int, int]
) -> None:
    backend, models, ui = setup_models(tmp_path)
    ui.theme = "textual-light"
    root = _discovery_root(tmp_path)

    async def exercise() -> None:
        async with ui.run_test(size=size) as pilot:
            await settle(pilot)
            dialog = discovery(backend, models, ui)
            await ui.push_screen(dialog)
            field = dialog.query_one(Input)
            field.value = str(root)
            await settle(pilot)
            assert field.has_focus
            check_bar(ui)
            assert await pilot.click("#discover-scan")
            await settle(pilot)
            choices = dialog.query_one(SelectionList)
            assert choices.has_focus
            text = rendered(ui)
            assert "a.rad" in text
            assert "b.rad" in text
            assert await pilot.click(choices, offset=(1, 1))
            assert "1 selected" in check_bar(ui)
            assert await pilot.click("#discover-reference")
            await settle(pilot)
            assert isinstance(ui.screen, ReviewScreen)
            assert "b.rad" in check_bar(ui)
            assert ui.screen.query_one("#review-reference").display

    asyncio.run(exercise())


def test_copy_registers_managed_bytes_only_after_approval_offline(tmp_path: Path) -> None:
    backend, models, ui = setup_models(tmp_path)
    source = tmp_path / "local.rad"
    source.write_bytes(b"rad weights")

    async def exercise() -> None:
        async with ui.run_test(size=(80, 24)) as pilot:
            await settle(pilot)
            dialog = discovery(backend, models, ui)
            await ui.push_screen(dialog)
            dialog.query_one(Input).value = str(source)
            await pilot.press("enter")
            await settle(pilot)
            name = dialog.query_one("#model-display-name", Input)
            assert "Display name" in rendered(ui)
            assert name.value == "local"
            name.value = "Lab copy"
            await pilot.press("space", "ctrl+y")
            await settle(pilot)
            assert "Copy into managed storage" in rendered(ui)
            assert "Lab copy" in rendered(ui)
            assert not backend.jobs.recent()
            assert await pilot.click("#review-copy")
            await settle(pilot)
            (job,) = backend.jobs.recent()
            assert job.review.operation == "models.copy"
            assert backend.run_worker(job.id, 1).state == JobState.SUCCEEDED
            assert source.read_bytes() == b"rad weights"
            (row,) = backend.observe(Workspace.MODELS).rows
            assert dict(row.details)["ownership"] == "managed"
            assert row.label == "Lab copy"

    asyncio.run(exercise())


def test_discover_clears_duplicate_selection_after_source_changes(tmp_path: Path) -> None:
    backend, models, ui = setup_models(tmp_path)
    root = tmp_path / "local"
    root.mkdir()
    old = root / "one.rad"
    old.write_bytes(b"duplicate")
    (root / "two.rad").write_bytes(b"duplicate")

    async def exercise() -> None:
        async with ui.run_test() as pilot:
            await settle(pilot)
            dialog = discovery(backend, models, ui)
            await ui.push_screen(dialog)
            dialog.query_one(Input).value = str(root)
            await pilot.press("enter")
            await settle(pilot)
            assert f"{old.stat().st_size} B duplicate" in str(dialog.body.content)
            await pilot.press("space", "down", "space", "ctrl+y")
            await settle(pilot)
            assert "Duplicate content" in rendered(ui)
            assert not ui.screen.query_one("#review-copy").display
            await pilot.press("escape")
            await settle(pilot)
            old.write_bytes(b"replacement")
            await pilot.press("r")
            await settle(pilot)
            assert not dialog.query_one(SelectionList).selected
            assert "changed" in rendered(ui).lower()
            assert not backend.jobs.recent()

    asyncio.run(exercise())


def test_discover_refuses_replacement_review_for_another_local_selection(tmp_path: Path) -> None:
    backend, models, ui = setup_models(tmp_path)
    root = tmp_path / "models"
    root.mkdir()
    for name in ("a", "b"):
        (root / f"{name}.rad").write_bytes(name.encode())
    _, other = models.inspect(root).variants
    changed = models.preview(root, True, acquire=False, selected=(selection_key(other),))

    async def exercise() -> None:
        async with ui.run_test() as pilot:
            await settle(pilot)
            dialog = discovery(backend, models, ui)
            await ui.push_screen(dialog)
            dialog.query_one(Input).value = str(root)
            await pilot.press("enter")
            await settle(pilot)
            await pilot.press("space", "ctrl+e")
            await settle(pilot)
            review = ui.screen
            assert isinstance(review, ReviewScreen)
            assert review.guard
            with pytest.raises(Problem, match="changed"):
                review.guard(changed)
            review.show_review(changed)
            await pilot.pause()
            assert "Approval unavailable" in rendered(ui)
            assert not review.query_one("#review-reference").display

    asyncio.run(exercise())


def test_discover_blocks_legacy_approval_for_gguf(tmp_path: Path) -> None:
    backend, models, ui = setup_models(tmp_path)
    source = tmp_path / "model.gguf"
    source.write_bytes(gguf("tiny"))

    async def exercise() -> None:
        async with ui.run_test() as pilot:
            await settle(pilot)
            dialog = discovery(backend, models, ui)
            await ui.push_screen(dialog)
            dialog.query_one(Input).value = str(source)

            await pilot.press("enter")
            await settle(pilot)

            assert "for local GGUF files" in str(dialog.body.content)
            assert "Import GGUF" in str(dialog.body.content)
            assert not dialog.query_one("#discover-reference").display
            assert not dialog.query_one("#discover-copy").display
            assert not backend.jobs.recent()

    asyncio.run(exercise())


def test_discover_blocks_missing_remote_files_and_changed_manifest_without_network(
    tmp_path: Path,
) -> None:
    backend, models, ui = setup_models(tmp_path)
    source = tmp_path / "source.json"
    pin = {"name": "file.gguf", "url": "https://test.invalid/a", "size": 27, "sha256": "a" * 64}
    source.write_text(json.dumps({"schema": 1, "files": [pin]}))

    async def exercise() -> None:
        async with ui.run_test(size=(80, 24)) as pilot:
            await settle(pilot)
            dialog = discovery(backend, models, ui, remote=True)
            await ui.push_screen(dialog)
            dialog.query_one(Input).value = str(source)
            await pilot.press("enter")
            await settle(pilot)
            assert "file.gguf" in rendered(ui)
            assert await pilot.click("#discover-download")
            await settle(pilot)
            assert "Offline: missing file.gguf" in rendered(ui)
            review = ui.screen
            assert isinstance(review, ReviewScreen)
            assert review.guard
            assert not review.query_one("#review-download").display
            pin["sha256"] = "b" * 64
            source.write_text(json.dumps({"schema": 1, "files": [pin]}))
            await pilot.press("r")
            await settle(pilot)
            assert "Approval unavailable" in rendered(ui)
            assert not backend.jobs.recent()

    asyncio.run(exercise())
