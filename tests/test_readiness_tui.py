"""Dashboard readiness reports remain detailed and scoped to a refresh generation."""

import asyncio
from dataclasses import replace
from pathlib import Path
from unittest.mock import patch

import doctor
import pytest
import readiness
import tui
from launcher import discover_recipes, resolve_launch_options
from preparation_tui import PreparationScreen
from recipe_library import CatalogEntry, LibraryObservation
from textual.widgets import DataTable, Static

ROOT = Path(__file__).resolve().parents[1]
RECIPE = discover_recipes(ROOT / "recipes")["comfyui"]
HOST = readiness.HostChecks(
    doctor.Finding("Docker", "PASS", "available"),
    doctor.Finding("AMD devices", "PASS", "available"),
    "2026-01-01T00:00:00+00:00",
)


class SilentApp(tui.LlmRecipesApp):
    def refresh_all(self) -> None:
        pass


def report() -> readiness.ReadinessReport:
    return readiness.ReadinessReport(
        RECIPE.name,
        "/models",
        RECIPE.runtime,
        RECIPE.image,
        0,
        "off",
        "off",
        HOST.observed_at,
        HOST.observed_at,
        (
            readiness.ReadinessFinding(
                "image", "unknown", "Authentication expired", actions=("authenticate",)
            ),
            readiness.ReadinessFinding(
                "models",
                "warning",
                "Optional checkpoint missing [test]",
                "workflow",
                False,
                ("prepare-workflow",),
            ),
            readiness.ReadinessFinding(
                "verification", "skipped", "No GPU execution", required=False
            ),
        ),
    )


def test_show_readiness_retains_details_when_checks_are_unknown_or_optional() -> None:
    async def scenario() -> None:
        app = SilentApp()
        async with app.run_test() as pilot:
            app._fill_recipes({RECIPE.name: RECIPE})
            app._apply_readiness(RECIPE.name, app._recipe_generation, report())

            await pilot.press("d")
            await pilot.pause()

            assert isinstance(app.screen, tui.ReadinessScreen)
            content = str(app.screen.query_one("#readiness-details", Static).render())
            assert "Authentication expired" in content
            assert "Optional checkpoint missing [test]" in content
            assert "No GPU execution" in content
            assert "authenticate" in content
            await pilot.press("escape")
            assert not isinstance(app.screen, tui.ReadinessScreen)

    asyncio.run(scenario())


def test_apply_readiness_discards_result_when_recipe_generation_has_changed() -> None:
    async def scenario() -> None:
        app = SilentApp()
        async with app.run_test():
            app._fill_recipes({RECIPE.name: RECIPE})
            generation = app._recipe_generation
            app._fill_recipes({RECIPE.name: replace(RECIPE, image="example:candidate")})

            app._apply_readiness(RECIPE.name, generation, report())

            assert (
                app.query_one("#recipe-table", DataTable).get_cell(RECIPE.name, "readiness")
                == "checking…"
            )
            assert not app._readiness_reports

    asyncio.run(scenario())


@pytest.mark.parametrize("prepared", [False, True])
def test_recipe_primary_action_opens_the_appropriate_review_when_observed(prepared: bool) -> None:
    finding = (
        readiness.ReadinessFinding("model", "ready", "Prepared")
        if prepared
        else readiness.ReadinessFinding(
            "model", "needs-preparation", "Missing model", actions=("prepare",)
        )
    )
    observation = replace(report(), findings=(finding,))

    async def scenario() -> None:
        app = SilentApp()
        async with app.run_test(size=(60, 20)) as pilot:
            app._fill_recipes({RECIPE.name: RECIPE})
            app._apply_readiness(RECIPE.name, app._recipe_generation, observation)
            await pilot.pause()

            assert await pilot.click("#recipe-primary")

            expected = tui.LaunchScreen if prepared else PreparationScreen
            assert isinstance(app.screen, expected)

    asyncio.run(scenario())


@pytest.mark.parametrize("state", ["ready", "needs-preparation", "blocked", "unknown"])
def test_readiness_badge_preserves_state_when_rendering(state: readiness.Status) -> None:
    observation = replace(
        report(), findings=(readiness.ReadinessFinding("check", state, "detail"),)
    )

    badge = tui.readiness_badge(observation)

    assert badge.plain == state


def test_check_readiness_updates_report_when_worker_completes(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    observation = report()
    monkeypatch.setattr(tui, "load_readiness", lambda recipe, host: observation)

    async def scenario() -> None:
        app = SilentApp()
        async with app.run_test():
            app._fill_recipes({RECIPE.name: RECIPE})

            worker = app._check_readiness(RECIPE, HOST, app._recipe_generation)
            await asyncio.wait_for(worker.wait(), timeout=5)

            assert app._readiness_reports[RECIPE.name].report == observation
            assert (
                str(app.query_one("#recipe-table", DataTable).get_cell(RECIPE.name, "readiness"))
                == "unknown"
            )

    asyncio.run(scenario())


def test_refresh_discards_cached_readiness_before_background_inspection() -> None:
    async def scenario() -> None:
        app = SilentApp()
        async with app.run_test():
            app._fill_recipes({RECIPE.name: RECIPE})
            app._apply_readiness(RECIPE.name, app._recipe_generation, report())

            with patch.object(app, "load_recipes"), patch.object(app, "load_instances"):
                tui.LlmRecipesApp.refresh_all(app)

            assert not app._readiness_reports
            assert (
                app.query_one("#recipe-table", DataTable).get_cell(RECIPE.name, "readiness")
                == "checking…"
            )

    asyncio.run(scenario())


def test_discovery_error_settles_pending_rows_when_host_inspection_fails() -> None:
    async def scenario() -> None:
        app = SilentApp()
        async with app.run_test():
            app._fill_recipes({RECIPE.name: RECIPE})

            app._discovery_error(app._recipe_generation, "probe failed")

            assert (
                str(app.query_one("#recipe-table", DataTable).get_cell(RECIPE.name, "readiness"))
                == "unknown"
            )
            assert app._readiness_errors[RECIPE.name] == "probe failed"

    asyncio.run(scenario())


def test_launch_recipe_refuses_before_directory_creation_when_image_is_unknown(
    tmp_path: Path,
) -> None:
    models = tmp_path / "absent"
    options = resolve_launch_options(RECIPE, name=RECIPE.name, models=models, logs=models / "logs")
    with (
        patch("readiness.inspect_recipe", return_value=report()),
        patch("tui.prepare_start") as prepare,
        patch("tui.execute") as execute,
        pytest.raises(readiness.NotReadyError, match="unknown"),
    ):
        tui.launch_recipe(RECIPE, options)

    prepare.assert_not_called()
    execute.assert_not_called()
    assert not models.exists()


def test_launch_recipe_refuses_stale_selection_when_recipe_changes(tmp_path: Path) -> None:
    recipe = next(iter(discover_recipes(ROOT / "recipes", local=False).values()))
    options = resolve_launch_options(
        recipe, name=recipe.name, models=tmp_path / "models", logs=tmp_path / "logs", detached=True
    )
    replacement = replace(recipe, image="local:replacement")

    with (
        patch("tui.require_ready"),
        patch("tui.load_recipes", return_value={recipe.name: replacement}),
        patch("tui.gpu_groups", return_value=[]),
        patch("tui.prepare_start") as prepare,
        patch("tui.start_with_facts", return_value=(0, None)) as start,
        pytest.raises(ValueError, match="Selection changed"),
    ):
        tui.launch_recipe(recipe, options)

    prepare.assert_not_called()
    start.assert_not_called()


def test_load_recipes_shares_host_observation_when_refresh_contains_multiple_recipes(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    recipes = {RECIPE.name: RECIPE, "other": replace(RECIPE, name="other")}
    observations: list[readiness.HostChecks] = []
    library = LibraryObservation(
        tuple(recipes), {name: CatalogEntry(recipe) for name, recipe in recipes.items()}
    )
    monkeypatch.setattr(tui, "observe_library", lambda *_: library)

    def inspect(recipe: object, host: readiness.HostChecks) -> readiness.ReadinessReport:
        observations.append(host)
        return report()

    monkeypatch.setattr(tui, "load_readiness", inspect, raising=False)
    with patch("tui.inspect_host", return_value=HOST) as host_check:

        async def scenario() -> None:
            app = SilentApp()
            async with app.run_test():
                app._recipe_generation += 1
                app.load_recipes(app._recipe_generation)
                await asyncio.wait_for(app.workers.wait_for_complete(), timeout=5)

        asyncio.run(scenario())

    host_check.assert_called_once_with()
    assert observations == [HOST, HOST]
