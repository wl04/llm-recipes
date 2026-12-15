#!/usr/bin/env python3
"""Generate the documentation screenshots from the headless dashboard."""

import argparse
import asyncio
import os
import sys
from dataclasses import replace
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import Mock, patch

import runtime_trial_tui
from command_hints import command_hint
from jobs_tui import JobKey, JobRow, JobsObservation, JobsScope, JobsView
from local_artifacts import LocalArtifact, RemovalInventory
from preparation_jobs import capture_selection
from preparation_tui import PreparationScreen
from readiness import ReadinessFinding, ReadinessReport
from recipe_library import CatalogEntry, LibraryObservation
from recipe_preparation import PreparationStep, RecipePreparationPlan
from removal_safety import RemovalPlan, RemovalSpace
from removal_tui import RemovalScreen
from runtime_build_jobs import BuildJob, BuildScope
from runtime_build_plan import BuildInstallationError
from runtime_build_tui import RuntimeBuildReview, RuntimeJobsScreen
from runtime_trial_run_tui import RuntimeTrialRunScreen
from runtime_trial_status import TrialHandoff, TrialImageReview
from textual.pilot import Pilot
from textual.widgets import Button, DataTable, Input, Select, Static, TabbedContent
from tui import LaunchScreen, LlmRecipesApp, load_recipes

ROOT = Path(__file__).resolve().parents[1]
OUTPUT = ROOT / "assets/tui"
DEMO_MODELS = Path("/home/user/llm-recipes")
TERMINAL_SIZE = (100, 23)


class ScreenshotApp(LlmRecipesApp):
    """Render the dashboard with fixture data and no Docker polling."""

    TITLE = "llm-recipes"

    def refresh_all(self) -> None:
        pass

    def _tick(self) -> None:
        pass


def _removal_plan(recipe: str) -> RemovalPlan:
    """Fixture inventory with recipe-owned payloads and a retained shared bundle."""
    inventory = RemovalInventory(
        prefix=Path("/home/user/.llm-recipes"),
        models=DEMO_MODELS,
        recipe=recipe,
        artifacts=(
            LocalArtifact(DEMO_MODELS / f"recipes/{recipe}", "models", 1, 1001),
            LocalArtifact(DEMO_MODELS / f"logs/{recipe}", "logs", 1, 1002),
            LocalArtifact(DEMO_MODELS / f"baselines/{recipe}", "baselines", 1, 1003),
        ),
        shared=(DEMO_MODELS / "models/example-exl3",),
        blockers=(),
        user_data=(DEMO_MODELS / f"recipes/{recipe}/input/reference.png",),
    )
    return RemovalPlan(
        inventory,
        (),
        None,
        (),
        RemovalSpace(32_212_254_720, 28_991_029_248),
    )


async def _capture_runtime_build(app: ScreenshotApp, pilot: Pilot[None]) -> tuple[str, str]:
    release = "v0.2.28-rocm10.2.0-dec8d4292541"
    plan = Mock(
        family="strata",
        source=Mock(checkout=Path("/home/user/src/llm-recipes")),
        prefix=Path("/home/user/.llm-recipes"),
        release=release,
        fingerprint="a" * 64,
        held_components=("base_image", "ROCm", "PyTorch"),
        base_image="rocm/pytorch@sha256:" + "b" * 64,
        max_jobs=4,
    )
    plan.review.return_value = {"upstream_ref": "v0.2.28"}
    with TemporaryDirectory() as directory:
        checkout = Path(directory) / "llm-recipes"
        checkout.mkdir()
        (checkout / "runtimes").symlink_to(ROOT / "runtimes", target_is_directory=True)
        app.query_one("#runtime-source", Input).value = str(checkout)
        app.query_one("#runtime-family", Select).value = "strata"
        await pilot.pause()
        app.query_one("#runtime-release", Select).value = release
        await pilot.pause()
        setup = app.export_screenshot(title="llm-recipes runtime build setup")
        library = LibraryObservation(
            tuple(app._recipes), {name: CatalogEntry(item) for name, item in app._recipes.items()}
        )
        with (
            patch("runtime_build_plan.plan_exact_build", return_value=plan),
            patch("candidate_tests_tui.data_home", return_value=DEMO_MODELS),
            patch("candidate_test_picker.observe_library", return_value=library),
        ):
            if not await pilot.click("#runtime-build-pinned"):
                raise RuntimeError("Runtime build preview is not reachable")
            async with asyncio.timeout(5):
                while not isinstance(app.screen, RuntimeBuildReview):
                    await pilot.pause()
            await app.workers.wait_for_complete()
            await pilot.pause()
            review = app.export_screenshot(title="llm-recipes runtime build review")
            await app.pop_screen()
    return setup, review


async def capture() -> dict[str, str]:
    """Render the tracked dashboard, form, preparation, and removal views."""
    recipes = load_recipes()
    example = next(recipe for recipe in recipes.values() if recipe.adapter == "tabbyapi")
    strata = next(recipe for recipe in recipes.values() if recipe.adapter == "strata")
    recipes = {recipe.name: recipe for recipe in (example, strata)}
    app = ScreenshotApp()
    app.theme = "textual-dark"
    app.animation_level = "none"
    async with app.run_test(size=TERMINAL_SIZE) as pilot:
        app._fill_recipes(recipes)
        app._fill_instances(
            [
                {
                    "instance": "coding",
                    "recipe": example.name,
                    "status": "Up 5 minutes",
                    "ports": f"127.0.0.1:{example.port}->{example.port}/tcp",
                }
            ]
        )
        tabs = app.query_one(TabbedContent)
        tabs.active = "instances"
        await pilot.pause()
        instances = app.export_screenshot(title="llm-recipes dashboard")

        tabs.active = "recipes"
        for recipe in recipes.values():
            finding = (
                ReadinessFinding("image", "ready", "Image is available")
                if recipe == example
                else ReadinessFinding("image", "needs-preparation", "Image is missing")
            )
            observation = ReadinessReport(
                recipe.name,
                str(DEMO_MODELS),
                recipe.runtime,
                recipe.image,
                recipe.context,
                recipe.draft,
                recipe.vision,
                "2026-01-01T00:00:00+00:00",
                "2026-01-01T00:00:00+00:00",
                (finding,),
            )
            app._apply_readiness(recipe.name, app._recipe_generation, observation)
        table = app.query_one("#recipe-table", DataTable)
        table.move_cursor(row=table.get_row_index(example.name))
        table.focus()
        await pilot.pause()
        recipe_overview = app.export_screenshot(title="llm-recipes recipe readiness")
        await pilot.pause()
        await app.push_screen(LaunchScreen(strata, DEMO_MODELS))
        await pilot.pause()
        launch = app.export_screenshot(title="llm-recipes launch settings")

        await app.pop_screen()
        screen = PreparationScreen(strata, DEMO_MODELS)
        await app.push_screen(screen)
        await pilot.pause()
        selected = capture_selection(
            strata,
            DEMO_MODELS,
            scripts=ROOT / "scripts",
            inputs=(strata.directory / "config/models.lock.json",),
        )
        selected = replace(
            selected, runtime_directory=f"/home/user/.llm-recipes/app/runtimes/{selected.runtime}"
        )
        plan = RecipePreparationPlan(
            strata,
            selected,
            None,
            None,
            (PreparationStep("build", network=True), PreparationStep("models", network=True)),
            (),
        )
        screen._previewed(screen._read_inputs(), plan, "")
        await pilot.pause()
        preparation = app.export_screenshot(title="llm-recipes preparation plan")

        await app.pop_screen()
        removal = RemovalScreen(example, DEMO_MODELS)
        await app.push_screen(removal)
        await pilot.pause()
        removal._previewed(_removal_plan(example.name), (), "")
        await pilot.pause()
        removal_preview = app.export_screenshot(title="llm-recipes removal preview")

        await app.pop_screen()
        tabs.active = "runtimes"
        setup, build_review = await _capture_runtime_build(app, pilot)
        recipe_id = "strata-qwen3.8-flash-next-unsloth-ud-iq4-xs"
        prefix = Path("/home/user/.llm-recipes")
        scope = BuildScope(Path("/home/user/src/llm-recipes"), prefix)
        tabs.active = "dashboard-jobs"
        job_rows = JobsObservation(
            (
                JobRow(
                    JobKey("build", prefix, scope.checkout, "b" * 32),
                    "Strata v0.2.30",
                    "running",
                    "2026-07-26T12:02:00Z",
                    "Docker build · 0/2 passed",
                    has_tests=True,
                ),
                JobRow(
                    JobKey("pinned-runtime", prefix, None, "c" * 32),
                    "radiance/v2.9.0",
                    "reused",
                    "2026-07-26T12:01:00Z",
                    "Image available",
                ),
                JobRow(
                    JobKey("preparation", prefix, None, "a" * 32),
                    "ComfyUI",
                    "completed",
                    "2026-01-01T00:00:00+00:00",
                    "assets",
                ),
            ),
            (),
        )
        with patch("jobs_tui.observe_jobs", return_value=job_rows):
            job_view = app.query_one(JobsView)
            job_view.set_scope(JobsScope(prefix, scope.checkout))
            await app.workers.wait_for_complete()
            history = job_view.query_one(DataTable)
            history.focus()
            history.move_cursor(row=0)
            await pilot.pause()
            jobs_history = app.export_screenshot(title="llm-recipes jobs")
        tabs.active = "runtimes"
        report = TrialHandoff(
            "Image built — not verified for this recipe",
            ("Missing locked CPU vision projector: mmproj-Qwen3.8-Flash-Next-BF16.gguf",),
            prepare_command=(
                str(prefix / "bin/llm-recipes"),
                "prepare",
                recipe_id,
                "--models",
                str(DEMO_MODELS),
                "--dry-run",
            ),
            blockers=("Missing CPU projector source", "Missing local MTP cache"),
            data_root=DEMO_MODELS,
        )
        job = BuildJob("a" * 32, "b" * 64, "succeeded", "c" * 32, "sha256:" + "d" * 64, 0)
        plan = Mock(family="strata", release="v0.2.30")
        with (
            patch.object(runtime_trial_tui, "data_home", return_value=DEMO_MODELS),
            patch.object(
                runtime_trial_tui, "trial_recipes", return_value=(recipe_id,)
            ) as recipes_fixture,
            patch.object(runtime_trial_tui, "inspect_trial_handoff", return_value=report),
            patch("runtime_build_jobs.list_runtime_builds", return_value=[("strata/v0.2.30", job)]),
            patch("runtime_build_jobs.read_runtime_build", return_value=(plan, job)),
            patch("runtime_build_jobs.runtime_build_log_tail", return_value=""),
        ):

            async def show_trial(expected: str) -> None:
                jobs = RuntimeJobsScreen(scope, job.identifier)
                await app.push_screen(jobs)
                status = jobs.query_one("#runtime-trial-status", Static)
                async with asyncio.timeout(5):
                    while not jobs.query_one("#runtime-job-recovery").is_on_screen:
                        await pilot.pause()
                    jobs.query_one("#runtime-job-recovery", Button).press()
                    while expected not in str(status.content):
                        await pilot.pause()
                await pilot.pause()

            await show_trial("Preparation required")
            verification = app.export_screenshot(title="llm-recipes runtime trial")
            await app.pop_screen()
            await app.push_screen(
                RuntimeTrialRunScreen(
                    "attach",
                    (),
                    "strata/v0.2.30",
                    recipe_id,
                    str(DEMO_MODELS),
                    lambda: False,
                    existing_image=TrialImageReview("sha256:" + "d" * 64, "b" * 40),
                )
            )
            await pilot.pause()
            verify_review = app.export_screenshot(title="llm-recipes verification review")
            await app.pop_screen()
            recipes_fixture.side_effect = BuildInstallationError(
                "Approved checkout: /home/user/src/llm-recipes; "
                "installed checkout: /home/user/archive",
                "The launcher was installed from a different checkout.",
                can_review_build=True,
            )
            await show_trial("Verification blocked")
            blocked = app.export_screenshot(title="llm-recipes verification blocked")

    return {
        "dashboard.svg": instances,
        "recipes.svg": recipe_overview,
        "jobs.svg": jobs_history,
        "launch-settings.svg": launch,
        "preparation.svg": preparation,
        "removal.svg": removal_preview,
        "runtime-trial.svg": verification,
        "runtime-trial-review.svg": verify_review,
        "runtime-build-setup.svg": setup,
        "runtime-build-review.svg": build_review,
        "runtime-trial-blocked.svg": blocked,
    }


def main(argv: list[str] | None = None) -> int:
    """Write changed screenshots or report stale files without editing them."""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--check", action="store_true", help="report missing or stale screenshots")
    args = parser.parse_args(argv)
    # Textual and Rich read NO_COLOR separately. Capture the documentation theme in color.
    no_color = os.environ.pop("NO_COLOR", None)
    try:
        screenshots = asyncio.run(capture())
    finally:
        if no_color is not None:
            os.environ["NO_COLOR"] = no_color
    stale = []
    for name, svg in screenshots.items():
        path = OUTPUT / name
        content = ("\n".join(line.rstrip() for line in svg.splitlines()) + "\n").encode("utf-8")
        if path.is_file() and path.read_bytes() == content:
            continue
        if args.check:
            stale.append(path.relative_to(ROOT))
        else:
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(content)
    if stale:
        for path in stale:
            print(f"Missing or stale screenshot: {path}", file=sys.stderr)
        print(
            command_hint(
                "Regenerate the screenshots from the checkout",
                ["python3", "scripts/generate_tui_screenshots.py"],
                stream=sys.stderr,
            ),
            file=sys.stderr,
        )
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
