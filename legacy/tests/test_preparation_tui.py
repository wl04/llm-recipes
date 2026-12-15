import asyncio
import threading
from collections.abc import Callable
from contextlib import nullcontext
from dataclasses import replace
from pathlib import Path

import preparation_tui
import pytest
from launcher import Recipe, discover_recipes
from preparation_jobs import JobRecord, capture_selection
from preparation_runner import StageCancelled
from preparation_tui import PreparationScreen
from recipe_preparation import PreparationStep, RecipePreparationPlan
from textual.app import App
from textual.widgets import Button, Input, Select, Static, Switch


def test_prepare_waits_for_approval_and_stays_open_while_cancelling_comfyui_job(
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
        prefix: Path | None,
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
            assert app.screen.query_one("#prep-cancel", Button).disabled
            await pilot.click("#prep-preview")
            await asyncio.wait_for(app.workers.wait_for_complete(), 5)
            assert not submitted.is_set()
            assert reviewed in str(app.screen.query_one("#prep-plan", Static).content)
            assert not app.screen.query_one("#prep-confirm", Button).disabled

            await pilot.click("#prep-confirm")
            async with asyncio.timeout(5):
                while app.screen.query_one("#prep-cancel", Button).disabled:
                    await asyncio.sleep(0.01)
            for selector in ("#prep-root", "#prep-asset", "#prep-preview", "#prep-auth"):
                assert app.screen.query_one(selector).disabled
            await pilot.click("#prep-close")
            await pilot.press("escape")
            assert isinstance(app.screen, PreparationScreen)
            await pilot.click("#prep-cancel")
            await asyncio.wait_for(app.workers.wait_for_complete(), 5)
            status = app.screen.query_one("#prep-status", Static)
            assert "Cancellation confirmed" in str(status.content)

    asyncio.run(scenario())


def test_prepare_finishes_without_screen_when_progress_is_hidden_before_its_id_exists(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    recipe = discover_recipes(Path(__file__).resolve().parents[1] / "recipes")["comfyui"]
    plan = _plan(recipe, tmp_path)
    preparing = threading.Event()
    finish = threading.Event()
    completed = threading.Event()

    def execute(
        selected: RecipePreparationPlan,
        *,
        started: Callable[[Path], None],
        progress: Callable[[str], None],
        prefix: Path | None,
    ) -> tuple[None, str]:
        assert selected == plan
        preparing.set()
        assert finish.wait(5)
        started(tmp_path / "job")
        progress("Stage log output")
        completed.set()
        return None, "ready"

    monkeypatch.setattr(preparation_tui, "plan_recipe_preparation", lambda *_a, **_k: plan)
    monkeypatch.setattr(preparation_tui, "prepare_recipe", execute)

    async def scenario() -> None:
        app: App[None] = App()
        async with app.run_test(size=(60, 20)) as pilot:
            screen = PreparationScreen(recipe, tmp_path)
            await app.push_screen(screen)
            await pilot.pause()
            assert await pilot.click("#prep-preview")
            await asyncio.wait_for(app.workers.wait_for_complete(), 5)

            try:
                assert await pilot.click("#prep-confirm")
                assert await asyncio.to_thread(preparing.wait, 5)
                assert await pilot.click("#prep-hide")
                assert app.screen is app.screen_stack[0]
                assert not completed.is_set()
            finally:
                finish.set()
            await asyncio.wait_for(app.workers.wait_for_complete(), 5)
            assert completed.is_set()
            assert app.screen is app.screen_stack[0]

    asyncio.run(scenario())


def _plan(recipe: Recipe, models: Path, *, asset: str | None = None) -> RecipePreparationPlan:
    selection = capture_selection(
        recipe,
        models.resolve(),
        scripts=Path(__file__).resolve().parents[1] / "scripts",
        inputs=(recipe.directory / "config/launch.json",),
        assets=(asset,) if asset else (),
    )
    return RecipePreparationPlan(recipe, selection, None, None, (PreparationStep("build"),), ())


def _app_with_prepare(recipe: Recipe, models: Path) -> App[None]:
    class ScreenApp(App[None]):
        def on_mount(self) -> None:
            self.push_screen(PreparationScreen(recipe, models))

    return ScreenApp()


@pytest.mark.parametrize(("adapter", "vision"), [("strata", "cpu"), ("tabbyapi", "on")])
def test_prepare_previews_exact_features_and_invalidates_approval_when_inputs_change(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, adapter: str, vision: str
) -> None:
    recipes = discover_recipes(Path(__file__).resolve().parents[1] / "recipes")
    recipe = next(recipe for recipe in recipes.values() if recipe.adapter == adapter)
    models = tmp_path / "models"
    alternate_root = tmp_path / "alternate"
    alternate_root.mkdir()
    alias = tmp_path / "alias"
    alias.symlink_to(alternate_root, target_is_directory=True)
    requested: list[tuple[str | None, str | None, int | None]] = []
    prepared: list[RecipePreparationPlan] = []

    def preview(
        recipe: Recipe,
        models: Path,
        *,
        draft: str | None = None,
        vision: str | None = None,
        context: int | None = None,
        asset: str | None = None,
    ) -> RecipePreparationPlan:
        requested.append((draft, vision, context))
        return _plan(
            replace(recipe, draft=draft or recipe.draft, vision=vision or recipe.vision),
            models,
            asset=asset,
        )

    def prepare(plan: RecipePreparationPlan, **_callbacks: object) -> tuple[None, str]:
        prepared.append(plan)
        return None, "ready"

    monkeypatch.setattr(preparation_tui, "plan_recipe_preparation", preview)
    monkeypatch.setattr(preparation_tui, "prepare_recipe", prepare)

    async def scenario() -> None:
        app = _app_with_prepare(recipe, models)
        async with app.run_test(size=(100, 32)) as pilot:
            screen = app.screen
            draft_field = screen.query_one("#prep-draft", Switch)
            vision_field = screen.query_one("#prep-vision", Select)
            root_field = screen.query_one("#prep-root", Input)
            confirm = screen.query_one("#prep-confirm", Button)
            details = screen.query_one("#prep-plan", Static)
            screen.query_one("#prep-preview", Button).active_effect_duration = 0
            assert draft_field.value is True
            assert vision_field.value == vision
            assert not screen.query("#prep-asset")

            for input_name in ("draft", "vision", "root"):
                await pilot.click("#prep-preview")
                await asyncio.wait_for(app.workers.wait_for_complete(), 5)
                assert not confirm.disabled
                if input_name == "draft":
                    draft_field.value = False
                elif input_name == "vision":
                    vision_field.value = "off"
                else:
                    root_field.value = str(alias)
                await pilot.pause()
                assert confirm.disabled
                assert "Preview" in str(details.content)
                assert recipe.runtime not in str(details.content)
                await pilot.click("#prep-confirm")
                assert not prepared

            await pilot.click("#prep-preview")
            await asyncio.wait_for(app.workers.wait_for_complete(), 5)
            assert f"Release: {recipe.runtime}" in str(details.content)
            assert f"Data root: {alternate_root}" in str(details.content)
            assert f"Context: {recipe.context}; draft: off; vision: off" in str(details.content)
            assert not prepared
            await pilot.click("#prep-confirm")
            await asyncio.wait_for(app.workers.wait_for_complete(), 5)
            assert confirm.disabled

    asyncio.run(scenario())
    assert requested == [
        ("on", vision, None),
        ("off", vision, None),
        ("off", "off", None),
        ("off", "off", None),
    ]
    assert len(prepared) == 1
    selected = prepared[0].selection
    assert (selected.models, selected.runtime) == (str(alternate_root), recipe.runtime)
    assert (selected.context, selected.draft, selected.vision) == (recipe.context, "off", "off")


def test_prepare_invalidates_comfyui_preview_when_asset_changes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    recipe = discover_recipes(Path(__file__).resolve().parents[1] / "recipes")["comfyui"]
    requested: list[str | None] = []

    def preview(
        recipe: Recipe, models: Path, *, asset: str | None = None, **options: object
    ) -> RecipePreparationPlan:
        assert not any(options.values())
        requested.append(asset)
        return _plan(recipe, models, asset=asset)

    monkeypatch.setattr(preparation_tui, "plan_recipe_preparation", preview)

    async def scenario() -> None:
        app = _app_with_prepare(recipe, tmp_path)
        async with app.run_test(size=(100, 32)) as pilot:
            screen = app.screen
            asset = screen.query_one("#prep-asset", Select)
            confirm = screen.query_one("#prep-confirm", Button)
            screen.query_one("#prep-preview", Button).active_effect_duration = 0
            assert asset.value == "service"
            assert not screen.query("#prep-draft, #prep-vision")
            await pilot.click("#prep-preview")
            await asyncio.wait_for(app.workers.wait_for_complete(), 5)
            assert not confirm.disabled

            asset.value = "workflow:trellis2"
            await pilot.pause()
            assert confirm.disabled
            assert recipe.runtime not in str(screen.query_one("#prep-plan", Static).content)
            assert requested == [None]

            await pilot.click("#prep-preview")
            await asyncio.wait_for(app.workers.wait_for_complete(), 5)
            assert not confirm.disabled
            details = str(screen.query_one("#prep-plan", Static).content)
            assert f"Release: {recipe.runtime}" in details
            assert f"Data root: {tmp_path}" in details
            assert "draft:" not in details
            assert "vision:" not in details

    asyncio.run(scenario())
    assert requested == [None, "workflow:trellis2"]


def test_prepare_refuses_approval_when_draft_change_notification_is_pending(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    recipes = discover_recipes(Path(__file__).resolve().parents[1] / "recipes")
    recipe = next(recipe for recipe in recipes.values() if recipe.adapter == "strata")
    plan = _plan(recipe, tmp_path)
    prepared: list[RecipePreparationPlan] = []

    def prepare(selected: RecipePreparationPlan, **_callbacks: object) -> tuple[None, str]:
        prepared.append(selected)
        return None, "ready"

    monkeypatch.setattr(preparation_tui, "plan_recipe_preparation", lambda *_a, **_k: plan)
    monkeypatch.setattr(preparation_tui, "prepare_recipe", prepare)

    async def scenario() -> None:
        app = _app_with_prepare(recipe, tmp_path)
        async with app.run_test(size=(100, 32)) as pilot:
            screen = app.screen
            assert isinstance(screen, PreparationScreen)
            confirm = screen.query_one("#prep-confirm", Button)
            draft = screen.query_one("#prep-draft", Switch)
            await pilot.click("#prep-preview")
            await asyncio.wait_for(app.workers.wait_for_complete(), 5)
            assert not confirm.disabled

            draft.value = not draft.value
            assert not confirm.disabled
            screen.on_button_pressed(Button.Pressed(confirm))
            await asyncio.wait_for(app.workers.wait_for_complete(), 5)

            assert not prepared
            assert confirm.disabled
            assert "Inputs changed. Preview again." in str(
                screen.query_one("#prep-status", Static).content
            )

    asyncio.run(scenario())


def test_preview_discards_comfyui_plan_when_asset_changes_during_inspection(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    recipe = discover_recipes(Path(__file__).resolve().parents[1] / "recipes")["comfyui"]
    inspecting = threading.Event()
    release = threading.Event()

    def preview(
        recipe: Recipe, models: Path, *, asset: str | None = None, **_options: object
    ) -> RecipePreparationPlan:
        if asset is None:
            inspecting.set()
            assert release.wait(5), "The preview worker was not released"
        return _plan(recipe, models, asset=asset)

    monkeypatch.setattr(preparation_tui, "plan_recipe_preparation", preview)

    async def scenario() -> None:
        app = _app_with_prepare(recipe, tmp_path)
        async with app.run_test(size=(100, 32)) as pilot:
            screen = app.screen
            asset = screen.query_one("#prep-asset", Select)
            confirm = screen.query_one("#prep-confirm", Button)
            details = screen.query_one("#prep-plan", Static)
            screen.query_one("#prep-preview", Button).active_effect_duration = 0
            try:
                await pilot.click("#prep-preview")
                assert await asyncio.to_thread(inspecting.wait, 5)
                assert asset.disabled
                asset.value = "smoke"
                await pilot.pause()
            finally:
                release.set()
            await asyncio.wait_for(app.workers.wait_for_complete(), 5)

            assert not asset.disabled
            assert confirm.disabled
            assert recipe.runtime not in str(details.content)

            await pilot.click("#prep-preview")
            await asyncio.wait_for(app.workers.wait_for_complete(), 5)
            assert not confirm.disabled
            assert "Assets: smoke" in str(details.content)

    asyncio.run(scenario())


@pytest.mark.parametrize("blocked", [True, False])
def test_prepare_requires_new_preview_and_approval_after_authentication(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, blocked: bool
) -> None:
    recipe = discover_recipes(Path(__file__).resolve().parents[1] / "recipes")["comfyui"]
    plan = _plan(recipe, tmp_path)
    calls: list[str] = []

    def preview(*_args: object, **_options: object) -> RecipePreparationPlan:
        calls.append("preview")
        if blocked and "auth" not in calls:
            return replace(plan, blockers=("Docker credentials expired",))
        return plan

    def prepare(selected: RecipePreparationPlan, **_callbacks: object) -> tuple[None, str]:
        assert selected == plan
        calls.append("prepare")
        return None, "ready"

    monkeypatch.setattr(App, "suspend", lambda _: nullcontext())
    monkeypatch.setattr(preparation_tui, "refresh_sudo_ticket", lambda: calls.append("auth"))
    monkeypatch.setattr(preparation_tui, "plan_recipe_preparation", preview)
    monkeypatch.setattr(preparation_tui, "prepare_recipe", prepare)

    async def scenario() -> None:
        app = _app_with_prepare(recipe, tmp_path)
        async with app.run_test(size=(100, 32)) as pilot:
            screen = app.screen
            confirm = screen.query_one("#prep-confirm", Button)
            screen.query_one("#prep-preview", Button).active_effect_duration = 0
            await pilot.click("#prep-preview")
            await asyncio.wait_for(app.workers.wait_for_complete(), 5)
            assert confirm.disabled is blocked

            await pilot.click("#prep-auth")
            assert confirm.disabled
            assert recipe.runtime not in str(screen.query_one("#prep-plan", Static).content)
            assert calls == ["preview", "auth"]

            await pilot.click("#prep-preview")
            await asyncio.wait_for(app.workers.wait_for_complete(), 5)
            assert not confirm.disabled
            assert calls == ["preview", "auth", "preview"]
            await pilot.click("#prep-confirm")
            await asyncio.wait_for(app.workers.wait_for_complete(), 5)

    asyncio.run(scenario())
    assert calls == ["preview", "auth", "preview", "prepare"]


def test_jobs_screen_keeps_mutation_active_when_observation_finishes(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from preparation_jobs import create_job
    from preparation_tui import PreparationJobsScreen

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

    monkeypatch.setattr(preparation_tui, "read_job", read)
    monkeypatch.setattr(preparation_tui, "reconcile_job", reconcile)

    class JobsApp(App[None]):
        def on_mount(self) -> None:
            self.push_screen(PreparationJobsScreen(prefix=prefix, selected=record.identifier))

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
                assert screen.query_one("#jobs-recover", Button).disabled
            finally:
                show_release.set()
                recover_release.set()
                await asyncio.wait_for(app.workers.wait_for_complete(), 5)
            assert not screen.busy
            assert not screen.query_one("#jobs-recover", Button).disabled

    asyncio.run(scenario())


def test_preparation_retry_previews_saved_scope_without_starting_another_job(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from preparation_jobs import create_job, job_directory, read_job
    from preparation_tui import PreparationJobsScreen

    recipe = discover_recipes(Path(__file__).resolve().parents[1] / "recipes")["comfyui"]
    models = tmp_path / "pinned-models"
    prefix = tmp_path / "prefix"
    plan = _plan(recipe, models, asset="smoke")
    with create_job(prefix, plan.selection, ("assets",)) as job:
        job.finish_interrupted(execution_stopped=True, cancelled=True, detail="Cancelled")
        previous = job.record
    reads: list[tuple[Path, str, Path]] = []
    inspections: list[tuple[Path, object]] = []

    def discover(application: Path, *, name: str, prefix: Path, bounded: bool) -> dict[str, Recipe]:
        assert bounded
        reads.append((application, name, prefix))
        return {recipe.name: recipe}

    def preview(_recipe: Recipe, root: Path, **options: object) -> RecipePreparationPlan:
        inspections.append((root, options.get("asset")))
        return plan

    def forbidden(*_args: object, **_kwargs: object) -> None:
        pytest.fail("Opening a new preparation preview must not start a job")

    monkeypatch.setattr(preparation_tui, "discover_recipes", discover)
    monkeypatch.setattr(preparation_tui, "plan_recipe_preparation", preview)
    monkeypatch.setattr(preparation_tui, "prepare_recipe", forbidden)

    async def scenario() -> None:
        app: App[None] = App()
        async with app.run_test(size=(60, 20)) as pilot:
            previous_screen = PreparationJobsScreen(prefix=prefix, selected=previous.identifier)
            await app.push_screen(previous_screen)
            retry = previous_screen.query_one("#jobs-retry", Button)
            async with asyncio.timeout(5):
                while not retry.display or retry.disabled:
                    await pilot.pause()
            assert not inspections

            assert await pilot.click(retry)
            async with asyncio.timeout(5):
                while app.screen is previous_screen:
                    await pilot.pause()
                approve = app.screen.query_one("#prep-confirm", Button)
                while approve.disabled:
                    await pilot.pause()

            assert reads == [(prefix / "app/recipes", recipe.name, prefix)]
            assert inspections == [(models, "smoke")]
            directory = job_directory(prefix, previous.identifier)
            assert read_job(directory) == previous

    asyncio.run(scenario())
