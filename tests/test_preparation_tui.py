import asyncio
import threading
from collections.abc import Callable
from pathlib import Path

import preparation_tui
import pytest
from launcher import discover_recipes
from preparation_jobs import JobRecord, capture_selection
from preparation_runner import StageCancelled
from preparation_tui import PreparationScreen
from recipe_preparation import PreparationStep, RecipePreparationPlan
from textual.app import App
from textual.widgets import Button, Static


def test_preparation_screen_waits_for_approval_and_cancellation(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    root = Path(__file__).resolve().parents[1]
    recipe = discover_recipes(root / "recipes")["comfyui"]
    models = tmp_path / "models"
    selection = capture_selection(
        recipe,
        models,
        scripts=root / "scripts",
        inputs=(recipe.directory / "config/models.lock.json",),
    )
    reviewed = "models/source-id/smoke.safetensors"
    step = PreparationStep("assets", files=(reviewed,))
    plan = RecipePreparationPlan(recipe, selection, None, None, (step,), ())
    submitted = threading.Event()
    cancelled = threading.Event()
    directory = tmp_path / "job"

    def execute(
        selected: RecipePreparationPlan,
        *,
        started: Callable[[Path], None],
        progress: Callable[[str], None],
    ) -> tuple[JobRecord | None, str]:
        assert selected == plan
        submitted.set()
        started(directory)
        progress("Stage log output")
        assert cancelled.wait(5), "The active job was not cancelled"
        raise StageCancelled("Cancellation confirmed")

    monkeypatch.setattr(preparation_tui, "plan_recipe_preparation", lambda *a, **k: plan)
    monkeypatch.setattr(preparation_tui, "prepare_recipe", execute)
    monkeypatch.setattr(preparation_tui, "request_cancel", lambda _: cancelled.set())

    class ScreenApp(App[None]):
        def on_mount(self) -> None:
            self.push_screen(PreparationScreen(recipe, models))

    async def scenario() -> None:
        app = ScreenApp()
        async with app.run_test(size=(100, 32)) as pilot:
            assert app.screen.query_one("#prep-confirm", Button).disabled
            await pilot.click("#prep-preview")
            await asyncio.wait_for(app.workers.wait_for_complete(), 5)
            assert not submitted.is_set()
            assert reviewed in str(app.screen.query_one("#prep-plan", Static).content)
            assert not app.screen.query_one("#prep-confirm", Button).disabled

            await pilot.click("#prep-confirm")
            async with asyncio.timeout(5):
                while app.screen.query_one("#prep-cancel", Button).disabled:
                    await asyncio.sleep(0.01)
            await pilot.press("escape")
            assert isinstance(app.screen, PreparationScreen)
            await pilot.click("#prep-cancel")
            await asyncio.wait_for(app.workers.wait_for_complete(), 5)
            status = app.screen.query_one("#prep-status", Static)
            assert "Cancellation confirmed" in str(status.content)

    asyncio.run(scenario())


def test_jobs_screen_keeps_mutation_active_when_observation_finishes(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from preparation_jobs import create_job
    from preparation_tui import PreparationJobsScreen
    from textual.widgets import Select

    root = Path(__file__).resolve().parents[1]
    recipe = discover_recipes(root / "recipes")["comfyui"]
    selection = capture_selection(
        recipe,
        tmp_path / "models",
        scripts=root / "scripts",
        inputs=(recipe.directory / "config/models.lock.json",),
    )
    prefix = tmp_path / "prefix"
    with create_job(prefix, selection, ("assets",)) as job:
        record = job.record
    show_running = threading.Event()
    show_release = threading.Event()
    recover_running = threading.Event()
    recover_release = threading.Event()

    def read(_directory: Path) -> JobRecord:
        if not recover_running.is_set():
            show_running.set()
            assert show_release.wait(5)
        return record

    def reconcile(_prefix: Path, identifier: str) -> None:
        assert identifier == record.identifier
        recover_running.set()
        assert recover_release.wait(5)

    monkeypatch.setattr(preparation_tui, "runtime_prefix", lambda: prefix)
    monkeypatch.setattr(preparation_tui, "read_job", read)
    monkeypatch.setattr(preparation_tui, "reconcile_job", reconcile)

    class JobsApp(App[None]):
        def on_mount(self) -> None:
            self.push_screen(PreparationJobsScreen())

    async def scenario() -> None:
        app = JobsApp()
        async with app.run_test(size=(100, 32)) as pilot:
            screen = app.screen
            assert isinstance(screen, PreparationJobsScreen)
            try:
                assert await asyncio.to_thread(show_running.wait, 5)
                observation = next(
                    worker for worker in app.workers if worker.group == "job-details"
                )
                await pilot.click("#jobs-recover")
                assert await asyncio.to_thread(recover_running.wait, 5)

                show_release.set()
                await asyncio.wait_for(observation.wait(), 5)
                await pilot.press("escape")

                assert app.screen is screen
                assert isinstance(screen, PreparationJobsScreen)
                assert screen.busy
                assert screen.query_one("#jobs-list", Select).disabled
            finally:
                show_release.set()
                recover_release.set()
                await asyncio.wait_for(app.workers.wait_for_complete(), 5)
            assert not screen.busy
            assert not screen.query_one("#jobs-list", Select).disabled

    asyncio.run(scenario())
