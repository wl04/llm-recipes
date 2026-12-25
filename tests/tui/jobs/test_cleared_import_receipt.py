import asyncio
from pathlib import Path

import pytest
from textual.widgets import Input

from llm_recipes.application.catalog import Kind
from llm_recipes.application.contracts import JobState, Workspace
from llm_recipes.application.jobs.recovery import Attempt
from llm_recipes.application.models.importing import IMPORT, import_request
from llm_recipes.bootstrap import Launcher, launcher
from llm_recipes.tui.app import LauncherApp
from tests.models.fixtures import gguf
from tests.models.import_fixture import queue_import
from tests.tui.models.test_import_gguf import wait_for_text
from tests.tui.navigation import select_workspace
from tests.tui.shell.test_shell import PRINCIPAL, rendered
from tests.tui.waits import wait_until


def _app(backend: Launcher) -> LauncherApp:
    return LauncherApp(
        backend,
        operations=backend.operations(spawn=lambda *_: None),
        recovery=backend.job_recovery(),
        profiles=backend.editor(),
        runtimes=backend.runtimes(),
    )


@pytest.mark.parametrize(
    ("size", "pointer", "renamed"),
    [(PRINCIPAL[0], False, False), (PRINCIPAL[1], True, False), (PRINCIPAL[0], False, True)],
)
def test_cleared_import_restores_exact_receipt_from_models_inspection(
    tmp_path: Path, size: tuple[int, int], pointer: bool, renamed: bool
) -> None:
    authority = tmp_path / "authority"
    backend = launcher(None, True, authority=authority)
    store = backend.store.initialize()
    original = tmp_path / "original.gguf"
    original.write_bytes(gguf("original"))
    operations = backend.operations(spawn=lambda *_: None)
    review = operations.preview(
        import_request((original,), "symlink", name="Atlas Desk"), backend.observe(Workspace.MODELS)
    )
    attempt = Attempt.from_review((store, IMPORT, "fixture"), review, "original-import")
    backend.job_recovery().send(attempt, review, backend.jobs.admit)
    admitted = backend.jobs.inspect_submission(attempt.submission_id)
    assert admitted is not None
    cancelled = backend.jobs.cancel(admitted.job_id, 1)
    backend.jobs.clear(cancelled.id, cancelled.revision)
    receipt = backend.jobs.inspect_submission(attempt.submission_id)
    assert receipt is not None
    assert receipt.history_cleared
    existing = tmp_path / "different.gguf"
    existing.write_bytes(gguf("different"))
    other = queue_import(backend, existing, "different-import", name="Atlas Desk")
    finished = backend.operations(job_id=other.job_id).run(other.job_id, 1)
    assert finished.state == JobState.SUCCEEDED
    catalog = backend.editor().materials.models.catalog
    variants = tuple(catalog.list(Kind.VARIANT))
    assert len(variants) == 1

    async def journey() -> None:
        app = _app(launcher(None, True, authority=authority))
        async with app.run_test(size=size) as pilot:
            await select_workspace(pilot, app, Workspace.JOBS)
            await wait_until(pilot, lambda: not app.table.loading, "recent Jobs")
            await pilot.press("ctrl+a")
            await wait_until(pilot, lambda: bool(app.table.selected), "the unanswered attempt")
            browser = app.browsing_jobs
            assert browser is not None
            browser.table.focus()
            await pilot.press("ctrl+k")
            await wait_for_text(pilot, "History cleared")
            assert "accepted, not necessarily completed" in " ".join(rendered(app).split())
            query, target = browser.query, browser.table.target
            if pointer:
                assert await pilot.click("#shell-job_inspect_models")
            else:
                await pilot.press("alt+v")
            await wait_for_text(pilot, "Unconfirmed")
            assert "Atlas Desk" in rendered(app)
            assert "Import model" not in rendered(app)
            assert "Rename" not in rendered(app)
            inventory = app.screen
            if renamed:
                (model,) = catalog.list(Kind.MODEL)
                backend.editor().materials.models.rename(
                    model.id, "Current model name", expected=model.fingerprint
                )
            if pointer:
                assert await pilot.click("#receipt_models-inspect")
            else:
                await pilot.press("enter")
            await wait_for_text(pilot, "Model variants and files")
            if renamed:
                await wait_for_text(pilot, "Model changed")
                assert "different.gguf" not in rendered(app)
            else:
                await wait_for_text(pilot, "different.gguf")
                assert "Unconfirmed" in rendered(app)
                assert "New profile" not in rendered(app)
                assert "Review repair" not in rendered(app)
                await pilot.press("n", "e", "alt+i", "j")
                assert app.screen.id == "artifacts"
            if pointer:
                assert await pilot.click("#artifacts-back")
            else:
                await pilot.press("escape")
            assert app.screen is inventory
            assert "Unconfirmed" in rendered(app)
            if pointer:
                assert await pilot.click("#receipt_models-back")
            else:
                await pilot.press("escape")
            await wait_for_text(pilot, "History cleared")
            assert app.browsing_jobs is browser
            assert (browser.query, browser.table.target) == (query, target)
            result = browser.result
            assert result is not None
            assert result.receipt == receipt
            assert app.focused is (
                app.screen.query_one("#shell-job_inspect_models") if pointer else browser.table
            )
            assert receipt.job_id in rendered(app)
            assert "Open job" not in rendered(app)
            assert backend.jobs.recent() == (finished,)
            assert backend.jobs.inspect_submission(attempt.submission_id) == receipt
            assert backend.job_recovery().entries(store) == (attempt,)
            assert tuple(catalog.list(Kind.VARIANT)) == variants
            assert not catalog.list(Kind.PROFILE)

    asyncio.run(journey())


def test_cleared_import_offers_no_model_handoff_from_untyped_cli_key(tmp_path: Path) -> None:
    backend = launcher(None, True, authority=tmp_path / "authority")
    backend.store.initialize()
    source = tmp_path / "untyped.gguf"
    source.write_bytes(gguf("untyped"))
    receipt = queue_import(backend, source, "models.import-cli")
    cancelled = backend.jobs.cancel(receipt.job_id, 1)
    backend.jobs.clear(cancelled.id, cancelled.revision)

    async def journey() -> None:
        app = _app(backend)
        async with app.run_test(size=PRINCIPAL[0]) as pilot:
            await select_workspace(pilot, app, Workspace.JOBS)
            await wait_until(pilot, lambda: not app.table.loading, "recent Jobs")
            await pilot.press("ctrl+l")
            app.screen.query_one("#job-search", Input).value = receipt.submission_id
            await pilot.press("enter")
            await wait_for_text(pilot, "History cleared")
            assert receipt.job_id in rendered(app)
            assert "Inspect Models" not in rendered(app)
            await pilot.press("alt+v")
            assert app.screen.id == "_default"

    asyncio.run(journey())
