import asyncio
from pathlib import Path

import pytest
from textual.widgets import Input

from llm_recipes.application.catalog import Kind, Resource
from llm_recipes.application.contracts import JobState, Request, Snapshot, Workspace
from llm_recipes.application.models.importing import import_request
from llm_recipes.bootstrap import Launcher
from llm_recipes.tui.app import LauncherApp
from llm_recipes.tui.components.picker import ResourcePicker
from llm_recipes.tui.navigation.dialogs import Dialog
from llm_recipes.tui.workspaces.models import Artifacts
from tests.instances.test_runtime import approve, preview
from tests.models.fixtures import gguf
from tests.models.import_fixture import cached_manifest
from tests.tui.instances.test_managed import settle
from tests.tui.models.test_discover import setup_models
from tests.tui.navigation import select_workspace
from tests.tui.shell.test_shell import BREAKPOINTS, PRINCIPAL, check_bar, click_action, rendered
from tests.tui.waits import wait_until


def _registered_variants(backend: Launcher, root: Path) -> Snapshot:
    manifest = cached_manifest(backend, root, {name: gguf(name) for name in ("one", "two")})
    job = approve(backend, preview(backend, Request("models.acquire", str(manifest))), "register")
    assert backend.run_worker(job, 1).state == JobState.SUCCEEDED
    return backend.observe(Workspace.MODELS)


@pytest.mark.parametrize("size", [*PRINCIPAL, *BREAKPOINTS])
def test_models_reports_registered_variants_without_claiming_file_verification(
    tmp_path: Path, size: tuple[int, int]
) -> None:
    backend, models, _ = setup_models(tmp_path)
    ui = LauncherApp(
        backend,
        operations=backend.operations(spawn=lambda *_: None),
        profiles=backend.editor(),
        runtimes=backend.runtimes(),
    )
    (row,) = _registered_variants(backend, tmp_path / "local").rows
    jobs_before = backend.jobs.recent()

    async def exercise() -> None:
        async with ui.run_test(size=size) as pilot:
            await select_workspace(pilot, ui, Workspace.MODELS)
            await settle(pilot)

            text = check_bar(ui)
            assert row.label in text
            assert "2 variants" in text
            assert "Completeness unknown" in text
            assert "0 profiles" in text
            assert "Variants" in text
            assert "Import model" in text
            assert "Enter View model" in text
            target = ui.table.target
            assert target is not None
            assert target.key == row.key
            assert not models.catalog.list(Kind.PROFILE)
            assert backend.jobs.recent() == jobs_before

    asyncio.run(exercise())


@pytest.mark.parametrize("size", PRINCIPAL)
def test_rename_updates_selected_model_without_available_source(
    tmp_path: Path, size: tuple[int, int]
) -> None:
    backend, models, _ = setup_models(tmp_path)
    ui = LauncherApp(
        backend,
        operations=backend.operations(spawn=lambda *_: None),
        profiles=backend.editor(),
        runtimes=backend.runtimes(),
    )
    root = tmp_path / "local"
    (row,) = _registered_variants(backend, root).rows
    root.rename(tmp_path / "disconnected")

    async def exercise() -> None:
        async with ui.run_test(size=size) as pilot:
            await settle(pilot)
            await select_workspace(pilot, ui, Workspace.MODELS)
            await settle(pilot)
            assert ui.table.selected
            assert ui.table.selected.key == row.key
            await pilot.press("ctrl+u")
            await settle(pilot)
            assert "Rename model" in rendered(ui)
            field = ui.screen.query_one(Input)
            assert field.has_focus
            assert field.value == "local"
            field.value = "Lab rename"
            await settle(pilot)
            if size[0] == 80:
                assert await pilot.click("#rename-confirm")
            else:
                await pilot.press("ctrl+s")

            def renamed() -> bool:
                selected = ui.table.selected
                return (
                    len(ui.screen_stack) == 1
                    and selected is not None
                    and selected.key == row.key
                    and selected.label == "Lab rename"
                    and "Lab rename" in rendered(ui)
                )

            await wait_until(pilot, renamed, "the renamed model selected in Models")

    asyncio.run(exercise())
    assert models.catalog.get(row.key).label == "Lab rename"
    assert len(backend.jobs.recent()) == 1


@pytest.mark.parametrize("size", PRINCIPAL)
@pytest.mark.parametrize("pointer", [False, True])
def test_artifacts_returns_to_exact_chosen_variant_after_new_profile(
    tmp_path: Path, size: tuple[int, int], pointer: bool
) -> None:
    backend, models, ui = setup_models(tmp_path)
    ui.theme = "textual-light" if pointer else "textual-dark"
    snapshot = _registered_variants(backend, tmp_path / "local")
    (row,) = snapshot.rows
    created: list[str] = []

    def editor(key: str) -> Dialog:
        created.append(key)
        return Dialog("details", text=key)

    async def exercise() -> None:
        async with ui.run_test(size=size) as pilot:
            await settle(pilot)
            assert ui.commands
            dialog = Artifacts(ui.reads, ui.commands, models, snapshot, row, editor)
            await ui.push_screen(dialog)
            await settle(pilot)
            assert "2 variants" in check_bar(ui)
            await pilot.press("n")
            assert not created
            if pointer:
                assert await pilot.click("#artifacts-select")
            else:
                await pilot.press("v")
            await settle(pilot)
            picker = ui.screen
            assert isinstance(picker, ResourcePicker)
            assert len(picker.targets) == 2
            target = picker.targets[1]
            assert target
            await pilot.press("down")
            if pointer:
                assert await pilot.click("#picker-choose")
            else:
                await pilot.press("enter")
            await settle(pilot)
            assert target.key in str(dialog.body.content)
            assert "F32" in check_bar(ui)
            if pointer:
                assert await click_action(pilot, "#artifacts-new")
            else:
                await pilot.press("n")
            await settle(pilot)
            assert created == [target.key]
            await pilot.press("escape")
            await settle(pilot)
            assert ui.screen is dialog
            assert target.key in str(dialog.body.content)
            assert not models.catalog.list(Kind.PROFILE)

    asyncio.run(exercise())


@pytest.mark.layout
@pytest.mark.parametrize("size", BREAKPOINTS)
def test_artifacts_shows_variant_picker_and_selected_files_at_breakpoints(
    tmp_path: Path, size: tuple[int, int]
) -> None:
    backend, models, ui = setup_models(tmp_path)
    snapshot = _registered_variants(backend, tmp_path / "local")
    (row,) = snapshot.rows

    async def exercise() -> None:
        async with ui.run_test(size=size) as pilot:
            await settle(pilot)
            assert ui.commands
            dialog = Artifacts(
                ui.reads,
                ui.commands,
                models,
                snapshot,
                row,
                lambda key: Dialog("details", text=key),
            )
            await ui.push_screen(dialog)
            await settle(pilot)
            assert "2 variants" in check_bar(ui)
            assert await pilot.click("#artifacts-select")
            await settle(pilot)
            picker = ui.screen
            assert isinstance(picker, ResourcePicker)
            assert picker.choices.has_focus
            text = rendered(ui)
            assert "one / Registered" in text
            assert "two / Registered" in text
            assert await pilot.click("#picker-choose")
            await settle(pilot)
            assert ui.screen is dialog
            text = check_bar(ui)
            assert "Selected:" in text
            assert "F32" in text
            assert "Files and shards: 1" in text
            assert dialog.query_one("#artifacts-new").display

    asyncio.run(exercise())


def test_artifacts_directs_to_import_after_shard_change(tmp_path: Path) -> None:
    backend, models, ui = setup_models(tmp_path)
    root = tmp_path / "local"
    root.mkdir()
    first = root / "model-00001-of-00002.gguf"
    second = root / "model-00002-of-00002.gguf"
    first.write_bytes(gguf("tiny", count=2))
    second.write_bytes(gguf("tiny", count=2, shard=1, tensor="v"))
    review = preview(backend, import_request((root,), "symlink"))
    job = approve(backend, review, "import")
    assert backend.run_worker(job, 1).state == JobState.SUCCEEDED
    (variant,) = models.catalog.list(Kind.VARIANT)
    models.catalog.publish(
        (
            Resource("profile-a", Kind.PROFILE, "chat", "{}", (("model", variant.id),)),
            Resource("profile-b", Kind.PROFILE, "code", "{}", (("draft", variant.id),)),
            Resource("converted", Kind.CONVERSION, "packed", "{}", (("source", variant.id),)),
        )
    )
    snapshot = backend.observe(Workspace.MODELS)
    (row,) = snapshot.rows

    async def exercise() -> None:
        async with ui.run_test() as pilot:
            await settle(pilot)
            assert ui.commands
            dialog = Artifacts(
                ui.reads,
                ui.commands,
                models,
                snapshot,
                row,
                lambda key: Dialog("details", text=key),
            )
            await ui.push_screen(dialog)
            await settle(pilot)
            assert "Not verified" in rendered(ui)
            for label in ("chat", "code", "draft", "packed", first.name, second.name):
                assert label in str(dialog.body.content)
            assert f"External link target: {first}" in str(dialog.body.content)
            assert f"External link target: {second}" in str(dialog.body.content)
            await pilot.press("f")
            await settle(pilot)
            assert "Verified" in rendered(ui)
            first.write_bytes(gguf("changed"))
            await pilot.press("f")
            await settle(pilot)
            assert "Verification failed" in rendered(ui)
            assert first.name in str(dialog.body.content)
            await pilot.press("e")
            await settle(pilot)
            assert ui.screen is dialog
            assert "Import model" in str(dialog.body.content)
            assert not dialog.query_one("#artifacts-repair").display
            assert first.read_bytes() == gguf("changed")
            assert len(backend.jobs.recent()) == 1

    asyncio.run(exercise())
