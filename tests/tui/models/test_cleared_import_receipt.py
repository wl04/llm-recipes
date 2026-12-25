import asyncio
from dataclasses import replace
from pathlib import Path

import pytest
from textual.widgets import Input

from llm_recipes.application.contracts import JobState, Receipt, Workspace
from llm_recipes.application.jobs.operations import Controls
from llm_recipes.tui.workspaces.models.import_model import ImportModel
from tests.models.fixtures import gguf
from tests.tui.models.test_import_gguf import open_review, setup_import, use_action, wait_for_text
from tests.tui.navigation import select_workspace
from tests.tui.shell.test_shell import PRINCIPAL, rendered
from tests.tui.waits import wait_until


@pytest.mark.parametrize("receipt_replaced", [False, True])
def test_inspect_models_restores_the_original_importer_after_cleared_history(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, receipt_replaced: bool
) -> None:
    backend, app = setup_import(tmp_path)
    source = tmp_path / "original.gguf"
    source.write_bytes(gguf("original"))

    async def journey() -> None:
        async with app.run_test(size=PRINCIPAL[0]) as pilot:
            await select_workspace(pilot, app, Workspace.MODELS)
            await wait_until(pilot, lambda: not app.table.loading, "Models inventory")
            await pilot.press("alt+i")
            importer = app.screen
            assert isinstance(importer, ImportModel)
            path = importer.query_one("#import-gguf-paths", Input)
            path.value = str(source)
            await wait_for_text(pilot, "Choose a transfer mode")
            await open_review(pilot, "copy")
            await use_action(pilot, "approve_copy")
            await wait_for_text(pilot, "Queued")
            (job,) = backend.jobs.recent()
            finished = await asyncio.to_thread(
                backend.operations(job_id=job.id).run, job.id, job.revision
            )
            assert finished.state == JobState.SUCCEEDED
            await wait_for_text(pilot, "Succeeded")
            backend.jobs.clear(finished.id, finished.revision)
            await pilot.press("r")
            await wait_for_text(pilot, "History cleared")
            receipt, focus = importer.receipt, app.focused
            assert receipt is not None
            assert receipt.history_cleared

            await pilot.press("alt+v")
            await wait_for_text(pilot, "Read-only inventory")
            await pilot.press("enter")
            await wait_for_text(pilot, "A matching name is not proof")
            assert app.screen.id == "artifacts"
            await pilot.press("escape")
            assert app.screen.id == "receipt_models"
            if receipt_replaced:

                def changed(_controls: Controls, _key: str) -> Receipt:
                    return replace(receipt, job_id="replacement-job")

                monkeypatch.setattr(Controls, "inspect_submission", changed)
            await pilot.press("escape")

            await wait_for_text(
                pilot, "Receipt unavailable" if receipt_replaced else "History cleared"
            )
            assert importer.receipt == receipt
            assert app.screen is importer
            assert path.value == str(source)
            assert path.disabled
            text = rendered(app)
            assert receipt.job_id in text
            assert "replacement-job" not in text
            assert "Use this model" not in text
            if receipt_replaced:
                assert "Inspect Models" not in text
            else:
                assert app.focused is focus
            assert not backend.jobs.recent()

    asyncio.run(journey())
