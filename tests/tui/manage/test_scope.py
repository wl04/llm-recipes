import asyncio
from pathlib import Path

import pytest
from textual.widgets import SelectionList, Static

from llm_recipes.application.catalog import Kind, Resource
from llm_recipes.application.contracts import JobState
from llm_recipes.application.removal import request
from llm_recipes.bootstrap import Launcher
from llm_recipes.tui.reviews.view import ReviewScreen
from tests.removal.test_physical import Boundary, application, execute
from tests.tui.manage.test_manage import choose_mode, manage, settle
from tests.tui.shell.test_shell import rendered


def runtimes(tmp_path: Path) -> Launcher:
    backend = application(tmp_path, Boundary())
    backend.profiles().catalog.publish(
        tuple(Resource(key, Kind.RUNTIME, key, "{}") for key in ("alpha", "beta", "gamma"))
    )
    return backend


def test_manage_blocks_entire_selection_when_one_reference_appears_at_approval(
    tmp_path: Path,
) -> None:
    backend = runtimes(tmp_path)
    catalog = backend.profiles().catalog

    async def run() -> None:
        async with manage(backend) as (app, pilot):
            await choose_mode(app, pilot, 1)
            await pilot.press("tab", "space", "down", "space", "ctrl+s")
            await settle(app, pilot)
            assert "Remove selected items" in rendered(app)
            catalog.publish(
                (Resource("reader", Kind.RUNTIME, "reader", "{}", (("uses", "alpha"),)),)
            )

            assert await pilot.click("#review-cleanup")
            await settle(app, pilot)
            assert "View changes" in rendered(app)
            await pilot.press("v")
            summary = str(app.screen.query_one("#review-summary", Static).content)
            assert "alpha: Used by reader" in summary
            assert "Remove selected items" not in rendered(app)
            assert not backend.jobs.recent()
            await pilot.press("escape")
            await settle(app, pilot)
            assert "Protected" in rendered(app)
            assert "used by reader" in rendered(app)
            await pilot.click("#manage-items", offset=(1, 0))
            assert not app.screen.query_one(SelectionList).selected

    asyncio.run(run())


@pytest.mark.parametrize("during_review", [False, True])
def test_manage_refuses_changed_fingerprint_when_target_key_is_reused(
    tmp_path: Path, during_review: bool
) -> None:
    backend = runtimes(tmp_path)
    catalog = backend.profiles().catalog

    async def run() -> None:
        async with manage(backend) as (app, pilot):
            await choose_mode(app, pilot, 1)
            await pilot.press("tab", "space")
            if during_review:
                await pilot.press("ctrl+s")
                await settle(app, pilot)
            execute(backend, request("forget", ("alpha",)), "replace")
            catalog.publish((Resource("alpha", Kind.RUNTIME, "replacement", "{}"),))

            if during_review:
                assert await pilot.click("#review-cleanup")
            else:
                await pilot.press("ctrl+s")
            await settle(app, pilot)
            assert "Approval unavailable" in rendered(app)
            assert "Remove selected items" not in rendered(app)
            assert len(backend.jobs.recent()) == 1

    asyncio.run(run())


def test_manage_reconciles_only_started_item_after_interruption(tmp_path: Path) -> None:
    backend = runtimes(tmp_path)

    async def run() -> None:
        async with manage(backend) as (app, pilot):
            await choose_mode(app, pilot, 1)
            await pilot.press("tab", "down", "space", "up", "space", "ctrl+s")
            await settle(app, pilot)
            assert await pilot.click("#review-cleanup")
            await settle(app, pilot)
            assert isinstance(app.screen, ReviewScreen)
            assert app.screen.receipt
            key = app.screen.receipt.job_id
            job = backend.jobs.inspect_job(key)
            assert [step.target for step in job.review.steps] == ["alpha", "beta"]
            assert backend.jobs.claim(key, job.revision, "worker", job.review.digest)
            assert backend.jobs.begin(key, "worker", 0)

            await pilot.press("j")
            await settle(app, pilot)
            assert app.screen.id == "job"
            await pilot.press("e")
            assert await pilot.click("#reconcile-confirm")
            await settle(app, pilot)
            reconciled = backend.jobs.inspect_job(key)
            assert reconciled.state == JobState.BLOCKED
            assert [step.state for step in reconciled.progress] == ["succeeded", "unstarted"]
            await pilot.press("escape", "escape")
            await settle(app, pilot)
            assert app.screen.id == "manage"
            assert "0 selected" in rendered(app)
            assert "alpha" not in rendered(app)
            assert "beta" in rendered(app)

    asyncio.run(run())
    assert {row.key for row in backend.cleanup().list("forget")} == {"beta", "gamma"}
