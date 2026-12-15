import asyncio
from dataclasses import asdict, replace
from pathlib import Path

import pytest
from textual.widgets import Input

from llm_recipes.application.catalog import Kind
from llm_recipes.application.contracts import JobState, Workspace
from llm_recipes.bootstrap import launcher
from llm_recipes.domain.contracts import Problem, Step, canonical
from llm_recipes.tui.app import LauncherApp
from llm_recipes.tui.navigation.dialogs import Dialog
from llm_recipes.tui.reviews.view import ReviewScreen
from llm_recipes.tui.workspaces.models import Artifacts, Discover
from tests.models.test_downloads import Transfer
from tests.models.test_publication import source_for
from tests.tui.instances.test_managed import settle
from tests.tui.models.test_discover import discovery
from tests.tui.shell.test_shell import rendered


def test_acquire_reuses_verified_files_without_adoption_or_network_offline(tmp_path: Path) -> None:
    transfer = Transfer()
    source, pin = source_for(tmp_path, transfer)
    backend = launcher(None, True, authority=tmp_path / "authority", fetch=transfer)
    models = backend.materials(backend.store.initialize()).models
    directory = backend.store.roots.data / "blobs"
    directory.mkdir(mode=0o700)
    existing = directory / pin.sha256
    existing.write_bytes(transfer.body)
    existing.chmod(0o600)
    ui = LauncherApp(backend, operations=backend.operations(spawn=lambda *_: None))

    async def exercise() -> None:
        async with ui.run_test(size=(120, 30)) as pilot:
            await settle(pilot)
            dialog = discovery(backend, models, ui, remote=True)
            await ui.push_screen(dialog)
            dialog.query_one(Input).value = str(source)
            await pilot.press("enter")
            await settle(pilot)
            await pilot.press("ctrl+d")
            await settle(pilot)
            review = ui.screen
            assert isinstance(review, ReviewScreen)
            assert review.submission
            assert review.guard
            plan = review.submission.review
            assert [step.kind for step in plan.steps] == ["register-cache"]
            assert "Reuse preserves ownership" in rendered(ui)
            assert pin.url in str(review.body.content)
            changed = replace(pin, url="https://example.invalid/other")
            transfer_step = Step(
                "download", pin.sha256, (("file", canonical(asdict(changed))),), size=pin.size
            )
            with pytest.raises(Problem, match="Transfer changed"):
                review.guard(replace(plan, steps=(transfer_step, *plan.steps)))
            assert await pilot.click("#review-download")
            await settle(pilot)
            (job,) = backend.jobs.recent()
            assert backend.run_worker(job.id, 1).state == JobState.SUCCEEDED
            assert not transfer.offsets
            assert models.catalog.list(Kind.ARTIFACT)[0].ownership is None
            await pilot.press("escape", "escape")
            await settle(pilot)

            snapshot = backend.observe(Workspace.MODELS)
            (row,) = snapshot.rows
            assert ui.commands
            details = Artifacts(
                ui.reads,
                ui.commands,
                models,
                snapshot,
                row,
                lambda key: Dialog("details", text=key),
            )
            await ui.push_screen(details)
            await settle(pilot)
            assert "external" in str(details.body.content)
            assert pin.url in str(details.body.content)
            existing.write_bytes(b"corrupt")
            await pilot.press("f")
            await settle(pilot)
            assert "Verification failed" in rendered(ui)
            await pilot.press("e")
            await settle(pilot)
            assert isinstance(ui.screen, Discover)
            assert "public HTTPS" in rendered(ui)
            assert ui.screen.query_one(Input).value == str(source)
            assert not transfer.offsets
            assert existing.read_bytes() == b"corrupt"

    asyncio.run(exercise())
