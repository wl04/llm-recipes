#!/usr/bin/env python3
"""Generate the documentation screenshots from the headless dashboard."""

import argparse
import asyncio
import os
import sys
from dataclasses import replace
from pathlib import Path
from unittest.mock import patch

import runtime_trial_tui
from command_hints import command_hint
from local_artifacts import LocalArtifact, RemovalInventory
from preparation_jobs import capture_selection
from preparation_tui import PreparationScreen
from recipe_preparation import PreparationStep, RecipePreparationPlan
from removal_safety import RemovalPlan, RemovalSpace
from removal_tui import RemovalScreen
from runtime_build_jobs import BuildScope
from runtime_trial_status import TrialHandoff
from textual.widgets import Button, TabbedContent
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


async def capture() -> dict[str, str]:
    """Render the tracked dashboard, form, preparation, and removal views."""
    recipes = load_recipes()
    example = next(recipe for recipe in recipes.values() if recipe.adapter == "tabbyapi")
    strata = next(recipe for recipe in recipes.values() if recipe.adapter == "strata")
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
        recipe_id = "strata-qwen3.8-flash-next-unsloth-ud-iq4-xs"
        prefix = Path("/home/user/.llm-recipes")
        scope = BuildScope(Path("/home/user/src/llm-recipes"), prefix)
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
        )
        with (
            patch.object(runtime_trial_tui, "data_home", return_value=DEMO_MODELS),
            patch.object(runtime_trial_tui, "trial_recipes", return_value=(recipe_id,)),
            patch.object(runtime_trial_tui, "inspect_trial_handoff", return_value=report),
        ):
            trial = runtime_trial_tui.RuntimeTrialScreen(scope, "a" * 32, "strata/v0.2.30")
            await app.push_screen(trial)
            await app.workers.wait_for_complete()
            await pilot.pause()
            trial.query_one("#runtime-trial-check", Button).active_effect_duration = 0
            await pilot.click("#runtime-trial-check")
            await app.workers.wait_for_complete()
            await pilot.pause()
            verification = app.export_screenshot(title="llm-recipes runtime trial")

    return {
        "dashboard.svg": instances,
        "launch-settings.svg": launch,
        "preparation.svg": preparation,
        "removal.svg": removal_preview,
        "runtime-trial.svg": verification,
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
