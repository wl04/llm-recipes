import asyncio
import shlex
from dataclasses import replace
from pathlib import Path
from threading import Event

import pytest
from textual.pilot import Pilot
from textual.widgets import Input, OptionList, Select

from llm_recipes.application.contracts import JobState, Receipt, Workspace
from llm_recipes.application.jobs.operations import Controls
from llm_recipes.application.jobs.recovery import Attempt, Intent
from llm_recipes.application.models.importing import TRANSFER
from llm_recipes.bootstrap import Launcher, launcher
from llm_recipes.domain.contracts import Options, Review, Step
from llm_recipes.infrastructure.database.submissions import AttemptJournal
from llm_recipes.tui.app import LauncherApp
from llm_recipes.tui.components.bar import ActionButton
from llm_recipes.tui.navigation.registry import ACTIONS
from llm_recipes.tui.workspaces.models.import_model import ImportModel
from tests.models.fixtures import gguf, split_gguf
from tests.tui.instances.test_managed import settle
from tests.tui.navigation import select_workspace
from tests.tui.shell.test_shell import PRINCIPAL, check_bar, click_action, rendered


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
            await wait_for_text(pilot, "Choose a transfer mode")

            assert screen.query_one("#import_gguf-move", ActionButton).disabled
            assert not screen.query_one("#import_gguf-copy", ActionButton).disabled
            assert not screen.query_one("#import_gguf-symlink", ActionButton).disabled
            assert screen.query_one("#import_gguf-hard_link", ActionButton).disabled
            text = rendered(ui).replace("\n", "")
            assert "Pinned snapshot imports require Copy or Symlink" in text
            assert str(logical) in text
            assert "Pinned cache blob:" in text
            assert str(blob) in text
            assert "Transfer: Move (unavailable)" in text
            await pilot.press("ctrl+s")
            assert not backend.jobs.recent()
            assert await pilot.click("#import_gguf-copy")
            await wait_for_text(pilot, "Transfer: Copy")
            assert not backend.jobs.recent()

    asyncio.run(exercise())


@pytest.mark.parametrize("size", PRINCIPAL)
@pytest.mark.parametrize(
    ("mode", "button", "pointer"),
    [
        ("move", "Move", True),
        ("copy", "Copy", False),
        ("symlink", "Symlink", True),
        ("hard-link", "Hard link", False),
    ],
)
def test_import_gguf_admits_only_the_explicit_mode_and_shows_inline_progress(
    tmp_path: Path, size: tuple[int, int], mode: str, button: str, pointer: bool
) -> None:
    backend, ui = setup_import(tmp_path)
    source = tmp_path / "incoming files"
    source.mkdir()
    path = source / "tiny.gguf"
    path.write_bytes(gguf("tiny", metadata=(("general.name", "Tiny Import Model"),)))

    async def exercise() -> None:
        async with ui.run_test(size=size) as pilot:
            await settle(pilot)
            await select_workspace(pilot, ui, Workspace.MODELS)
            await settle(pilot)
            assert "Import Model" in check_bar(ui)
            if pointer:
                assert await pilot.click("#shell-import_gguf")
            else:
                await pilot.press("alt+i")
            screen = ui.screen
            field = screen.query_one(Input)
            assert field.has_focus

            field.value = shlex.quote(str(path))
            await wait_for_text(pilot, "Review import")
            assert field.has_focus
            await pilot.press("enter")
            await wait_for_text(pilot, "Review import")
            assert ui.screen is screen
            assert not backend.jobs.recent()
            assert path.exists()
            text = rendered(ui)
            for expected in (
                "Tiny Import Model",
                "1 shard",
                "Destination:",
                "Register model: Tiny Import Model",
                "tiny.gguf",
                "Move removes",
                f"Copy: {path.stat().st_size} B",
                "Symlink",
                "Hard link",
            ):
                assert expected in text
            if size[0] >= 120:
                assert "→" in text

            target = screen.query_one(f"#import_gguf-{mode.replace('-', '_')}", ActionButton)
            assert target.item.label == button
            if pointer:
                assert await click_action(pilot, f"#{target.id}")
            elif target.display:
                for _ in range(10):
                    if target.has_focus:
                        break
                    await pilot.press("tab")
                assert target.has_focus
                await pilot.press("enter")
            else:
                await pilot.press("ctrl+o")
                options = ui.screen.query_one(OptionList)
                while options.get_option_at_index(options.highlighted or 0).id != target.item.id:
                    assert options.highlighted is not None
                    assert options.highlighted < options.option_count - 1
                    await pilot.press("down")
                await pilot.press("enter")
            await wait_for_text(pilot, f"Transfer: {button}")
            assert not backend.jobs.recent()
            assert path.exists()
            if pointer:
                assert await pilot.click("#import_gguf-approve")
            else:
                await pilot.press("ctrl+s")
            await wait_for_text(pilot, "Queued")
            assert ui.screen is screen
            (job,) = backend.jobs.recent()
            assert dict(job.review.facts)["mode"] == mode
            assert "View job" in rendered(ui)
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
                    await wait_for_text(pilot, f"running 7 / {path.stat().st_size}")
                finally:
                    proceed.set()
                    finished = await running
            else:
                finished = await asyncio.to_thread(operations.run, job.id, job.revision)
            assert finished.state == JobState.SUCCEEDED
            await wait_for_text(pilot, "Succeeded")
            assert ui.screen is screen
            assert len(backend.jobs.recent()) == 1
            assert path.exists() is (mode != "move")
            await pilot.press("escape")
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
            await wait_for_text(pilot, "Move removes")
            name = screen.query_one("#import-model-name", Input)
            name.value = " "
            await pilot.press("ctrl+s")
            await wait_for_text(pilot, "Check the display name")
            assert not backend.jobs.recent()
            name.value = "My model [é]"
            await pilot.press("enter")
            await wait_for_text(pilot, "My model [é]")
            assert await pilot.click("#import_gguf-copy")
            await wait_for_text(pilot, "Transfer: Copy")
            await pilot.press("ctrl+p", "escape")
            await wait_for_text(pilot, "Transfer: Copy")
            assert name.value == "My model [é]"
            assert not backend.jobs.recent()
            assert first.exists()
            assert second.exists()

            await pilot.press("ctrl+s")
            await wait_for_text(pilot, "Queued")
            (job,) = backend.jobs.recent()
            assert dict(job.review.facts)["model"] == "My model [é]"
            assert tuple(
                dict(step.inputs)["source"] for step in job.review.steps if step.kind == TRANSFER
            ) == tuple(map(str, (first, second)))

    asyncio.run(exercise())


@pytest.mark.parametrize("size", PRINCIPAL)
def test_import_gguf_disables_confirmation_when_the_paths_no_longer_match_review(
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
            field = ui.screen.query_one(Input)
            field.value = str(path)
            await wait_for_text(pilot, "Review import")

            field.value = shlex.join([str(path), str(missing)])
            await pilot.press("enter")
            await pilot.click("#import_gguf-approve")
            await wait_for_text(pilot, "Model source missing")

            assert not backend.jobs.recent()
            assert "Review import" not in rendered(ui)
            assert path.exists()
            assert field.has_focus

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
            assert screen.query_one("#import_gguf-move", ActionButton).disabled

            await pilot.press("tab")
            assert choice.has_focus
            await pilot.press("enter")
            assert "a[bold].gguf" in rendered(ui)
            await pilot.press("end", "enter")
            await wait_for_text(pilot, "Review import")
            assert "Second choice" in rendered(ui)
            name = screen.query_one("#import-model-name", Input)
            name.value = "Production Beta"
            await wait_for_text(pilot, "Model: Production Beta")
            await pilot.press("ctrl+p")
            assert ui.screen.id == "help"
            await pilot.press("escape")
            await pilot.resize_terminal(79, 24)
            assert ui.screen.id == "guard"
            await pilot.press("enter")
            await pilot.resize_terminal(*size)
            await wait_for_text(pilot, "Review import")

            assert ui.screen is screen
            assert field.value == str(source)
            assert choice.has_focus
            assert "Source: b.gguf" in rendered(ui)
            assert name.value == "Production Beta"
            assert "Model: Production Beta" in rendered(ui)
            assert not backend.jobs.recent()
            assert await pilot.click("#import_gguf-copy")
            await wait_for_text(pilot, "Transfer: Copy")
            assert not backend.jobs.recent()
            assert await pilot.click("#import_gguf-approve")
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
            async with asyncio.timeout(5):
                while not any(
                    text in rendered(ui)
                    for text in ("Review import", "Selected variant is no longer available")
                ):
                    await pilot.pause(0.05)
            await pilot.press("ctrl+s")
            await pilot.click("#import_gguf-approve")
            await settle(pilot)

            replacement = alpha if refresh == "help" else beta
            assert not backend.jobs.recent()
            assert replacement.exists()
            assert "Selected variant is no longer available" in rendered(ui)
            assert name.value == ""
            await pilot.click(choice)
            assert choice.query_one(OptionList).has_focus
            await pilot.press("end", "enter")
            await wait_for_text(pilot, f"Source: {replacement.name}")
            assert "Production Beta" not in rendered(ui)
            assert not backend.jobs.recent()
            assert await pilot.click("#import_gguf-approve")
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
            assert await pilot.click("#import_gguf-approve")
            await wait_for_text(pilot, "Queued")
            (job,) = backend.jobs.recent()
            assert dict(job.review.facts)["model"] != "Production Beta"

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
            await wait_for_text(pilot, "Review import")

            field.value = str(second)
            screen.dispatch(next(action for action in ACTIONS if action.id == "import_gguf.help"))
            await wait_for_text(pilot, "Help")
            assert ui.screen.id == "help"
            await pilot.press("escape")
            await wait_for_text(pilot, "Review import")

            assert ui.screen is screen
            assert second.name in rendered(ui)
            assert first.name not in rendered(ui)
            assert not backend.jobs.recent()
            assert first.exists()
            assert second.exists()

    asyncio.run(exercise())


@pytest.mark.parametrize("size", PRINCIPAL)
def test_import_gguf_refuses_approval_when_a_reviewed_explicit_shard_changes(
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
            await wait_for_text(pilot, "Review import")
            text = rendered(ui)
            assert "2 shards" in text
            assert first.name in text
            screen.set_focus(screen.viewport)
            await pilot.press("end")
            await wait_for_text(pilot, second.name)
            second.write_bytes(gguf("not a shard"))

            assert await pilot.click("#import_gguf-approve")
            await wait_for_text(pilot, "Not admitted")

            assert ui.screen is screen
            assert not backend.jobs.recent()
            assert first.exists()
            assert second.exists()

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
            await wait_for_text(pilot, "Review import")
            assert await pilot.click("#import_gguf-approve")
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

            assert job.id in rendered(ui)
            assert f"Store: {job.review.store}" in rendered(ui)
            assert f"Submission: {submissions[0]}" in rendered(ui)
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
            await wait_for_text(pilot, "Review import")
            screen.display_name.value = "Draft edited name"
            await pilot.press("enter")
            await wait_for_text(pilot, "Approve import")
            await pilot.press("ctrl+s")
            await wait_for_text(pilot, "Submission unknown")
            (attempt,) = recovery.entries(store)
            if scenario == "refresh":
                assert await pilot.click("#import_gguf-check")
                await wait_for_text(pilot, "Review import")
                assert await pilot.click("#import_gguf-copy")
                await wait_for_text(pilot, "Import review changed")

            backend.job_recovery().abandon_absent(attempt)
            if scenario == "refresh":
                await pilot.press("r")
            elif scenario == "replacement":
                replacement = replace(attempt, submission_id="another-client")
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
                assert screen.display_name.disabled
            else:
                assert await pilot.click("#import_gguf-check")
            if scenario != "replacement":
                await wait_for_text(pilot, "Review import")

            assert screen.path.value == str(path)
            assert screen.display_name.value == "Draft edited name"
            assert submissions == [attempt.submission_id]
            assert not backend.jobs.recent()

    asyncio.run(exercise())


@pytest.mark.parametrize(("overlay", "shortcut"), [("help", "ctrl+p"), ("more", "ctrl+o")])
def test_import_gguf_does_not_approve_move_from_an_overlay(
    tmp_path: Path, overlay: str, shortcut: str
) -> None:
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
            await wait_for_text(pilot, "Review import")

            await pilot.press(shortcut)
            assert ui.screen.id == overlay
            options = ui.screen.query_one(OptionList)
            if overlay == "help":
                options.highlighted = options.get_option_index("import_gguf.approve")
                assert "Approve import" in rendered(ui)
                await pilot.press("enter")
                assert ui.screen.id == "help"
                await pilot.press("escape")
            else:
                assert "Approve import" not in rendered(ui)
                await pilot.press("ctrl+s", "escape")
            await settle(pilot)

            assert ui.screen is screen
            assert not backend.jobs.recent()
            await wait_for_text(pilot, "Review import")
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
            await wait_for_text(pilot, "Review import")
            assert await pilot.click("#import_gguf-approve")
            await wait_for_text(pilot, "Submitting")
            await pilot.press("ctrl+s", "ctrl+s", "enter")

            try:
                await pilot.press("escape")
                await wait_for_text(pilot, "Import Model")
                await pilot.press("alt+i")
                assert ui.screen is not original
                assert ui.screen.query_one(Input).disabled
                assert ui.screen.query_one("#import_gguf-move", ActionButton).disabled
            finally:
                proceed.set()
            await wait_for_text(pilot, "Queued")

            (job,) = backend.jobs.recent()
            assert job.id in rendered(ui)
            assert len(submissions) == 1

    asyncio.run(exercise())


def test_quit_refuses_exit_while_import_admission_is_in_flight(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    backend, ui = setup_import(tmp_path)
    path = tmp_path / "tiny.gguf"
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
            await wait_for_text(pilot, "Review import")
            try:
                assert await pilot.click("#import_gguf-approve")
                assert await asyncio.to_thread(started.wait, 2)

                await pilot.press("ctrl+q")
                await wait_for_text(pilot, "Close the launcher?")
                assert "submission is in progress" in rendered(ui)
                assert not ui.screen.query_one("#quit-confirm").display
                assert not backend.jobs.recent()
                await pilot.press("escape")
            finally:
                release.set()

            await wait_for_text(pilot, "Queued")
            (job,) = backend.jobs.recent()
            assert job.id in rendered(ui)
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
            await wait_for_text(pilot, "Review import")
            assert await pilot.click("#import_gguf-copy")
            await wait_for_text(pilot, "Transfer: Copy")
            assert await pilot.click("#import_gguf-approve")
            await wait_for_text(pilot, "Queued")
            (job,) = backend.jobs.recent()

            if not from_detail:
                await pilot.press("ctrl+p")
                assert ui.screen.id == "help"
            operations = backend.operations(job_id=job.id)
            finished = await asyncio.to_thread(operations.run, job.id, job.revision)
            assert finished.state == JobState.SUCCEEDED
            if from_detail:
                await wait_for_text(pilot, "Succeeded")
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
            await wait_for_text(pilot, "Review import")
            assert await pilot.click("#import_gguf-copy")
            await wait_for_text(pilot, "Transfer: Copy")
            assert await pilot.click("#import_gguf-approve")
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
            await wait_for_text(pilot, "Review import")
            assert await pilot.click("#import_gguf-copy")
            await wait_for_text(pilot, "Transfer: Copy")
            assert await pilot.click("#import_gguf-approve")
            await wait_for_text(pilot, "Queued")

            (fresh,) = backend.jobs.recent()
            assert fresh.id != original.id
            assert fresh.review.digest == original.review.digest
            assert path.is_file()

    asyncio.run(exercise())
