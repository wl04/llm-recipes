import asyncio
import shlex
from dataclasses import replace
from pathlib import Path
from threading import Event

import pytest
from textual.containers import VerticalScroll
from textual.pilot import Pilot
from textual.widgets import Input, OptionList, Select

from llm_recipes.application.catalog import Kind
from llm_recipes.application.contracts import Job, JobState, Receipt, Request, Snapshot, Workspace
from llm_recipes.application.jobs.operations import Controls
from llm_recipes.application.jobs.recovery import Attempt, Intent
from llm_recipes.application.models.importing import IMPORT, TRANSFER, import_request
from llm_recipes.application.models.local import selection_key
from llm_recipes.application.models.registration import Models
from llm_recipes.application.models.workspace import ImportedVariant, completed_import
from llm_recipes.bootstrap import Launcher, launcher
from llm_recipes.domain.contracts import Options, Review, Step
from llm_recipes.infrastructure.database.submissions import AttemptJournal
from llm_recipes.tui.app import LauncherApp
from llm_recipes.tui.components.bar import ActionButton
from llm_recipes.tui.navigation.registry import ACTIONS
from llm_recipes.tui.workspaces.models.import_model import ImportModel
from llm_recipes.tui.workspaces.profiles.editor import Editor
from tests.models.fixtures import gguf, split_gguf
from tests.models.import_fixture import queue_import
from tests.tui.instances.test_managed import settle
from tests.tui.navigation import activate_action, focus_control, select_workspace
from tests.tui.reviews.test_proposal_c import caption_cell, reference_palette, visible_evidence
from tests.tui.shell.test_shell import PRINCIPAL, check_bar, click_action, rendered
from tests.tui.waits import wait_until


def setup_import(tmp_path: Path) -> tuple[Launcher, LauncherApp]:
    backend = launcher(None, True, authority=tmp_path / "authority")
    backend.store.initialize()
    return backend, LauncherApp(
        backend,
        operations=backend.operations(spawn=lambda *_: None),
        profiles=backend.editor(),
        runtimes=backend.runtimes(),
    )


async def wait_for_text(pilot: Pilot[None], text: str) -> None:
    async with asyncio.timeout(5):
        while text not in rendered(pilot.app):
            await pilot.pause(0.05)


async def use_action(pilot: Pilot[None], key: str, *, pointer: bool = True) -> None:
    if pointer:
        assert await click_action(pilot, f"#import_gguf-{key}")
    else:
        assert isinstance(pilot.app, LauncherApp)
        await activate_action(pilot, pilot.app, f"import_gguf.{key}")


@pytest.mark.parametrize("size", PRINCIPAL)
def test_import_queues_one_copy_when_enter_inspects_then_approves(
    tmp_path: Path, size: tuple[int, int]
) -> None:
    backend, ui = setup_import(tmp_path)
    source = tmp_path / "local.gguf"
    source.write_bytes(gguf("preview", metadata=(("general.name", "Local preview"),)))

    async def exercise() -> None:
        async with ui.run_test(size=size) as pilot:
            await settle(pilot)
            await select_workspace(pilot, ui, Workspace.MODELS)
            await pilot.press("alt+i")
            screen = ui.screen
            field = screen.query_one(Input)
            assert field.has_focus
            field.value = str(source)

            await pilot.press("enter")

            await wait_until(
                pilot,
                lambda: (
                    screen.focused is not None and screen.focused.id == "import_gguf-approve_copy"
                ),
                "Copy model focus after inspection",
            )
            text = check_bar(ui)
            assert "Copy model" in text
            name = screen.query_one("#import-model-name", Input)
            assert name.placeholder == "Local preview"
            assert not name.disabled
            assert not screen.query_one(Select).display
            assert "Model: Local preview" in text
            assert "Destination: Models" in text
            assert "Keeps the originals" in text
            assert f"Size: {source.stat().st_size} B" in text
            assert not backend.jobs.recent()
            assert source.is_file()

            await pilot.press("enter")

            await wait_for_text(pilot, "Queued")
            assert ui.screen is screen
            (job,) = backend.jobs.recent()
            assert dict(job.review.facts)["mode"] == "copy"
            (transfer,) = (step for step in job.review.steps if step.kind == TRANSFER)
            assert dict(transfer.inputs)["source"] == str(source)

    asyncio.run(exercise())


@pytest.mark.parametrize("size", PRINCIPAL)
@pytest.mark.parametrize("pointer", [False, True], ids=["keyboard", "pointer"])
def test_import_preview_preserves_arrow_selection_through_help_and_resize(
    tmp_path: Path, size: tuple[int, int], pointer: bool
) -> None:
    backend, ui = setup_import(tmp_path)
    source = tmp_path / "local.gguf"
    source.write_bytes(gguf("preview"))

    async def exercise() -> None:
        async with ui.run_test(size=size) as pilot:
            await settle(pilot)
            await select_workspace(pilot, ui, Workspace.MODELS)
            await pilot.press("alt+i")
            ui.screen.query_one(Input).value = str(source)
            await wait_for_text(pilot, "Copy model")

            if pointer:
                assert await click_action(pilot, "#import_gguf-copy")
            else:
                await pilot.press("enter")
                await wait_until(
                    pilot,
                    lambda: ui.focused is ui.screen.query_one("#import_gguf-approve_copy"),
                    "Copy model focus",
                )
            await pilot.press("end")

            await wait_for_text(pilot, "Hard link model")
            assert "Enter Hard link model" in rendered(ui)
            focused = ui.screen.query_one("#import_gguf-hard_link")
            assert ui.focused is focused
            svg = ui.export_screenshot()
            cell = caption_cell(svg, "Hard link", focused.content_region)
            focused_style = ui.screen.get_style_at(*cell)
            if ui.no_color:
                assert focused_style.reverse
            else:
                assert focused_style.bgcolor is not None
                assert (
                    focused_style.bgcolor.get_truecolor().hex == reference_palette("dark")["focus"]
                )
            for overlay in ("help", "guard"):
                if overlay == "help":
                    await pilot.press("ctrl+p")
                    assert ui.screen.id == "help"
                    await pilot.press("escape")
                else:
                    await pilot.resize_terminal(79, 24)
                    assert ui.screen.id == "guard"
                    await pilot.resize_terminal(*size)
                await wait_for_text(pilot, "Hard link model")
                assert "Enter Hard link model" in rendered(ui)
                assert ui.screen.focused is ui.screen.query_one("#import_gguf-hard_link")
            assert "Copy model" not in rendered(ui)
            assert source.is_file()
            assert not backend.jobs.recent()
            await pilot.press("enter")
            await wait_for_text(pilot, "Queued")
            (job,) = backend.jobs.recent()
            assert dict(job.review.facts)["mode"] == "hard-link"

    asyncio.run(exercise())


@pytest.mark.parametrize("size", PRINCIPAL)
def test_import_returns_to_path_editing_when_back_is_clicked(
    tmp_path: Path, size: tuple[int, int]
) -> None:
    backend, ui = setup_import(tmp_path)
    source = tmp_path / "model.gguf"
    source.write_bytes(gguf("draft"))

    async def exercise() -> None:
        async with ui.run_test(size=size) as pilot:
            await settle(pilot)
            await select_workspace(pilot, ui, Workspace.MODELS)
            await pilot.press("alt+i")
            screen = ui.screen
            screen.query_one(Input).value = str(source)
            await wait_for_text(pilot, "Copy model")
            name = screen.query_one("#import-model-name", Input)
            name.value = "Kept draft"
            await pilot.pause()
            await wait_for_text(pilot, "Copy model")
            await wait_for_text(pilot, "Model: Kept draft")
            await use_action(pilot, "move")
            await wait_for_text(pilot, "Move model")

            await use_action(pilot, "back")

            assert ui.screen is screen
            paths = screen.query_one("#import-gguf-paths", Input)
            assert paths.has_focus
            assert paths.value == str(source)
            assert name.value == "Kept draft"
            assert not backend.jobs.recent()

    asyncio.run(exercise())


@pytest.mark.parametrize("loss", ["discovery", "method-preview", "variant-preview"])
def test_import_requires_reselection_when_missing_source_returns(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, loss: str
) -> None:
    backend, ui = setup_import(tmp_path)
    source = tmp_path / "models"
    source.mkdir()
    path = source / "local.gguf"
    path.write_bytes(gguf("local"))
    variant_only = loss == "variant-preview"
    if variant_only:
        (source / "another.gguf").write_bytes(gguf("another"))
    removed = path if variant_only else source

    async def exercise() -> None:
        async with ui.run_test(size=(80, 24)) as pilot:
            await settle(pilot)
            await select_workspace(pilot, ui, Workspace.MODELS)
            await pilot.press("alt+i")
            screen = ui.screen
            screen.query_one(Input).value = str(source)
            if variant_only:
                await wait_for_text(pilot, "2 complete model variants")
                await pilot.press("tab", "enter", "end", "enter")
            await wait_for_text(pilot, "Copy model")
            await use_action(pilot, "copy")
            moved = tmp_path / "moved"
            if loss != "discovery":
                preview = Controls.preview

                def remove_source(
                    controls: Controls, request: Request, snapshot: Snapshot
                ) -> Review:
                    if dict(request.options).get("mode") == "hard-link" and not moved.exists():
                        removed.rename(moved)
                    return preview(controls, request, snapshot)

                monkeypatch.setattr(Controls, "preview", remove_source)
            else:
                removed.rename(moved)
            await pilot.press("r")
            await wait_for_text(pilot, "Variant unavailable" if variant_only else "Source missing")
            assert ui.screen.focused is screen.query_one("#import-recheck-source")

            moved.rename(removed)
            await pilot.press("enter")
            await wait_for_text(pilot, "Choose a replacement")

            assert "Copy model" not in rendered(ui)
            assert path.is_file()
            assert not backend.jobs.recent()

    asyncio.run(exercise())


def test_import_preview_ignores_an_older_transfer_read_when_source_changes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    backend, ui = setup_import(tmp_path)
    old_source, new_source = tmp_path / "older.gguf", tmp_path / "newer.gguf"
    old_source.write_bytes(gguf("older"))
    new_source.write_bytes(gguf("newer"))
    started, release, finished = Event(), Event(), Event()
    preview = Controls.preview

    def hold(controls: Controls, request: Request, snapshot: Snapshot) -> Review:
        review = preview(controls, request, snapshot)
        if request.target == str(old_source) and dict(request.options).get("mode") == "hard-link":
            started.set()
            if not release.wait(5):
                raise AssertionError("Test did not release the old transfer preview")
            finished.set()
        return review

    monkeypatch.setattr(Controls, "preview", hold)

    async def exercise() -> None:
        async with ui.run_test(size=(80, 24)) as pilot:
            await settle(pilot)
            await select_workspace(pilot, ui, Workspace.MODELS)
            await pilot.press("alt+i")
            field = ui.screen.query_one(Input)
            field.value = str(old_source)
            try:
                await wait_until(pilot, started.is_set, "old transfer preview")
                field.value = str(new_source)
                await wait_for_text(pilot, "Source: newer.gguf")
            finally:
                release.set()
            await wait_until(pilot, finished.is_set, "old transfer preview completed")

            assert "Source: older.gguf" not in rendered(ui)
            await wait_for_text(pilot, "Copy model")
            await use_action(pilot, "copy")
            await pilot.press("s")
            await wait_for_text(pilot, "exact source and destination")
            await wait_for_text(pilot, "newer.gguf")
            assert "older.gguf" not in rendered(ui)
            assert not backend.jobs.recent()

    asyncio.run(exercise())


def test_import_model_displays_snapshot_modes_without_admitting_a_job(tmp_path: Path) -> None:
    backend, ui = setup_import(tmp_path)
    cache = tmp_path / ("models--example--" + "m" * 120)
    snapshot = cache / "snapshots" / ("a" * 40)
    snapshot.mkdir(parents=True)
    blob = cache / "blobs" / ("b" * 40)
    blob.parent.mkdir()
    blob.write_bytes(gguf("tiny"))
    logical = snapshot / "logical.gguf"
    logical.symlink_to(Path("../../blobs") / blob.name)

    async def exercise() -> None:
        async with ui.run_test(size=(160, 53)) as pilot:
            await settle(pilot)
            await select_workspace(pilot, ui, Workspace.MODELS)
            await pilot.press("alt+i")
            screen = ui.screen
            screen.query_one(Input).value = shlex.quote(str(snapshot))
            await pilot.press("enter")
            await wait_for_text(pilot, "Copy model")

            assert screen.query_one("#import_gguf-move", ActionButton).disabled
            assert not screen.query_one("#import_gguf-copy", ActionButton).disabled
            assert not screen.query_one("#import_gguf-symlink", ActionButton).disabled
            assert screen.query_one("#import_gguf-hard_link", ActionButton).disabled
            text = rendered(ui).replace("\n", "")
            assert "Pinned snapshot imports require Copy or Symlink" in text
            assert "▸ Copy" in text
            await pilot.press("ctrl+s")
            assert not backend.jobs.recent()
            assert "Pinned cache blob:" not in rendered(ui)
            await pilot.press("s")
            await wait_for_text(pilot, "Pinned cache blob:")

            text = rendered(ui).replace("\n", "")
            assert str(blob) in text
            assert str(logical) in text
            assert "Copy model" not in text
            await pilot.press("ctrl+s")
            assert not backend.jobs.recent()
            await pilot.press("escape")
            await wait_for_text(pilot, "Copy model")
            assert ui.screen is screen
            assert not backend.jobs.recent()

    asyncio.run(exercise())


@pytest.mark.parametrize("size", PRINCIPAL)
@pytest.mark.parametrize("pointer", [True, False], ids=["pointer", "keyboard"])
@pytest.mark.parametrize(
    ("mode", "button"),
    [("move", "Move"), ("copy", "Copy"), ("symlink", "Symlink"), ("hard-link", "Hard link")],
)
def test_import_gguf_admits_only_the_explicit_mode_and_shows_inline_progress(
    tmp_path: Path, size: tuple[int, int], mode: str, button: str, pointer: bool
) -> None:
    backend, ui = setup_import(tmp_path)
    source = tmp_path / "incoming files"
    source.mkdir()
    path = source / "tiny.gguf"
    path.write_bytes(gguf("tiny", metadata=(("general.name", "Tiny Import Model"),)))
    original_bytes = path.read_bytes()
    original_inode = path.stat().st_ino

    async def exercise() -> None:
        async with ui.run_test(size=size) as pilot:
            await settle(pilot)
            await select_workspace(pilot, ui, Workspace.MODELS)
            await settle(pilot)
            assert "Import model" in check_bar(ui)
            if pointer:
                assert await pilot.click("#shell-import_gguf")
            else:
                await pilot.press("alt+i")
            screen = ui.screen
            field = screen.query_one(Input)
            assert field.has_focus

            field.value = shlex.quote(str(path))
            await wait_for_text(pilot, "Copy model")
            assert field.has_focus
            assert ui.screen is screen
            assert not backend.jobs.recent()
            assert path.exists()
            text = rendered(ui)
            for expected in (
                "Tiny Import Model",
                "1 shard",
                "tiny.gguf",
                "Symlink",
                "Hard link",
            ):
                assert expected in text
            method = mode.replace("-", "_")
            if pointer:
                await use_action(pilot, method)
            else:
                await pilot.press("enter")
                await wait_until(
                    pilot,
                    lambda: ui.focused is screen.query_one("#import_gguf-approve_copy"),
                    "Copy model focus",
                )
                if mode != "copy":
                    await pilot.press({"move": "up", "symlink": "down", "hard-link": "end"}[mode])
            await wait_for_text(pilot, f"{button} model")
            effect = {
                "move": "Relocate the original files",
                "copy": "Keeps the originals",
                "symlink": "Keep the original targets available",
                "hard-link": "File contents are shared",
            }[mode]
            preview_region = screen.query_one(f"#import_gguf-{method}").region
            painted = visible_evidence(ui.export_screenshot(), preview_region)
            assert "".join(effect.split()) in "".join(painted.split())
            text = check_bar(ui)
            assert f"{button} model" in text
            assert "Destination: Models" in text
            assert not backend.jobs.recent()
            assert path.exists()
            if pointer:
                assert ui.focused is screen.query_one(f"#import_gguf-{method}")
                await use_action(pilot, f"approve_{method}")
            else:
                if mode == "move":
                    assert ui.focused is screen.query_one("#import_gguf-move")
                    await pilot.press("enter")
                    await wait_for_text(pilot, "Enter Move model")
                    assert not backend.jobs.recent()
                    assert ui.focused is screen.query_one("#import_gguf-approve_move")
                assert f"Enter {button} model" in check_bar(ui)
                await pilot.press("enter")
            await wait_for_text(pilot, "Queued")
            assert ui.screen is screen
            (job,) = backend.jobs.recent()
            assert dict(job.review.facts)["mode"] == mode
            assert job.id not in rendered(ui)
            assert str(source) not in rendered(ui).replace("\n", "")
            assert "View job" in rendered(ui)
            assert "Back does not cancel the import." in rendered(ui)
            if pointer:
                assert await pilot.click("#import_gguf-job")
            else:
                await pilot.press("j")
            await wait_for_text(pilot, job.id)
            assert ui.screen.id == "job"
            assert backend.jobs.recent()[0].state == JobState.QUEUED
            await pilot.press("escape")
            assert ui.screen is screen
            assert screen.query_one("#import-gguf-paths", Input).value == shlex.quote(str(path))

            operations = backend.operations(job_id=job.id)
            if mode == "copy":
                proceed = Event()

                def perform(step: Step, intent: str) -> Options:
                    if step.kind == TRANSFER:
                        backend.jobs.report_import(intent, step, 7)
                        assert proceed.wait(5), "Pilot did not observe copy progress"
                    return operations.perform(step, intent)

                worker = replace(operations, perform=perform)
                running = asyncio.create_task(asyncio.to_thread(worker.run, job.id, job.revision))
                try:
                    await wait_for_text(pilot, f"Transfer: 7 / {path.stat().st_size} B")
                    assert "Elapsed:" in rendered(ui)
                    assert job.id not in rendered(ui)
                    assert str(source) not in rendered(ui).replace("\n", "")
                    assert "Back does not cancel the import." in rendered(ui)
                finally:
                    proceed.set()
                    finished = await running
            else:
                finished = await asyncio.to_thread(operations.run, job.id, job.revision)
            assert finished.state == JobState.SUCCEEDED
            await wait_for_text(pilot, "Imported Tiny Import Model")
            await wait_for_text(pilot, "Done" if pointer else "Enter Done")
            assert "Destination: Models" in rendered(ui)
            assert ui.screen is screen
            assert job.id not in rendered(ui)
            assert not screen.query_one(".import-inputs").display
            assert len(backend.jobs.recent()) == 1
            assert path.exists() is (mode != "move")
            transfer = next(step for step in job.review.steps if step.kind == TRANSFER)
            destination = Path(transfer.target)
            assert destination.name == path.name
            assert destination.read_bytes() == original_bytes
            assert destination.is_symlink() is (mode == "symlink")
            if mode == "symlink":
                assert destination.readlink() == path
            assert (destination.stat().st_ino == original_inode) is (mode != "copy")
            outputs = dict(finished.progress[-1].outputs)
            catalog = backend.editor().materials.models.catalog
            item = catalog.get(str(outputs["model"]))
            ((_, variant_id),) = item.inputs
            ((_, artifact_id),) = catalog.get(variant_id).inputs
            assert catalog.get(artifact_id).ownership is None
            if mode == "copy":
                if pointer:
                    await use_action(pilot, "model")
                else:
                    await pilot.press("v")
                await wait_for_text(pilot, variant_id)
                assert ui.screen.id == "artifacts"
                await pilot.press("escape")
                assert ui.screen is screen
                assert field.value == shlex.quote(str(path))
            if mode == "copy":
                await pilot.press("escape")
            elif pointer:
                await use_action(pilot, "done")
            else:
                await pilot.press("enter")
            await wait_for_text(pilot, "Tiny Import Model")
            assert ui.table.selected
            assert ui.table.selected.key == item.id
            await select_workspace(pilot, ui, Workspace.JOBS)
            await settle(pilot)
            assert ui.table.scope is Workspace.JOBS
            assert ui.table.selected
            assert ui.table.selected.key == job.id
            if mode == "copy":
                await select_workspace(pilot, ui, Workspace.MODELS)
                await settle(pilot)
                await pilot.press("f")
                await settle(pilot)
                assert "SHA-256: Not computed" in rendered(ui)

    asyncio.run(exercise())


def test_import_preserves_structured_paths_and_edited_name_when_mode_changes(
    tmp_path: Path,
) -> None:
    backend, ui = setup_import(tmp_path)
    source = tmp_path / "Modèles with 'quotes' and \"spaces\""
    source.mkdir()
    first = source / "tiny-00001-of-00002.gguf"
    second = source / "tiny-00002-of-00002.gguf"
    first.write_bytes(split_gguf(0))
    second.write_bytes(split_gguf(1))

    async def exercise() -> None:
        async with ui.run_test(size=PRINCIPAL[1]) as pilot:
            await settle(pilot)
            await select_workspace(pilot, ui, Workspace.MODELS)
            await pilot.press("alt+i")
            screen = ui.screen
            assert isinstance(screen, ImportModel)

            screen.set_paths((first, second))
            await wait_for_text(pilot, "Copy model")
            await use_action(pilot, "move")
            await wait_for_text(pilot, "Move removes")
            name = screen.query_one("#import-model-name", Input)
            await focus_control(pilot, name)
            name.value = " "
            await pilot.press("ctrl+s")
            await wait_for_text(pilot, "Check the display name")
            assert not backend.jobs.recent()
            name.value = "My model [é]"
            await pilot.press("enter")
            await wait_for_text(pilot, "My model [é]")
            await wait_for_text(pilot, "Move model")
            assert await pilot.click("#import_gguf-copy")
            await wait_for_text(pilot, "▸ Copy")
            await pilot.press("ctrl+p", "escape")
            await wait_for_text(pilot, "▸ Copy")
            assert name.value == "My model [é]"
            assert not backend.jobs.recent()
            assert first.exists()
            assert second.exists()

            await use_action(pilot, "approve_copy")
            await wait_for_text(pilot, "Queued")
            (job,) = backend.jobs.recent()
            assert dict(job.review.facts)["model"] == "My model [é]"
            assert tuple(
                dict(step.inputs)["source"] for step in job.review.steps if step.kind == TRANSFER
            ) == tuple(map(str, (first, second)))

    asyncio.run(exercise())


@pytest.mark.parametrize("size", PRINCIPAL)
def test_import_gguf_disables_confirmation_when_the_paths_no_longer_match_preview(
    tmp_path: Path, size: tuple[int, int]
) -> None:
    backend, ui = setup_import(tmp_path)
    path = tmp_path / "tiny.gguf"
    path.write_bytes(gguf("tiny"))
    missing = tmp_path / "missing.gguf"

    async def exercise() -> None:
        async with ui.run_test(size=size) as pilot:
            await settle(pilot)
            await select_workspace(pilot, ui, Workspace.MODELS)
            await settle(pilot)
            assert await pilot.click("#shell-import_gguf")
            screen = ui.screen
            assert isinstance(screen, ImportModel)
            field = screen.query_one(Input)
            field.value = str(path)
            await wait_for_text(pilot, "Copy model")
            await use_action(pilot, "move")
            await wait_for_text(pilot, "Move model")

            approve = screen.query_one("#import_gguf-approve_move", ActionButton).item
            field.value = shlex.join([str(path), str(missing)])
            screen.dispatch(approve)
            await wait_for_text(pilot, "Model source missing")

            assert not backend.jobs.recent()
            assert "Copy model" not in rendered(ui)
            assert path.exists()
            assert "Move model" not in rendered(ui)

    asyncio.run(exercise())


@pytest.mark.parametrize("size", PRINCIPAL)
def test_import_gguf_preserves_folder_variant_selection_through_help_and_resize(
    tmp_path: Path, size: tuple[int, int]
) -> None:
    backend, ui = setup_import(tmp_path)
    source = tmp_path / "models"
    source.mkdir()
    (source / "a.gguf").write_bytes(gguf("a", metadata=(("general.name", "First choice"),)))
    (source / "b.gguf").write_bytes(gguf("b", metadata=(("general.name", "Second choice"),)))
    (source / "a[bold].gguf").write_bytes(gguf("markup"))

    async def exercise() -> None:
        async with ui.run_test(size=size) as pilot:
            await settle(pilot)
            await select_workspace(pilot, ui, Workspace.MODELS)
            await settle(pilot)
            await pilot.press("alt+i")
            screen = ui.screen
            field = screen.query_one(Input)
            choice = screen.query_one(Select)
            field.value = str(source)
            await wait_for_text(pilot, "3 complete model variants")
            assert "Source paths:" not in rendered(ui)
            assert field.value == str(source)
            assert screen.query_one("#import_gguf-move", ActionButton).disabled

            await pilot.press("tab")
            assert choice.has_focus
            await pilot.press("enter")
            assert "a[bold].gguf" in rendered(ui)
            await pilot.press("end", "enter")
            await wait_for_text(pilot, "Copy model")
            assert "Second choice" in rendered(ui)
            name = screen.query_one("#import-model-name", Input)
            name.value = "Production Beta"
            await pilot.pause()
            await wait_for_text(pilot, "Copy model")
            await wait_for_text(pilot, "Model: Production Beta")
            await pilot.press("ctrl+p")
            assert ui.screen.id == "help"
            guidance = " ".join(rendered(ui).split())
            assert "Transfer methods" in guidance
            assert "Up and Down select a method without importing." in guidance
            assert not backend.jobs.recent()
            await pilot.press("escape")
            await pilot.resize_terminal(79, 24)
            assert ui.screen.id == "guard"
            await pilot.press("enter")
            await pilot.resize_terminal(*size)
            await wait_for_text(pilot, "Copy model")

            assert ui.screen is screen
            assert field.value == str(source)
            assert choice.has_focus
            assert "Source: b.gguf" in rendered(ui)
            assert name.value == "Production Beta"
            assert "Model: Production Beta" in rendered(ui)
            assert not backend.jobs.recent()
            await use_action(pilot, "approve_copy")
            await wait_for_text(pilot, "Queued")
            (job,) = backend.jobs.recent()
            assert dict(job.review.facts)["model"] == "Production Beta"

    asyncio.run(exercise())


@pytest.mark.parametrize("size", PRINCIPAL)
@pytest.mark.parametrize("refresh", ["help", "resize", "manual"])
def test_import_requires_explicit_replacement_when_selected_variant_changes(
    tmp_path: Path, size: tuple[int, int], refresh: str
) -> None:
    backend, ui = setup_import(tmp_path)
    source = tmp_path / "models"
    source.mkdir()
    alpha, beta = source / "Alpha.gguf", source / "Beta.gguf"
    if refresh == "help":
        alpha.write_bytes(gguf("Alpha"))
    beta.write_bytes(gguf("Beta"))

    async def exercise() -> None:
        async with ui.run_test(size=size) as pilot:
            await settle(pilot)
            await select_workspace(pilot, ui, Workspace.MODELS)
            await settle(pilot)
            await pilot.press("alt+i")
            screen = ui.screen
            field = screen.query_one(Input)
            name = screen.query_one("#import-model-name", Input)
            choice = screen.query_one(Select)
            field.value = str(source)
            if refresh == "help":
                await wait_for_text(pilot, "2 complete model variants")
                await pilot.press("tab", "enter", "end", "enter")
            await wait_for_text(pilot, "Source: Beta.gguf")
            name.value = "Production Beta"
            await pilot.pause()
            await wait_for_text(pilot, "Copy model")
            await wait_for_text(pilot, "Model: Production Beta")
            if refresh == "help":
                await pilot.press("ctrl+p")
                assert ui.screen.id == "help"
            elif refresh == "resize":
                await pilot.resize_terminal(79, 24)
                assert ui.screen.id == "guard"
            # Replace the bytes under the same pathname in the single-variant cases.
            beta.unlink()
            if refresh != "help":
                beta.write_bytes(gguf("Beta"))

            if refresh == "help":
                await pilot.press("escape")
            elif refresh == "resize":
                await pilot.resize_terminal(*size)
            else:
                assert await pilot.click("#import_gguf-move")
                await pilot.press("r")
            await wait_for_text(pilot, "Selected variant is no longer available")
            await pilot.press("ctrl+s")
            assert "Move model" not in rendered(ui)
            await settle(pilot)

            replacement = alpha if refresh == "help" else beta
            assert not backend.jobs.recent()
            assert replacement.exists()
            assert "Selected variant is no longer available" in rendered(ui)
            assert "Unavailable: Beta.gguf" in rendered(ui)
            assert field.visible
            assert field.display
            assert field.value == str(source)
            assert "Source paths:" not in rendered(ui)
            assert ui.screen.focused is screen.query_one("#import-recheck-source")
            await pilot.press("enter")
            await wait_for_text(pilot, "Selected variant is no longer available")
            assert "Move model" not in rendered(ui)
            assert not backend.jobs.recent()
            assert name.value == ""
            await pilot.click(choice)
            assert choice.query_one(OptionList).has_focus
            await pilot.press("end", "enter")
            await wait_for_text(pilot, f"Source: {replacement.name}")
            assert "Production Beta" not in rendered(ui)
            assert not backend.jobs.recent()
            await use_action(pilot, "move")
            await wait_for_text(pilot, "Move model")
            await use_action(pilot, "approve_move")
            await wait_for_text(pilot, "Queued")
            (job,) = backend.jobs.recent()
            assert dict(job.review.facts)["model"] != "Production Beta"
            assert tuple(
                dict(step.inputs)["source"] for step in job.review.steps if step.kind == TRANSFER
            ) == (str(replacement),)

    asyncio.run(exercise())


@pytest.mark.parametrize("size", PRINCIPAL)
def test_import_does_not_reuse_name_when_cleared_selection_changes_identity(
    tmp_path: Path, size: tuple[int, int]
) -> None:
    backend, ui = setup_import(tmp_path)
    source = tmp_path / "models"
    source.mkdir()
    alpha, beta = source / "Alpha.gguf", source / "Beta.gguf"
    alpha.write_bytes(gguf("Alpha"))
    beta.write_bytes(gguf("Beta"))

    async def exercise() -> None:
        async with ui.run_test(size=size) as pilot:
            await settle(pilot)
            await select_workspace(pilot, ui, Workspace.MODELS)
            await settle(pilot)
            await pilot.press("alt+i")
            screen = ui.screen
            screen.query_one(Input).value = str(source)
            choice = screen.query_one(Select)
            await wait_for_text(pilot, "2 complete model variants")
            await pilot.press("tab", "enter", "end", "enter")
            await wait_for_text(pilot, "Source: Beta.gguf")
            screen.query_one("#import-model-name", Input).value = "Production Beta"
            await wait_for_text(pilot, "Model: Production Beta")

            assert choice.has_focus
            await pilot.press("enter", "home", "enter")
            await wait_for_text(pilot, "2 complete model variants")
            beta.unlink()
            beta.write_bytes(gguf("Replacement"))
            await pilot.press("r")
            await wait_for_text(pilot, "2 complete model variants")
            await pilot.press("enter", "end", "enter")
            await wait_for_text(pilot, "Source: Beta.gguf")

            assert "Production Beta" not in rendered(ui)
            assert not backend.jobs.recent()
            await use_action(pilot, "move")
            await wait_for_text(pilot, "Move model")
            await use_action(pilot, "approve_move")
            await wait_for_text(pilot, "Queued")
            (job,) = backend.jobs.recent()
            assert dict(job.review.facts)["model"] != "Production Beta"

    asyncio.run(exercise())


@pytest.mark.parametrize("size", PRINCIPAL)
def test_transfer_help_shows_the_selected_method_without_approving(
    tmp_path: Path, size: tuple[int, int]
) -> None:
    backend, ui = setup_import(tmp_path)
    source = tmp_path / "atlas.gguf"
    source.write_bytes(gguf("Atlas Desk"))

    async def exercise() -> None:
        async with ui.run_test(size=size) as pilot:
            await settle(pilot)
            await select_workspace(pilot, ui, Workspace.MODELS)
            await pilot.press("alt+i")
            screen = ui.screen
            screen.query_one(Input).value = str(source)
            await wait_for_text(pilot, "Copy model")
            screen.query_one("#import-model-name", Input).value = "Atlas Desk"
            await pilot.pause()
            await wait_for_text(pilot, "Copy model")
            await wait_for_text(pilot, "Model: Atlas Desk")
            await use_action(pilot, "move")
            await wait_for_text(pilot, "Move model")
            focus = ui.focused

            await pilot.press("ctrl+p")

            text = " ".join(rendered(ui).split())
            assert ui.screen.id == "help"
            assert "Atlas Desk" in text
            assert "Move model" in text
            assert "Transfer methods" in text
            assert "Navigation and inspection" in text
            menu = ui.screen.query_one(OptionList)
            approve = menu.get_option_index("import_gguf.approve_move")
            assert await pilot.click(menu, offset=(2, approve))
            await pilot.press("enter", "s", "ctrl+o")
            assert ui.screen.id == "help"
            assert not backend.jobs.recent()
            assert source.exists()

            await pilot.press("escape")
            assert ui.screen is screen
            await wait_for_text(pilot, "Move model")
            assert ui.focused is focus

    asyncio.run(exercise())


@pytest.mark.parametrize("size", PRINCIPAL)
def test_import_inspects_new_path_when_edit_is_covered_by_help(
    tmp_path: Path, size: tuple[int, int]
) -> None:
    backend, ui = setup_import(tmp_path)
    first = tmp_path / "first.gguf"
    second = tmp_path / "second.gguf"
    first.write_bytes(gguf("First model"))
    second.write_bytes(gguf("Second model"))

    async def exercise() -> None:
        async with ui.run_test(size=size) as pilot:
            await settle(pilot)
            await select_workspace(pilot, ui, Workspace.MODELS)
            await settle(pilot)
            await pilot.press("alt+i")
            screen = ui.screen
            assert isinstance(screen, ImportModel)
            field = screen.query_one(Input)
            field.value = str(first)
            await wait_for_text(pilot, "Copy model")

            field.value = str(second)
            screen.dispatch(next(action for action in ACTIONS if action.id == "import_gguf.help"))
            await wait_for_text(pilot, "Help")
            assert ui.screen.id == "help"
            await pilot.press("escape")
            await wait_for_text(pilot, f"Source: {second.name}")

            assert ui.screen is screen
            assert second.name in rendered(ui)
            assert first.name not in rendered(ui)
            assert not backend.jobs.recent()
            assert first.exists()
            assert second.exists()

    asyncio.run(exercise())


@pytest.mark.parametrize("size", PRINCIPAL)
def test_import_gguf_refuses_approval_when_an_inspected_explicit_shard_changes(
    tmp_path: Path, size: tuple[int, int]
) -> None:
    backend, ui = setup_import(tmp_path)
    source = tmp_path / "two split files"
    source.mkdir()
    first = source / "tiny-00001-of-00002.gguf"
    second = source / "tiny-00002-of-00002.gguf"
    first.write_bytes(split_gguf(0))
    second.write_bytes(split_gguf(1))

    async def exercise() -> None:
        async with ui.run_test(size=size) as pilot:
            await settle(pilot)
            await select_workspace(pilot, ui, Workspace.MODELS)
            await settle(pilot)
            await pilot.press("alt+i")
            screen = ui.screen
            assert isinstance(screen, ImportModel)
            screen.query_one(Input).value = shlex.join((str(first), str(second)))
            await wait_for_text(pilot, "Copy model")
            await use_action(pilot, "move")
            await wait_for_text(pilot, "Move model")
            text = rendered(ui)
            assert "2 shards" in text
            await pilot.press("s")
            await wait_for_text(pilot, "exact source and destination")
            await wait_for_text(pilot, first.name)
            ui.screen.query_one(VerticalScroll).focus()
            await pilot.press("end")
            await wait_for_text(pilot, second.name)
            await pilot.press("escape")
            await wait_for_text(pilot, "Move model")
            second.write_bytes(gguf("not a shard"))

            await use_action(pilot, "approve_move")
            await wait_for_text(pilot, "Not admitted")

            assert ui.screen is screen
            assert not backend.jobs.recent()
            assert first.exists()
            assert second.exists()

    asyncio.run(exercise())


@pytest.mark.parametrize("size", PRINCIPAL)
def test_import_preview_keeps_decision_facts_visible_with_long_metadata(
    tmp_path: Path, size: tuple[int, int]
) -> None:
    backend, ui = setup_import(tmp_path)
    source = tmp_path / "long-metadata.gguf"
    architecture = "exotic-" + "a" * 1200
    source.write_bytes(gguf(architecture, metadata=(("general.name", "模" * 120),)))

    async def exercise() -> None:
        async with ui.run_test(size=size) as pilot:
            await select_workspace(pilot, ui, Workspace.MODELS)
            await pilot.press("alt+i")
            ui.screen.query_one("#import-gguf-paths", Input).value = str(source)
            await wait_for_text(pilot, "Copy model")

            text = rendered(ui)
            screen = ui.screen
            assert screen.query_one("#import-model-name", Input).placeholder == "模" * 120
            assert "模模模" in text
            assert "Source: long-metadata.gguf" in text
            assert "1 shard" in text
            assert "Keeps the originals" in text
            assert "Destination: Models" in text
            assert "exotic-" not in text
            await use_action(pilot, "copy")
            focus = ui.focused
            await pilot.press("s")
            await wait_for_text(pilot, "exact source and destination")
            ui.screen.query_one(VerticalScroll).focus()
            await pilot.press("down", "down", "down", "down", "down")
            await wait_for_text(pilot, "Architecture:")
            await wait_for_text(pilot, "exotic-")
            await pilot.press("escape")
            await wait_for_text(pilot, "Copy model")
            assert ui.focused is focus
            assert not backend.jobs.recent()

    asyncio.run(exercise())


@pytest.mark.parametrize("job_changed", [False, True], ids=["same-revision", "stale-decision"])
def test_cancel_import_checks_the_receipted_job_revision_on_confirmation(
    tmp_path: Path, job_changed: bool
) -> None:
    backend, ui = setup_import(tmp_path)
    source = tmp_path / "original.gguf"
    source.write_bytes(gguf("tiny"))

    async def exercise() -> None:
        async with ui.run_test(size=(80, 24)) as pilot:
            await select_workspace(pilot, ui, Workspace.MODELS)
            await pilot.press("alt+i")
            screen = ui.screen
            screen.query_one(Input).value = str(source)
            await wait_for_text(pilot, "Copy model")
            await use_action(pilot, "approve_copy")
            await wait_for_text(pilot, "Queued")
            (job,) = backend.jobs.recent()

            await pilot.press("c")
            await wait_for_text(pilot, "Cancel job")
            assert ui.screen.id == "cancel"
            assert ui.focused is ui.screen.query_one("#cancel-back")
            assert job.id in rendered(ui)
            await pilot.press("escape")
            assert ui.screen is screen
            assert backend.jobs.recent()[0].state == JobState.QUEUED

            await pilot.press("c")
            await wait_for_text(pilot, "Cancel job")
            if job_changed:
                finished = await asyncio.to_thread(backend.run_worker, job.id, job.revision)
                assert finished.state == JobState.SUCCEEDED
            assert await pilot.click("#cancel-confirm")
            if job_changed:
                await wait_for_text(pilot, "Already finished. No cancellation requested.")
            else:
                await wait_for_text(pilot, "Cancelled")
            (observed,) = backend.jobs.recent()
            assert observed.id == job.id
            assert observed.state == (JobState.SUCCEEDED if job_changed else JobState.CANCELLED)
            assert source.is_file()

    asyncio.run(exercise())


def test_cancel_import_leaves_job_inspection_available_while_pending(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    backend, ui = setup_import(tmp_path)
    source = tmp_path / "original.gguf"
    source.write_bytes(gguf("tiny"))
    release = Event()
    requests: list[str] = []
    cancel = Controls.cancel

    def pause_cancel(controls: Controls, job_id: str, revision: int) -> Job:
        requests.append(job_id)
        assert release.wait(timeout=15)
        return cancel(controls, job_id, revision)

    monkeypatch.setattr(Controls, "cancel", pause_cancel)

    async def exercise() -> None:
        async with ui.run_test(size=(80, 24)) as pilot:
            await select_workspace(pilot, ui, Workspace.MODELS)
            await pilot.press("alt+i")
            importer = ui.screen
            importer.query_one(Input).value = str(source)
            await wait_for_text(pilot, "Copy model")
            await use_action(pilot, "approve_copy")
            await wait_for_text(pilot, "Queued")
            (job,) = backend.jobs.recent()

            await pilot.press("c")
            await wait_for_text(pilot, "Cancel this Job?")
            assert await pilot.click("#cancel-confirm")
            try:
                await wait_for_text(pilot, "Requesting cancellation")
                await pilot.press("c")
                assert ui.screen is importer
                await use_action(pilot, "job")
                await wait_for_text(pilot, job.id)
                assert ui.screen.id == "job"
                await pilot.press("escape")
                assert ui.screen is importer
            finally:
                release.set()

            await wait_for_text(pilot, "Cancelled")
            assert requests == [job.id]

    asyncio.run(exercise())


def test_import_shows_the_planned_registration_name_for_unsorted_shards(
    tmp_path: Path,
) -> None:
    _, ui = setup_import(tmp_path)
    sources = (
        tmp_path / "zulu/model-00001-of-00002.gguf",
        tmp_path / "alpha/model-00002-of-00002.gguf",
    )
    for index, source in enumerate(sources):
        source.parent.mkdir()
        source.write_bytes(split_gguf(index))

    async def exercise() -> None:
        async with ui.run_test(size=(80, 24)) as pilot:
            await select_workspace(pilot, ui, Workspace.MODELS)
            await pilot.press("alt+i")
            ui.screen.query_one(Input).value = shlex.join(map(str, sources))
            await wait_for_text(pilot, "Copy model")

            text = rendered(ui)
            assert "Model: alpha" in text
            assert "Model: zulu" not in text

    asyncio.run(exercise())


def test_move_approval_stays_unavailable_until_exact_paths_fit(tmp_path: Path) -> None:
    backend, ui = setup_import(tmp_path)
    directory = tmp_path.joinpath(*("long-directory-" + "q" * 170 for _ in range(5)))
    directory.mkdir(parents=True)
    source = directory / "move.gguf"
    source.write_bytes(gguf("tiny"))

    async def exercise() -> None:
        async with ui.run_test(size=(160, 45)) as pilot:
            await select_workspace(pilot, ui, Workspace.MODELS)
            await pilot.press("alt+i")
            screen = ui.screen
            assert isinstance(screen, ImportModel)
            screen.path.value = str(source)
            await wait_for_text(pilot, "Copy model")
            await use_action(pilot, "move")
            await wait_for_text(pilot, "Move model")
            approval = screen.query_one("#import_gguf-approve_move", ActionButton)
            details = screen.query_one(".import-feedback").region
            summary = visible_evidence(ui.export_screenshot(), details)
            assert str(directory) in "".join(summary.split())

            await pilot.resize_terminal(80, 24)
            await wait_for_text(pilot, "Enlarge the terminal")
            screen.dispatch(approval.item)

            assert "Move model" not in rendered(ui)
            assert not backend.jobs.recent()
            assert source.is_file()
            assert ui.screen is screen

    asyncio.run(exercise())


@pytest.mark.parametrize("size", PRINCIPAL)
@pytest.mark.parametrize("pointer", [False, True], ids=["keyboard", "pointer"])
def test_first_use_import_recovers_the_exact_model_after_a_lost_reply(
    tmp_path: Path, size: tuple[int, int], pointer: bool, monkeypatch: pytest.MonkeyPatch
) -> None:
    backend, ui = setup_import(tmp_path)
    source = tmp_path / "incoming"
    source.mkdir()
    stem = "atlas-" + "q" * 90
    chosen = tuple(source / f"{stem}-{index:05}-of-00002.gguf" for index in (1, 2))
    for index, path in enumerate(chosen):
        path.write_bytes(split_gguf(index))
    excluded = source / "z-other.gguf"
    excluded.write_bytes(gguf("tiny"))
    original_approve = Controls.approve
    submissions: list[str] = []

    def lose_reply(controls: Controls, review: Review, submission_id: str) -> Receipt | Review:
        submissions.append(submission_id)
        original_approve(controls, review, submission_id)
        raise OSError("Simulated lost response")

    monkeypatch.setattr(Controls, "approve", lose_reply)

    async def exercise() -> None:
        async with ui.run_test(size=size) as pilot:
            await wait_until(pilot, lambda: ui.focused is ui.first_use, "first-use menu")
            if pointer:
                assert await pilot.click(ui.first_use, offset=(3, 2))
            else:
                await pilot.press("home", "down", "enter")
            screen = ui.screen
            assert isinstance(screen, ImportModel)
            screen.query_one(Input).value = str(source)
            await wait_for_text(pilot, "2 complete model variants")
            await pilot.press("tab", "enter", "home", "down", "enter")
            await wait_for_text(pilot, "Copy model")
            assert "2 shards" in rendered(ui)
            assert "Excluded variants: 1" in rendered(ui)
            assert not backend.jobs.recent()

            await use_action(pilot, "approve_copy", pointer=pointer)
            await wait_for_text(pilot, "Submission unknown")
            assert "View job" not in rendered(ui)
            await use_action(pilot, "check", pointer=pointer)
            await wait_for_text(pilot, "Queued")
            (job,) = backend.jobs.recent()
            (submission,) = submissions
            assert submission not in rendered(ui)
            assert job.id not in rendered(ui)
            transfers = [step for step in job.review.steps if step.kind == TRANSFER]
            reviewed_sources = tuple(dict(step.inputs)["source"] for step in transfers)
            assert reviewed_sources == tuple(map(str, chosen))

            release = Event()
            operations = backend.operations(job_id=job.id)

            def transfer(step: Step, intent: str) -> Options:
                if step.kind == TRANSFER and Path(step.target).name == chosen[1].name:
                    backend.jobs.report_import(intent, step, 7)
                    assert release.wait(10)
                return operations.perform(step, intent)

            worker = replace(operations, perform=transfer)
            running = asyncio.create_task(asyncio.to_thread(worker.run, job.id, job.revision))
            total = sum(path.stat().st_size for path in chosen)
            overall = f"Overall: {chosen[0].stat().st_size + 7} / {total} B"
            try:
                await wait_for_text(pilot, overall)
                assert screen.transfer_name.region.y == screen.sheet.region.y + 1
                assert str(source) not in rendered(ui).replace("\n", "")
                assert job.id not in rendered(ui)
                assert "Shard 2 of 2" in rendered(ui)
                await use_action(pilot, "job", pointer=pointer)
                await wait_for_text(pilot, job.id)
                assert ui.screen.id == "job"
                await pilot.press("escape")
                await wait_for_text(pilot, overall)
                assert ui.screen is screen
                assert ui.focused is screen.query_one("#import_gguf-job", ActionButton)
            finally:
                release.set()
                finished = await running
            assert finished.state == JobState.SUCCEEDED
            await wait_for_text(pilot, "View model")
            assert ui.screen is screen
            assert not screen.query_one(".import-inputs").display
            assert screen.transfer_name.region.y == screen.sheet.region.y + 1
            assert "complete model variants" not in rendered(ui)
            assert "Use this model" not in rendered(ui)
            for original, step in zip(chosen, transfers, strict=True):
                assert Path(step.target).read_bytes() == original.read_bytes()
            assert excluded.is_file()
            assert not (Path(transfers[0].target).parent / excluded.name).exists()
            assert not backend.profiles().catalog.list(Kind.PROFILE)

            await use_action(pilot, "model", pointer=pointer)
            model_key = str(dict(finished.progress[-1].outputs)["model"])
            model = backend.editor().materials.models.catalog.get(model_key)
            ((_, variant),) = model.inputs
            await wait_for_text(pilot, variant)
            assert ui.screen.id == "artifacts"
            await pilot.press("escape")
            assert ui.screen is screen
            assert tuple(item.id for item in backend.jobs.recent()) == (job.id,)

    asyncio.run(exercise())


@pytest.mark.parametrize("size", PRINCIPAL)
def test_import_gguf_recovers_a_lost_receipt_without_submitting_again(
    tmp_path: Path, size: tuple[int, int], monkeypatch: pytest.MonkeyPatch
) -> None:
    backend, ui = setup_import(tmp_path)
    path = tmp_path / "tiny.gguf"
    path.write_bytes(gguf("tiny"))
    approve = Controls.approve
    submissions: list[str] = []

    def lose_receipt(controls: Controls, review: Review, submission_id: str) -> Receipt | Review:
        submissions.append(submission_id)
        approve(controls, review, submission_id)
        raise OSError("Simulated lost response")

    monkeypatch.setattr(Controls, "approve", lose_receipt)

    async def exercise() -> None:
        async with ui.run_test(size=size) as pilot:
            await settle(pilot)
            await select_workspace(pilot, ui, Workspace.MODELS)
            await settle(pilot)
            await pilot.press("alt+i")
            ui.screen.query_one(Input).value = str(path)
            await wait_for_text(pilot, "Copy model")
            await use_action(pilot, "move")
            await wait_for_text(pilot, "Move model")
            await use_action(pilot, "approve_move")
            await wait_for_text(pilot, "Submission unknown")
            assert len(submissions) == 1
            screen = rendered(ui)
            assert f"Store: {backend.store.identity()}" in screen
            assert f"Submission: {submissions[0]}" in screen
            (job,) = backend.jobs.recent()
            await pilot.press("escape")
            await settle(pilot)

            await pilot.press("alt+i")
            assert ui.screen.query_one(Input).disabled
            assert ui.screen.query_one("#import_gguf-move", ActionButton).disabled
            assert await pilot.click("#import_gguf-check")
            await wait_for_text(pilot, "Queued")

            assert job.id not in rendered(ui)
            assert job.review.store not in rendered(ui)
            assert submissions[0] not in rendered(ui)
            assert len(submissions) == 1
            assert tuple(item.id for item in backend.jobs.recent()) == (job.id,)

            await pilot.press("j")
            await settle(pilot)
            assert ui.screen.id == "job"
            assert f"Store: {job.review.store}" in rendered(ui)
            assert f"Submission: {submissions[0]}" in rendered(ui)
            await pilot.press("escape")
            await settle(pilot)
            assert ui.screen.id == "import_gguf"
            finished = backend.jobs.cancel(job.id, job.revision)
            backend.jobs.clear(finished.id, finished.revision)
            await pilot.press("j")
            await wait_for_text(pilot, "History cleared")
            assert ui.screen.id == "import_gguf"
            assert job.id in rendered(ui)
            assert f"Store: {job.review.store}" in rendered(ui)
            assert f"Submission: {submissions[0]}" in rendered(ui)
            assert "View job" not in rendered(ui)
            assert len(submissions) == 1

    asyncio.run(exercise())


@pytest.mark.parametrize("scenario", ["check", "refresh", "replacement"])
def test_recovery_preserves_the_open_import_draft_after_another_client_abandons(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, scenario: str
) -> None:
    backend = launcher(None, True, authority=tmp_path / "authority")
    store = backend.store.initialize()
    recovery = backend.job_recovery()
    ui = LauncherApp(
        backend,
        operations=backend.operations(spawn=lambda *_: None),
        profiles=backend.editor(),
        runtimes=backend.runtimes(),
        recovery=recovery,
    )
    path = tmp_path / "tiny.gguf"
    path.write_bytes(gguf("tiny"))
    submissions: list[str] = []

    def lose_response(_: Controls, review: Review, submission_id: str) -> Receipt | Review:
        submissions.append(submission_id)
        raise OSError("Simulated lost response")

    monkeypatch.setattr(Controls, "approve", lose_response)

    async def exercise() -> None:
        async with ui.run_test(size=(120, 30)) as pilot:
            await select_workspace(pilot, ui, Workspace.MODELS)
            await settle(pilot)
            await pilot.press("alt+i")
            screen = ui.screen
            assert isinstance(screen, ImportModel)
            await settle(pilot)
            screen.path.value = str(path)
            await wait_for_text(pilot, "Copy model")
            screen.display_name.value = "Draft edited name"
            await pilot.press("enter")
            await wait_for_text(pilot, "Model: Draft edited name")
            await use_action(pilot, "move")
            await wait_for_text(pilot, "Move model")
            await use_action(pilot, "approve_move")
            await wait_for_text(pilot, "Submission unknown")
            (attempt,) = recovery.entries(store)
            if scenario == "refresh":
                assert await pilot.click("#import_gguf-check")
                await wait_for_text(pilot, "Move model")
                assert await pilot.click("#import_gguf-copy")
                await wait_for_text(pilot, "▸ Copy")
                assert "Copy model" not in rendered(ui)

            backend.job_recovery().abandon_absent(attempt)
            if scenario == "refresh":
                await pilot.press("r")
            elif scenario == "replacement":
                replacement = replace(attempt, submission_id="another-client", digest="f" * 64)
                with recovery.attempts.sending(replacement, repeat=False):
                    pass
                started, release = Event(), Event()
                find = AttemptJournal.find

                def delay_find(journal: AttemptJournal, intent: Intent) -> Attempt | None:
                    started.set()
                    assert release.wait(5)
                    return find(journal, intent)

                monkeypatch.setattr(AttemptJournal, "find", delay_find)
                assert await pilot.click("#import_gguf-check")
                try:
                    assert await asyncio.to_thread(started.wait, 2)
                    assert screen.path.disabled
                    assert screen.choice.disabled
                    assert screen.display_name.disabled
                finally:
                    release.set()
                await wait_for_text(pilot, "Submission unanswered")
                text = rendered(ui)
                assert "Submission: another-client" in text
                assert "Import a model" in text
                assert "Draft edited name" not in text
                assert screen.display_name.disabled
            else:
                assert await pilot.click("#import_gguf-check")
            if scenario != "replacement":
                await wait_for_text(pilot, "Model: Draft edited name")

            assert screen.path.value == str(path)
            assert screen.display_name.value == "Draft edited name"
            assert submissions == [attempt.submission_id]
            assert not backend.jobs.recent()

    asyncio.run(exercise())


def test_import_gguf_withholds_move_approval_from_the_more_menu(tmp_path: Path) -> None:
    backend, ui = setup_import(tmp_path)
    path = tmp_path / "tiny.gguf"
    path.write_bytes(gguf("tiny"))

    async def exercise() -> None:
        async with ui.run_test(size=PRINCIPAL[1]) as pilot:
            await settle(pilot)
            await select_workspace(pilot, ui, Workspace.MODELS)
            await settle(pilot)
            await pilot.press("alt+i")
            screen = ui.screen
            screen.query_one(Input).value = str(path)
            await wait_for_text(pilot, "Copy model")
            await use_action(pilot, "move")
            await wait_for_text(pilot, "Move model")

            await pilot.press("ctrl+o")
            assert ui.screen.id == "more"
            assert "Move model" not in rendered(ui)
            await pilot.press("ctrl+s", "escape")
            await settle(pilot)

            assert ui.screen is screen
            assert not backend.jobs.recent()
            await wait_for_text(pilot, "Move model")
            assert path.exists()

    asyncio.run(exercise())


def test_import_gguf_presents_the_original_job_when_reopened_during_approval(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    backend, ui = setup_import(tmp_path)
    path = tmp_path / "tiny.gguf"
    path.write_bytes(gguf("tiny"))
    approve = Controls.approve
    proceed = Event()
    submissions: list[str] = []

    def approve_later(controls: Controls, review: Review, submission_id: str) -> Receipt | Review:
        submissions.append(submission_id)
        assert proceed.wait(5), "Pilot did not reopen the form"
        return approve(controls, review, submission_id)

    monkeypatch.setattr(Controls, "approve", approve_later)

    async def exercise() -> None:
        async with ui.run_test(size=PRINCIPAL[0]) as pilot:
            await settle(pilot)
            await select_workspace(pilot, ui, Workspace.MODELS)
            await settle(pilot)
            await pilot.press("alt+i")
            original = ui.screen
            original.query_one(Input).value = str(path)
            await wait_for_text(pilot, "Copy model")
            await use_action(pilot, "move")
            await wait_for_text(pilot, "Move model")
            await use_action(pilot, "approve_move")
            await wait_for_text(pilot, "Submitting")
            assert "Back does not cancel the request." in rendered(ui)
            await pilot.press("ctrl+s", "ctrl+s", "enter")

            try:
                await pilot.press("escape")
                await wait_for_text(pilot, "Import model")
                await pilot.press("alt+i")
                assert ui.screen is not original
                assert ui.screen.query_one(Input).disabled
                assert ui.screen.query_one("#import_gguf-move", ActionButton).disabled
            finally:
                proceed.set()
            await wait_for_text(pilot, "Queued")

            (job,) = backend.jobs.recent()
            assert job.id not in rendered(ui)
            await pilot.press("j")
            await wait_for_text(pilot, job.id)
            assert ui.screen.id == "job"
            assert len(submissions) == 1

    asyncio.run(exercise())


def test_quit_refuses_exit_while_import_admission_is_in_flight(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    backend, ui = setup_import(tmp_path)
    path = tmp_path / ("long-" * 40) / "tiny.gguf"
    path.parent.mkdir()
    path.write_bytes(gguf("tiny"))
    approve = Controls.approve
    started, release = Event(), Event()
    submissions: list[str] = []

    def approve_later(controls: Controls, review: Review, submission_id: str) -> Receipt | Review:
        submissions.append(submission_id)
        started.set()
        assert release.wait(5)
        return approve(controls, review, submission_id)

    monkeypatch.setattr(Controls, "approve", approve_later)

    async def exercise() -> None:
        async with ui.run_test(size=PRINCIPAL[0]) as pilot:
            await settle(pilot)
            await select_workspace(pilot, ui, Workspace.MODELS)
            await pilot.press("alt+i")
            ui.screen.query_one(Input).value = str(path)
            await wait_for_text(pilot, "Copy model")
            await use_action(pilot, "move")
            await wait_for_text(pilot, "Move model")
            try:
                await use_action(pilot, "approve_move")
                assert await asyncio.to_thread(started.wait, 2)

                await pilot.press("ctrl+q")
                await wait_for_text(pilot, "Quit unavailable")
                assert str(path) in rendered(ui).replace("\n", "")
                assert "submission is in progress" in rendered(ui)
                assert not ui.screen.query_one("#quit-confirm").display
                assert not backend.jobs.recent()
                await pilot.press("escape")
                await pilot.resize_terminal(40, 12)
                await pilot.press("ctrl+q")
                refusal = " ".join(rendered(ui).split())
                assert "Quit unavailable" in refusal
                assert "Import" in refusal
                assert "submission is in progress" in refusal
                assert ui.focused is ui.screen.query_one("#quit-back")
                assert not ui.screen.query_one("#quit-confirm").display
                await pilot.resize_terminal(*PRINCIPAL[0])
            finally:
                release.set()

            await wait_for_text(pilot, "Queued")
            (job,) = backend.jobs.recent()
            assert job.state == JobState.QUEUED
            assert job.id not in rendered(ui)
            assert len(submissions) == 1

    asyncio.run(exercise())


@pytest.mark.parametrize("from_detail", [False, True])
def test_import_gguf_shows_the_original_disposition_when_finished_job_history_is_cleared(
    tmp_path: Path, from_detail: bool
) -> None:
    backend, ui = setup_import(tmp_path)
    path = tmp_path / "tiny.gguf"
    path.write_bytes(gguf("tiny"))

    async def exercise() -> None:
        async with ui.run_test(size=PRINCIPAL[0]) as pilot:
            await settle(pilot)
            await select_workspace(pilot, ui, Workspace.MODELS)
            await settle(pilot)
            await pilot.press("alt+i")
            screen = ui.screen
            screen.query_one(Input).value = str(path)
            await wait_for_text(pilot, "Copy model")
            await use_action(pilot, "approve_copy")
            await wait_for_text(pilot, "Queued")
            (job,) = backend.jobs.recent()

            if not from_detail:
                await pilot.press("ctrl+p")
                assert ui.screen.id == "help"
            operations = backend.operations(job_id=job.id)
            finished = await asyncio.to_thread(operations.run, job.id, job.revision)
            assert finished.state == JobState.SUCCEEDED
            if from_detail:
                await wait_for_text(pilot, f"Imported {dict(job.review.facts)['model']}")
                assert await pilot.click("#import_gguf-job")
                await wait_for_text(pilot, job.id)
                assert ui.screen is not screen
            backend.jobs.clear(finished.id, finished.revision)
            await pilot.press("escape")
            await wait_for_text(pilot, "History cleared")

            assert ui.screen is screen
            text = rendered(ui)
            assert job.id in text
            assert "succeeded" in text
            assert "Open Jobs" not in text
            assert "View job" not in text
            assert not backend.jobs.recent()

    asyncio.run(exercise())


def test_import_gguf_admits_a_new_job_after_cleared_cancellation(tmp_path: Path) -> None:
    backend, ui = setup_import(tmp_path)
    path = tmp_path / "tiny.gguf"
    path.write_bytes(gguf("tiny"))

    async def exercise() -> None:
        async with ui.run_test(size=PRINCIPAL[0]) as pilot:
            await settle(pilot)
            await select_workspace(pilot, ui, Workspace.MODELS)
            await settle(pilot)
            await pilot.press("alt+i")
            ui.screen.query_one(Input).value = str(path)
            await wait_for_text(pilot, "Copy model")
            await use_action(pilot, "approve_copy")
            await wait_for_text(pilot, "Queued")
            (original,) = backend.jobs.recent()
            cancelled = backend.jobs.cancel(original.id, original.revision)
            await wait_for_text(pilot, "Cancelled")
            backend.jobs.clear(cancelled.id, cancelled.revision)

            await pilot.press("r")
            await wait_for_text(pilot, "History cleared")
            await pilot.press("escape")
            await pilot.press("alt+i")
            ui.screen.query_one(Input).value = str(path)
            await wait_for_text(pilot, "Copy model")
            await use_action(pilot, "approve_copy")
            await wait_for_text(pilot, "Queued")

            (fresh,) = backend.jobs.recent()
            assert fresh.id != original.id
            assert fresh.review.digest == original.review.digest
            assert path.is_file()

    asyncio.run(exercise())


@pytest.mark.parametrize("size", PRINCIPAL)
def test_import_escape_preserves_the_draft_when_editing_its_display_name(
    tmp_path: Path, size: tuple[int, int]
) -> None:
    backend, ui = setup_import(tmp_path)
    source = tmp_path / "tiny.gguf"
    source.write_bytes(gguf("tiny"))

    async def exercise() -> None:
        async with ui.run_test(size=size) as pilot:
            await select_workspace(pilot, ui, Workspace.MODELS)
            await pilot.press("alt+i")
            await settle(pilot)
            screen = ui.screen
            paths = screen.query_one("#import-gguf-paths", Input)
            paths.value = str(source)
            await wait_for_text(pilot, "Copy model")
            name = screen.query_one("#import-model-name", Input)
            name.focus()
            name.value = "Atlas Desk"
            await pilot.pause()
            await wait_for_text(pilot, "Copy model")
            await wait_for_text(pilot, "Model: Atlas Desk")
            assert ui.focused is name

            await pilot.press("escape")

            assert ui.screen is screen
            assert ui.focused is screen.query_one("#import_gguf-back")
            assert paths.value == str(source)
            assert name.value == "Atlas Desk"
            assert not backend.jobs.recent()

    asyncio.run(exercise())


@pytest.mark.parametrize("size", PRINCIPAL)
def test_import_keeps_move_unapproved_when_home_selects_it(
    tmp_path: Path, size: tuple[int, int]
) -> None:
    backend, ui = setup_import(tmp_path)
    source = tmp_path / "tiny.gguf"
    source.write_bytes(gguf("tiny"))

    async def exercise() -> None:
        async with ui.run_test(size=size) as pilot:
            await select_workspace(pilot, ui, Workspace.MODELS)
            await pilot.press("alt+i")
            await settle(pilot)
            screen = ui.screen
            screen.query_one("#import-gguf-paths", Input).value = str(source)
            await wait_for_text(pilot, "Copy model")
            await use_action(pilot, "copy")

            await pilot.press("home")

            await wait_for_text(pilot, "Move model")
            assert ui.focused is screen.query_one("#import_gguf-move", ActionButton)
            assert "original" in rendered(ui).lower()
            assert "Remove from" in rendered(ui)
            assert isinstance(screen, ImportModel)
            summary = visible_evidence(ui.export_screenshot(), screen.body.region)
            assert source.parent.name in "".join(summary.split())
            await pilot.press("ctrl+s")
            assert not backend.jobs.recent()
            assert source.is_file()
            await pilot.press("enter")
            assert ui.screen is screen
            assert ui.focused is screen.query_one("#import_gguf-approve_move", ActionButton)
            assert "Enter Move model" in rendered(ui)
            assert not backend.jobs.recent()
            assert source.is_file()

    asyncio.run(exercise())


@pytest.mark.parametrize("size", PRINCIPAL)
@pytest.mark.parametrize(
    "folders",
    [
        ("north/shards", "south/shards"),
        ("shards", "shards/shards"),
        ("same-prefix-" + "q" * 90 + "-north", "same-prefix-" + "q" * 90 + "-south"),
        ("q" * 40 + "north" + "x" * 65, "q" * 40 + "south" + "x" * 65),
        ("q" * 52 + " north", "q" * 52 + "  north"),
    ],
    ids=["siblings", "nested", "long-siblings", "middle-difference", "spaces-at-wrap"],
)
def test_import_move_preview_identifies_sources_when_shards_span_directories(
    tmp_path: Path, size: tuple[int, int], folders: tuple[str, str]
) -> None:
    backend, ui = setup_import(tmp_path)
    root = tmp_path / ("long-shared-location-" + "q" * 58)
    sources = tuple(
        root / folder / f"atlas-{index:05d}-of-00002.gguf"
        for index, folder in enumerate(folders, 1)
    )
    for index, source in enumerate(sources):
        source.parent.mkdir(parents=True)
        source.write_bytes(split_gguf(index))

    async def exercise() -> None:
        async with ui.run_test(size=size) as pilot:
            await select_workspace(pilot, ui, Workspace.MODELS)
            await pilot.press("alt+i")
            screen = ui.screen
            screen.query_one(Input).value = shlex.join(map(str, sources))
            await wait_for_text(pilot, "Copy model")

            await use_action(pilot, "move")
            await wait_for_text(pilot, "Move model")

            text = rendered(ui)
            assert "Source directories: 2" in text
            assert isinstance(screen, ImportModel)
            summary = "".join(visible_evidence(ui.export_screenshot(), screen.body.region).split())
            common = root / "shards" if folders[0] == "shards" else root
            assert f"Removefrom{common}:" in summary
            for source in sources:
                relative = str(source.relative_to(common)).replace(" ", "␠")
                assert relative in summary
            assert "Destination: Models" in text
            assert "Move removes 2 original paths" in text
            assert screen.query_one("#import_gguf-move", ActionButton).has_focus
            assert not backend.jobs.recent()

    asyncio.run(exercise())


@pytest.mark.parametrize(("size", "lost_reply"), [(PRINCIPAL[0], False), (PRINCIPAL[1], True)])
def test_import_returns_the_registered_variant_to_the_unsaved_originating_profile(
    tmp_path: Path, size: tuple[int, int], lost_reply: bool, monkeypatch: pytest.MonkeyPatch
) -> None:
    backend, ui = setup_import(tmp_path)
    source = tmp_path / "split model"
    source.mkdir()
    first = source / "tiny-00001-of-00002.gguf"
    first.write_bytes(split_gguf(0))
    second = source / "tiny-00002-of-00002.gguf"
    second.write_bytes(split_gguf(1))
    paths = shlex.join((str(first), str(second)))

    other = tmp_path / "other.gguf"
    other.write_bytes(gguf("other"))
    prior = queue_import(backend, other, "prior-variant", name="Shared display name")
    earlier = backend.jobs.inspect_job(prior.job_id)
    earlier = backend.operations(job_id=earlier.id).run(earlier.id, earlier.revision)
    assert earlier.state == JobState.SUCCEEDED
    backend.jobs.clear(earlier.id, earlier.revision)
    approve = Controls.approve
    submissions: list[str] = []

    def admitted(controls: Controls, review: Review, submission_id: str) -> Receipt | Review:
        submissions.append(submission_id)
        result = approve(controls, review, submission_id)
        if lost_reply:
            raise OSError("Simulated lost response")
        return result

    monkeypatch.setattr(Controls, "approve", admitted)

    async def exercise() -> None:
        async with ui.run_test(size=size) as pilot:
            await settle(pilot)
            await pilot.press("n")
            await settle(pilot)
            editor = ui.screen
            assert isinstance(editor, Editor)
            editor.name_input.value = "My unsaved profile"
            assert await pilot.click("#profile-more")
            editor.port.value = "6190"
            editor.served.value = "fixture-api"
            editor.port.focus()
            await settle(pilot)
            assert ui.focused is editor.port
            await pilot.press("alt+i")
            await settle(pilot)
            screen = ui.screen
            screen.query_one("#import-gguf-paths", Input).value = paths
            await wait_for_text(pilot, "Copy model")
            screen.query_one("#import-model-name", Input).value = "Shared display name"
            await pilot.pause()
            await wait_for_text(pilot, "Model: Shared display name")
            await wait_for_text(pilot, "Copy model")
            await use_action(pilot, "approve_copy", pointer=size == PRINCIPAL[0])
            if lost_reply:
                await wait_for_text(pilot, "Submission unknown")
                assert "Checking cannot create another Job." in rendered(ui)
                assert ui.screen.query_one("#import_gguf-check", ActionButton).has_focus
                await use_action(pilot, "check", pointer=False)
            await wait_for_text(pilot, "Queued")
            (job,) = backend.jobs.recent()
            await pilot.press("j")
            await wait_for_text(pilot, job.id)
            await pilot.press("escape")
            assert ui.screen is screen
            assert screen.query_one("#import-gguf-paths", Input).value == paths

            finished = await asyncio.to_thread(
                backend.operations(job_id=job.id).run, job.id, job.revision
            )
            assert finished.state == JobState.SUCCEEDED
            model = str(dict(finished.progress[-1].outputs)["model"])
            ((_, variant),) = backend.editor().materials.models.catalog.get(model).inputs
            await wait_for_text(pilot, "Use this model")
            assert ui.screen is screen
            assert not editor.selected
            assert "Imported Shared display name" in check_bar(ui)
            if lost_reply:
                await wait_for_text(pilot, "Enter Use this model")
                await pilot.press("enter")
            else:
                await use_action(pilot, "use_model")
            await wait_until(pilot, lambda: ui.screen is editor, "return to profile draft")

            assert editor.selected.get("model") == variant
            await wait_for_text(pilot, first.name)
            assert first.name in str(editor.selectors["model"].label)
            assert ui.focused is editor.port
            assert editor.name_input.value == "My unsaved profile"
            assert editor.port.value == "6190"
            assert editor.served.value == "fixture-api"
            assert not backend.editor().materials.models.catalog.list(Kind.PROFILE)
            assert tuple(item.id for item in backend.jobs.recent()) == (job.id,)
            assert len(submissions) == 1

    asyncio.run(exercise())


@pytest.mark.parametrize("invalidated", ["files", "history"])
def test_import_refuses_model_handoff_when_evidence_becomes_unavailable(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, invalidated: str
) -> None:
    backend, ui = setup_import(tmp_path)
    path = tmp_path / "tiny.gguf"
    path.write_bytes(gguf("tiny"))

    async def exercise() -> None:
        async with ui.run_test(size=PRINCIPAL[1]) as pilot:
            await select_workspace(pilot, ui, Workspace.MODELS)
            await pilot.press("alt+i")
            await settle(pilot)
            screen = ui.screen
            screen.query_one("#import-gguf-paths", Input).value = str(path)
            await wait_for_text(pilot, "Copy model")
            await use_action(pilot, "approve_copy")
            await wait_for_text(pilot, "Queued")
            (job,) = backend.jobs.recent()
            finished = await asyncio.to_thread(
                backend.operations(job_id=job.id).run, job.id, job.revision
            )
            assert finished.state == JobState.SUCCEEDED
            await wait_for_text(pilot, "View model")
            if invalidated == "files":
                transfer = next(step for step in job.review.steps if step.kind == TRANSFER)
                Path(transfer.target).unlink()
            else:

                def clear_after_verification(
                    models: Models, job: Job, *, verify_files: bool = False
                ) -> ImportedVariant:
                    imported = completed_import(models, job, verify_files=verify_files)
                    if verify_files:
                        backend.jobs.clear(job.id, job.revision)
                    return imported

                monkeypatch.setattr(
                    "llm_recipes.tui.workspaces.models.import_model.completed_import",
                    clear_after_verification,
                )

            await use_action(pilot, "model")
            await wait_for_text(
                pilot,
                "History cleared" if invalidated == "history" else "Imported variant unavailable",
            )

            assert ui.screen is screen
            assert "View model" not in rendered(ui)
            assert path.exists()
            if invalidated == "files":
                assert "View job" in rendered(ui)
                assert tuple(item.id for item in backend.jobs.recent()) == (job.id,)
            else:
                assert not backend.jobs.recent()

    asyncio.run(exercise())


def test_import_does_not_offer_profile_handoff_for_another_drafts_recovered_submission(
    tmp_path: Path,
) -> None:
    backend, _ = setup_import(tmp_path)
    recovery = backend.job_recovery()
    operations = backend.operations(spawn=lambda *_: None)
    ui = LauncherApp(
        backend,
        operations=operations,
        profiles=backend.editor(),
        runtimes=backend.runtimes(),
        recovery=recovery,
    )
    path = tmp_path / "tiny.gguf"
    path.write_bytes(gguf("tiny"))
    snapshot = backend.observe(Workspace.PROFILES)
    (variant,) = backend.editor().materials.models.discover_import((path,)).scan.variants
    request = import_request(
        (path,), "copy", selected=selection_key(variant), offline=snapshot.offline
    )
    review = operations.preview(request, snapshot)
    attempt = Attempt.from_review((snapshot.store, IMPORT, "import_gguf"), review, "other-draft")

    async def exercise() -> None:
        async with ui.run_test(size=PRINCIPAL[1]) as pilot:
            await settle(pilot)
            await select_workspace(pilot, ui, Workspace.PROFILES)
            await pilot.press("n")
            await settle(pilot)
            editor = ui.screen
            assert isinstance(editor, Editor)
            editor.name_input.value = "Another profile draft"
            with recovery.attempts.sending(attempt, repeat=False):
                pass
            await pilot.press("alt+i")
            await wait_for_text(pilot, "Submission unanswered")
            await use_action(pilot, "check")
            importer = ui.screen
            field = importer.query_one("#import-gguf-paths", Input)
            await wait_until(pilot, lambda: field.has_focus and field.visible, "editable path")
            await pilot.press(*str(path))
            assert field.value == str(path)
            await wait_for_text(pilot, "Copy model")

            receipt = recovery.send(attempt, review, operations.approve, repeat=True)
            assert isinstance(receipt, Receipt)
            await use_action(pilot, "approve_copy")
            await wait_for_text(pilot, "Queued")
            (job,) = backend.jobs.recent()
            assert job.id == receipt.job_id
            await asyncio.to_thread(backend.operations(job_id=job.id).run, job.id, job.revision)
            await wait_for_text(pilot, f"Imported {dict(job.review.facts)['model']}")

            assert "View model" in rendered(ui)
            assert "Use this model" not in rendered(ui)
            await pilot.press("escape")
            assert ui.screen is editor
            assert isinstance(editor, Editor)
            assert editor.name_input.value == "Another profile draft"
            assert not editor.selected.get("model")

    asyncio.run(exercise())


def test_import_resets_move_to_copy_when_the_same_variant_is_reselected(tmp_path: Path) -> None:
    backend, ui = setup_import(tmp_path)
    (tmp_path / "Alpha.gguf").write_bytes(gguf("Alpha"))
    (tmp_path / "Beta.gguf").write_bytes(gguf("Beta"))

    async def exercise() -> None:
        async with ui.run_test(size=PRINCIPAL[1]) as pilot:
            await select_workspace(pilot, ui, Workspace.MODELS)
            await pilot.press("alt+i")
            await settle(pilot)
            screen = ui.screen
            screen.query_one("#import-gguf-paths", Input).value = str(tmp_path)
            await wait_for_text(pilot, "2 complete model variants")
            choice = screen.query_one(Select)
            await pilot.click(choice)
            await pilot.press("end", "enter")
            await wait_for_text(pilot, "Source: Beta.gguf")
            await use_action(pilot, "move")
            await wait_for_text(pilot, "Move model")

            choice.clear()
            await wait_for_text(pilot, "2 complete model variants")
            await pilot.click(choice)
            await pilot.press("end", "enter")
            await wait_for_text(pilot, "Copy model")

            assert "Move model" not in rendered(ui)
            assert "▸ Copy" in rendered(ui)
            assert not backend.jobs.recent()

    asyncio.run(exercise())


@pytest.mark.parametrize("enough_space", [True, False])
def test_import_rechecks_copy_capacity_without_binding_the_free_space_sample(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, enough_space: bool
) -> None:
    backend, ui = setup_import(tmp_path)
    path = tmp_path / "tiny.gguf"
    path.write_bytes(gguf("tiny"))
    available = 100_000
    monkeypatch.setattr(
        "llm_recipes.infrastructure.storage.import_library._available_bytes", lambda _: available
    )

    async def exercise() -> None:
        nonlocal available
        async with ui.run_test(size=PRINCIPAL[1]) as pilot:
            await select_workspace(pilot, ui, Workspace.MODELS)
            await pilot.press("alt+i")
            await settle(pilot)
            field = ui.screen.query_one("#import-gguf-paths", Input)
            field.value = str(path)
            await wait_for_text(pilot, "Copy model")
            await use_action(pilot, "copy")
            await pilot.press("s")
            await wait_for_text(pilot, "100000 B available at last check")
            await pilot.press("escape")
            await wait_for_text(pilot, "Copy model")
            available = path.stat().st_size if enough_space else 0

            await use_action(pilot, "approve_copy")

            if enough_space:
                await wait_for_text(pilot, "Queued")
                assert len(backend.jobs.recent()) == 1
            else:
                await wait_for_text(pilot, "Not admitted")
                assert "Not enough space" in rendered(ui)
                assert not backend.jobs.recent()
                assert field.value == str(path)
                assert field.visible
                assert field.display
                assert field.has_focus
                other = tmp_path / "another.gguf"
                other.write_bytes(gguf("another"))
                available = 100_000
                field.value = str(other)
                await pilot.press("enter")
                await wait_for_text(pilot, "Enter Copy model")
                await pilot.press("enter")
                await wait_for_text(pilot, "Queued")
                (retry,) = backend.jobs.recent()
                assert retry.review.target == str(other)
            assert path.is_file()

    asyncio.run(exercise())


def test_import_refuses_a_destination_conflict_after_inspecting_typed_shards(
    tmp_path: Path,
) -> None:
    backend, ui = setup_import(tmp_path)
    incoming = tmp_path / "incoming files"
    incoming.mkdir()
    first = incoming / "tiny-00001-of-00002.gguf"
    second = incoming / "tiny-00002-of-00002.gguf"
    first.write_bytes(split_gguf(0))
    second.write_bytes(split_gguf(1))
    paths = shlex.join((str(first), str(second)))

    async def exercise() -> None:
        async with ui.run_test(size=PRINCIPAL[1]) as pilot:
            await select_workspace(pilot, ui, Workspace.MODELS)
            await pilot.press("alt+i")
            await settle(pilot)
            screen = ui.screen
            assert isinstance(screen, ImportModel)
            field = screen.query_one("#import-gguf-paths", Input)
            field.value = shlex.quote(str(first))
            await wait_for_text(pilot, "No complete model variant")
            assert not backend.jobs.recent()
            field.value = paths
            await wait_for_text(pilot, "Copy model")
            assert screen.decision is not None
            destination = Path(str(dict(screen.decision.facts)["destination"]))
            destination.mkdir(parents=True)
            occupied = destination / first.name
            occupied.write_bytes(b"occupied")

            await use_action(pilot, "approve_copy")
            await wait_for_text(pilot, "Not admitted")

            assert ui.screen is screen
            assert not backend.jobs.recent()
            assert field.value == paths
            assert field.visible
            assert field.display
            assert occupied.read_bytes() == b"occupied"
            assert tuple(path.read_bytes() for path in (first, second)) == (
                split_gguf(0),
                split_gguf(1),
            )

    asyncio.run(exercise())


@pytest.mark.layout
def test_import_move_preview_keeps_safe_focus_when_it_reflows_in_monochrome(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("NO_COLOR", "1")
    backend, ui = setup_import(tmp_path)
    directory = tmp_path / "incoming files with a long path for the narrow import review"
    directory.mkdir()
    source = directory / "tiny.gguf"
    source.write_bytes(gguf("tiny"))

    async def exercise() -> None:
        async with ui.run_test(size=(160, 45)) as pilot:
            await select_workspace(pilot, ui, Workspace.MODELS)
            await pilot.press("alt+i")
            await settle(pilot)
            screen = ui.screen
            field = screen.query_one("#import-gguf-paths", Input)
            field.value = shlex.quote(str(source))
            await wait_for_text(pilot, "Copy model")
            await use_action(pilot, "move")

            for theme, size in (
                ("textual-dark", (160, 45)),
                ("textual-light", (120, 30)),
                ("textual-light", (80, 24)),
            ):
                ui.theme = theme
                await pilot.resize_terminal(*size)
                await wait_for_text(pilot, "Move model")
                text = check_bar(ui)
                assert "Move removes" in text
                assert ui.focused is screen.query_one("#import_gguf-move", ActionButton)
            await pilot.resize_terminal(80, 23)
            assert ui.screen.id == "guard"
            await pilot.press("ctrl+s", "enter")
            await pilot.resize_terminal(80, 24)
            await wait_for_text(pilot, "Move model")

            assert ui.screen is screen
            assert ui.focused is screen.query_one("#import_gguf-move", ActionButton)
            assert field.value == shlex.quote(str(source))
            assert not backend.jobs.recent()
            assert source.is_file()

    asyncio.run(exercise())
