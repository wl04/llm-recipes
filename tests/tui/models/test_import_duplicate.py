import asyncio
from pathlib import Path

import pytest
from textual.widgets import Input

from llm_recipes.application.contracts import JobState, Receipt, Workspace
from llm_recipes.application.models.importing import import_request
from tests.models.fixtures import gguf
from tests.tui.instances.test_managed import settle
from tests.tui.models.test_import_gguf import setup_import, wait_for_text
from tests.tui.navigation import select_workspace
from tests.tui.shell.test_shell import PRINCIPAL, rendered


@pytest.mark.parametrize(
    ("dismiss", "competing"), [("enter", False), ("escape", False), ("escape", True)]
)
def test_import_returns_to_path_without_methods_when_source_is_already_imported(
    tmp_path: Path, dismiss: str, competing: bool
) -> None:
    backend, ui = setup_import(tmp_path)
    source = tmp_path / "local.gguf"
    source.write_bytes(gguf("tiny"))
    operations = backend.operations(spawn=lambda *_: None)
    review = operations.preview(
        import_request((source,), "copy", name="Saved model"), backend.observe(Workspace.MODELS)
    )

    async def exercise() -> None:
        async with ui.run_test(size=PRINCIPAL[0]) as pilot:
            await select_workspace(pilot, ui, Workspace.MODELS)
            await pilot.press("alt+i")
            await settle(pilot)
            pane = ui.screen
            field = pane.query_one("#import-gguf-paths", Input)
            if competing:
                field.value = str(source)
                await pilot.press("enter")
                await wait_for_text(pilot, "Enter Copy model")

            receipt = operations.approve(review, "original")
            assert isinstance(receipt, Receipt)
            job = backend.run_worker(receipt.job_id, 1)
            assert job.state == JobState.SUCCEEDED

            if not competing:
                field.value = str(source)
            await pilot.press("enter")

            await wait_for_text(pilot, "Saved model is already in Models.")
            assert ui.screen is not pane
            assert not pane.query_one(".method-comparison").display
            await pilot.press(dismiss)
            await settle(pilot)
            assert ui.screen is pane
            assert pane.focused is field
            assert field.value == str(source)
            assert "Transfer methods" not in rendered(ui)
            assert backend.jobs.recent() == (job,)
            assert source.read_bytes() == gguf("tiny")

    asyncio.run(exercise())


def test_import_reports_conflict_without_duplicate_claim_when_destination_is_occupied(
    tmp_path: Path,
) -> None:
    backend, ui = setup_import(tmp_path)
    source = tmp_path / "local.gguf"
    source.write_bytes(gguf("tiny"))
    review = backend.operations(spawn=lambda *_: None).preview(
        import_request((source,), "copy"), backend.observe(Workspace.MODELS)
    )
    directory = Path(str(dict(review.facts)["destination"]))
    directory.parent.mkdir(mode=0o700, exist_ok=True)
    directory.mkdir()
    other = directory / "other"
    other.write_bytes(b"unrelated")

    async def exercise() -> None:
        async with ui.run_test(size=PRINCIPAL[0]) as pilot:
            await select_workspace(pilot, ui, Workspace.MODELS)
            await pilot.press("alt+i")
            await settle(pilot)
            pane = ui.screen
            pane.query_one("#import-gguf-paths", Input).value = str(source)
            await pilot.press("enter")

            await wait_for_text(pilot, "Import destination already exists")
            assert ui.screen is pane
            assert "Transfer methods" not in rendered(ui)
            assert "already in Models" not in rendered(ui)
            assert not backend.jobs.recent()
            assert other.read_bytes() == b"unrelated"

    asyncio.run(exercise())
