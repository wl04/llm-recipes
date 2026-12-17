import asyncio
from dataclasses import replace
from pathlib import Path

from textual.widgets import Input, SelectionList

from llm_recipes.tui.reviews.view import ReviewScreen
from tests.models.fixtures import safetensors
from tests.tui.instances.test_managed import settle
from tests.tui.models.test_discover import discovery, setup_models
from tests.tui.shell.test_shell import rendered


def test_inspect_counts_shared_files_once_for_explicit_selection(tmp_path: Path) -> None:
    backend, models, ui = setup_models(tmp_path)
    source = tmp_path / "weights.safetensors"
    source.write_bytes(safetensors("weight"))
    found = models.discover_non_gguf(source)
    (variant,) = found.scan.variants
    other = replace(variant, architecture="other")
    shared = replace(
        found, scan=replace(found.scan, variants=(variant, other)), names=found.names * 2
    )
    observed = replace(models, discover_non_gguf=lambda _: shared)

    async def exercise() -> None:
        async with ui.run_test(size=(80, 24)) as pilot:
            await settle(pilot)
            dialog = discovery(backend, observed, ui)
            await ui.push_screen(dialog)
            dialog.query_one(Input).value = str(source)
            await pilot.press("enter")
            await settle(pilot)
            assert "unknown" in rendered(ui)
            await pilot.press("space", "down", "space")
            await settle(pilot)
            assert "2 selected" in rendered(ui)
            assert f"1 file / {source.stat().st_size} B" in rendered(ui)
            assert str(dialog.body.content).count("SHA-256:") == 1

    asyncio.run(exercise())


def test_inspect_blocks_ambiguous_selection_without_review(tmp_path: Path) -> None:
    backend, models, ui = setup_models(tmp_path)
    source = tmp_path / "local.safetensors"
    source.write_bytes(safetensors("tiny"))
    found = models.discover_non_gguf(source)
    repeated = replace(
        found, scan=replace(found.scan, variants=found.scan.variants * 2), names=found.names * 2
    )
    ambiguous = replace(models, discover_non_gguf=lambda _: repeated)

    async def exercise() -> None:
        async with ui.run_test() as pilot:
            await settle(pilot)
            dialog = discovery(backend, ambiguous, ui)
            await ui.push_screen(dialog)
            dialog.query_one(Input).value = str(source)
            await pilot.press("enter")
            await settle(pilot)
            assert "Ambiguous variants" in rendered(ui)
            assert not dialog.query_one(SelectionList).display
            assert not dialog.query_one("#discover-reference").display

    asyncio.run(exercise())


def test_review_rejects_changed_digest_after_inspection_and_resize(tmp_path: Path) -> None:
    backend, models, ui = setup_models(tmp_path)
    source = tmp_path / "local.safetensors"
    source.write_bytes(safetensors("tiny"))

    async def exercise() -> None:
        async with ui.run_test(size=(80, 24)) as pilot:
            await settle(pilot)
            dialog = discovery(backend, models, ui)
            await ui.push_screen(dialog)
            dialog.query_one(Input).value = str(source)
            await pilot.press("enter")
            await settle(pilot)
            await pilot.press("space")
            await pilot.resize_terminal(79, 24)
            await pilot.press("ctrl+y")
            await pilot.resize_terminal(80, 24)
            await settle(pilot)
            assert ui.screen is dialog
            assert len(dialog.query_one(SelectionList).selected) == 1
            assert dialog.query_one(Input).value == str(source)
            source.write_bytes(safetensors("replacement"))
            await pilot.press("ctrl+y")
            await settle(pilot)
            assert isinstance(ui.screen, ReviewScreen)
            assert "selection changed" in rendered(ui)
            assert not ui.screen.query_one("#review-copy").display
            assert not backend.jobs.recent()

    asyncio.run(exercise())


def test_download_rejects_credentials_without_echoing_manifest(tmp_path: Path) -> None:
    backend, models, ui = setup_models(tmp_path)
    source = tmp_path / "private.json"
    source.write_text(
        '{"schema":1,"files":[{"url":"https://dummy-secret@test.invalid/f",'
        '"name":"file.gguf","size":44,"sha256":"' + "b" * 64 + '"}]}'
    )

    async def exercise() -> None:
        async with ui.run_test() as pilot:
            await settle(pilot)
            dialog = discovery(backend, models, ui, remote=True)
            await ui.push_screen(dialog)
            dialog.query_one(Input).value = str(source)
            await pilot.press("enter")
            await settle(pilot)
            assert "Invalid pinned HTTPS file" in rendered(ui)
            assert "dummy-secret" not in rendered(ui)
            assert not dialog.query_one("#discover-download").display
            assert not backend.jobs.recent()

    asyncio.run(exercise())
