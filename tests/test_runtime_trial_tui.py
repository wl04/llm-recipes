"""Headless checks of the recipe handoff from Runtime jobs."""

import asyncio
import shlex
import threading
from pathlib import Path
from unittest.mock import Mock

import pytest
import runtime_build_jobs as jobs
import runtime_trial_tui as trial_ui
from runtime_build_tui import RuntimeJobsScreen
from runtime_trial_status import TrialHandoff
from test_runtime_build_jobs import DockerBuild, approval
from test_runtime_build_plan import runtime_checkout as runtime_checkout
from test_runtime_build_tui import until
from test_tui import SilentApp
from textual.widgets import Button, Input, Select, Static

RECIPE = "strata-qwen3.8-flash-next-unsloth-ud-iq4-xs"


def test_runtime_job_offers_scoped_trial_and_adoption_commands_separately(
    runtime_checkout: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    scope, plan, pending = approval(runtime_checkout)
    docker = DockerBuild()
    job = jobs.run_runtime_build(scope, pending.identifier, run=docker.run, capture=docker.capture)
    root = runtime_checkout.parent / "models with spaces"
    root.mkdir()
    install = scope.prefix / "app"
    exe = str(scope.prefix / "bin/llm-recipes")
    trial = (
        exe,
        "runtime-trial",
        "--source",
        str(scope.checkout),
        "--prefix",
        str(scope.prefix),
        "--job",
        job.identifier,
        "--candidate",
        plan.release,
        "--recipe",
        RECIPE,
        "--models",
        str(root),
    )
    prepare = (exe, "prepare", RECIPE, "--models", str(root), "--dry-run")
    inspect = Mock(
        side_effect=[
            TrialHandoff(
                "Image built — not verified",
                ("CPU vision projector missing",),
                prepare_command=prepare,
            ),
            TrialHandoff("Ready to verify", verify_command=(*trial, "attach")),
            TrialHandoff("Verified, not adopted", adopt_command=(*trial, "adopt")),
        ]
    )
    recipes = Mock(return_value=("strata-other-recipe", RECIPE))
    monkeypatch.setattr(trial_ui, "trial_recipes", recipes)
    monkeypatch.setattr(trial_ui, "inspect_trial_handoff", inspect)
    copied = Mock()
    app = SilentApp()
    monkeypatch.setattr(app, "copy_to_clipboard", copied)

    async def scenario() -> None:
        async with app.run_test(size=(80, 24)) as pilot:
            await app.push_screen(RuntimeJobsScreen(scope, job.identifier))
            await until(lambda: not app.screen.query_one("#runtime-job-verify", Button).disabled)
            await pilot.pause()
            await pilot.click("#runtime-job-verify")
            await until(lambda: isinstance(app.screen, trial_ui.RuntimeTrialScreen))
            recipe = app.screen.query_one("#runtime-trial-recipe", Select)
            await until(lambda: recipes.call_count == 1)
            await app.workers.wait_for_complete()
            assert recipe.value is Select.NULL
            recipe.value = RECIPE
            recipes.assert_called_once_with(install, scope, job.identifier)
            inspect.assert_not_called()
            copied.assert_not_called()
            app.screen.query_one("#runtime-trial-root", Input).value = str(root)
            await pilot.pause()

            await pilot.click("#runtime-trial-check")
            detail = app.screen.query_one("#runtime-trial-detail", Static)
            await until(lambda: "CPU vision projector missing" in str(detail.content))
            inspect.assert_called_once_with(install, scope, job.identifier, RECIPE, root)
            assert app.screen.query_one("#runtime-trial-adopt", Button).disabled
            await pilot.click("#runtime-trial-prepare")
            copied.assert_called_once_with(shlex.join(prepare))
            copied.reset_mock()

            await pilot.click("#runtime-trial-check")
            await until(lambda: "Ready to verify" in str(detail.content))
            await pilot.click("#runtime-trial-verify")
            copied.assert_called_once_with(shlex.join((*trial, "attach")))
            copied.reset_mock()

            await pilot.click("#runtime-trial-check")
            await until(lambda: "Verified, not adopted" in str(detail.content))
            copied.assert_not_called()
            await pilot.click("#runtime-trial-adopt")
            copied.assert_called_once_with(shlex.join((*trial, "adopt")))
            app.screen.query_one("#runtime-trial-root", Input).value = str(root / "other")
            await pilot.pause()
            assert app.screen.query_one("#runtime-trial-adopt", Button).disabled

    asyncio.run(scenario())


def test_runtime_trial_ignores_status_for_a_data_root_edited_during_the_check(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    scope = jobs.BuildScope(tmp_path / "source", tmp_path / "prefix")
    started = threading.Event()
    finish = threading.Event()

    def inspect(*_args: object) -> TrialHandoff:
        started.set()
        assert finish.wait(timeout=5)
        return TrialHandoff("Stale verified result", adopt_command=("llm-recipes", "adopt"))

    monkeypatch.setattr(trial_ui, "trial_recipes", lambda *_: (RECIPE,))
    monkeypatch.setattr(trial_ui, "inspect_trial_handoff", inspect)
    app = SilentApp()

    async def scenario() -> None:
        async with app.run_test(size=(80, 24)) as pilot:
            await app.push_screen(trial_ui.RuntimeTrialScreen(scope, "a" * 32, "strata/default"))
            await until(lambda: not app.screen.query_one("#runtime-trial-check", Button).disabled)
            try:
                await pilot.click("#runtime-trial-check")
                await until(started.is_set)
                app.screen.query_one("#runtime-trial-root", Input).value = str(tmp_path / "changed")
                await pilot.pause()
            finally:
                finish.set()
            await app.workers.wait_for_complete()

            detail = app.screen.query_one("#runtime-trial-detail", Static)
            assert "Stale verified result" not in str(detail.content)
            assert app.screen.query_one("#runtime-trial-adopt", Button).disabled

    asyncio.run(scenario())


@pytest.mark.parametrize("missing_install", [False, True], ids=["empty catalog", "wrong install"])
def test_runtime_trial_shows_why_recipe_check_is_unavailable(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, missing_install: bool
) -> None:
    scope = jobs.BuildScope(tmp_path / "source", tmp_path / "prefix")
    if missing_install:
        recipes = Mock(side_effect=ValueError("Install this source checkout first."))
        expected = "Install this source checkout first."
    else:
        recipes = Mock(return_value=())
        expected = "No compatible installed recipes."
    monkeypatch.setattr(trial_ui, "trial_recipes", recipes)
    app = SilentApp()

    async def scenario() -> None:
        async with app.run_test():
            await app.push_screen(trial_ui.RuntimeTrialScreen(scope, "a" * 32, "strata/default"))
            detail = app.screen.query_one("#runtime-trial-detail", Static)
            await until(lambda: str(detail.content) == expected)

            assert app.screen.query_one("#runtime-trial-recipe", Select).disabled
            assert app.screen.query_one("#runtime-trial-check", Button).disabled
            assert app.screen.query_one("#runtime-trial-verify", Button).disabled
            assert app.screen.query_one("#runtime-trial-adopt", Button).disabled

    asyncio.run(scenario())


@pytest.mark.parametrize("closing", [False, True], ids=["copy command", "close while checking"])
def test_runtime_trial_keeps_controls_accessible_in_a_small_terminal(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, closing: bool
) -> None:
    scope = jobs.BuildScope(tmp_path / "source", tmp_path / "prefix")
    started, finish = threading.Event(), threading.Event()
    command = ("/installed/bin/llm-recipes", "runtime-trial", "adopt")

    def inspect(*_args: object) -> TrialHandoff:
        started.set()
        assert finish.wait(timeout=5)
        return TrialHandoff("Verified for this recipe", adopt_command=command)

    monkeypatch.setattr(trial_ui, "trial_recipes", lambda *_: (RECIPE,))
    monkeypatch.setattr(trial_ui, "inspect_trial_handoff", inspect)
    app = SilentApp()
    copied = Mock()
    monkeypatch.setattr(app, "copy_to_clipboard", copied)

    async def scenario() -> None:
        async with app.run_test(size=(42, 13)) as pilot:
            screen = trial_ui.RuntimeTrialScreen(scope, "a" * 32, "strata/default")
            await app.push_screen(screen)
            await app.workers.wait_for_complete()
            await pilot.pause()
            try:
                assert await pilot.click("#runtime-trial-check")
                await until(started.is_set)
                if closing:
                    assert await pilot.click("#runtime-trial-close")
                    await until(lambda: app.screen is not screen)
            finally:
                finish.set()
            await app.workers.wait_for_complete()
            await pilot.pause()

            if closing:
                copied.assert_not_called()
            else:
                assert await pilot.click("#runtime-trial-adopt")
                copied.assert_called_once_with(shlex.join(command))

    asyncio.run(scenario())
