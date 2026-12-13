"""Headless checks of verification in the completed runtime build view."""

import asyncio
import json
import shlex
import threading
from pathlib import Path
from unittest.mock import Mock

import pytest
import runtime_build_jobs as jobs
import runtime_trial_tui as trial_ui
from runtime_build_tui import RuntimeJobsScreen
from runtime_trial_status import TrialHandoff
from test_runtime_build_tui import until
from test_runtime_trial_cli import RECIPES, InstalledCandidate
from test_runtime_trial_cli import candidate as candidate
from test_runtime_trial_cli import runtime_checkout as runtime_checkout
from test_tui import SilentApp
from textual import events
from textual.widgets import Button, Input, Select, Static

RECIPE = RECIPES[0]


def test_completed_build_shows_one_scoped_next_action_as_verification_progresses(
    candidate: InstalledCandidate, monkeypatch: pytest.MonkeyPatch
) -> None:
    scope = jobs.BuildScope(candidate.source, candidate.prefix)
    root = candidate.models
    install = candidate.prefix / "app"
    exe = str(candidate.prefix / "bin/llm-recipes")
    verify = (exe, *candidate.command(RECIPE, "attach"))
    adopt = (exe, *candidate.command(RECIPE, "adopt"))
    prepare = (exe, "prepare", RECIPE, "--models", str(root), "--dry-run")
    inspect = Mock(
        side_effect=[
            TrialHandoff(
                "Image built — not verified",
                ("CPU vision projector missing",),
                verify,
                prepare_command=prepare,
            ),
            TrialHandoff("Ready to verify", verify_command=verify),
            TrialHandoff("Verified, not adopted", adopt_command=adopt),
        ]
    )
    recipes = Mock(return_value=(RECIPE,))
    monkeypatch.setattr(trial_ui, "data_home", lambda: root)
    monkeypatch.setattr(trial_ui, "trial_recipes", recipes)
    monkeypatch.setattr(trial_ui, "inspect_trial_handoff", inspect)
    copied = Mock()
    app = SilentApp()
    monkeypatch.setattr(app, "copy_to_clipboard", copied)

    async def scenario() -> None:
        async with app.run_test(size=(80, 24)) as pilot:
            screen = RuntimeJobsScreen(scope, candidate.result.identifier)
            await app.push_screen(screen)
            detail = screen.query_one("#runtime-trial-detail", Static)
            await until(lambda: "CPU vision projector missing" in str(detail.content))
            await pilot.pause()
            primary = screen.query_one("#runtime-trial-primary", Button)
            primary.active_effect_duration = 0

            assert app.screen is screen
            assert screen.query_one("#runtime-trial-recipe", Select).value == RECIPE
            assert not screen.query_one("#runtime-trial-root", Input).display
            recipes.assert_called_once_with(install, scope, candidate.result.identifier)
            inspect.assert_called_once_with(
                install, scope, candidate.result.identifier, RECIPE, root
            )
            assert str(primary.label) == "Copy preparation preview"
            copied.assert_not_called()
            assert await pilot.click(primary)
            copied.assert_called_once_with(shlex.join(prepare))

            await pilot.click("#runtime-trial-refresh")
            await until(lambda: str(primary.label) == "Copy verification command")
            await pilot.pause()
            assert shlex.join(verify) in str(detail.content)
            assert await pilot.click(primary)
            assert copied.call_args.args == (shlex.join(verify),)

            app.post_message(events.AppFocus())
            await until(lambda: str(primary.label) == "Copy adoption command")
            await pilot.pause()
            assert copied.call_count == 2
            assert await pilot.click(primary)
            assert copied.call_args.args == (shlex.join(adopt),)

    asyncio.run(scenario())


def test_completed_build_checks_only_the_recipe_selected_from_multiple_matches(
    candidate: InstalledCandidate, monkeypatch: pytest.MonkeyPatch
) -> None:
    scope = jobs.BuildScope(candidate.source, candidate.prefix)
    root = candidate.models
    inspect = Mock(return_value=TrialHandoff("Ready to verify"))
    monkeypatch.setattr(trial_ui, "inspect_trial_handoff", inspect)
    monkeypatch.setattr(trial_ui, "data_home", lambda: root)
    app = SilentApp()

    async def scenario() -> None:
        async with app.run_test(size=(60, 20)):
            screen = RuntimeJobsScreen(scope, candidate.result.identifier)
            await app.push_screen(screen)
            chooser = screen.query_one("#runtime-trial-recipe", Select)
            status = screen.query_one("#runtime-trial-status", Static)
            await until(lambda: "Choose a recipe" in str(status.content))
            assert chooser.display
            assert chooser.value is Select.NULL
            inspect.assert_not_called()

            chooser.value = RECIPES[-1]
            await until(lambda: inspect.called)

            inspect.assert_called_once_with(
                candidate.prefix / "app", scope, candidate.result.identifier, RECIPES[-1], root
            )

    asyncio.run(scenario())


@pytest.mark.parametrize("after_discovery", [False, True])
def test_completed_build_offers_fresh_setup_when_installation_commit_changed(
    candidate: InstalledCandidate, after_discovery: bool
) -> None:
    scope = jobs.BuildScope(candidate.source, candidate.prefix)
    stamp = candidate.prefix / "app" / "VERSION"
    fields = json.loads(stamp.read_text())
    fields["repo_commit"] = "f" * 40
    if not after_discovery:
        stamp.write_text(json.dumps(fields))
    assert all((candidate.prefix / "app" / "recipes" / recipe).is_dir() for recipe in RECIPES)
    app = SilentApp()
    returned = Mock()

    async def scenario() -> None:
        async with app.run_test(size=(60, 20)) as pilot:
            screen = RuntimeJobsScreen(scope, candidate.result.identifier)
            await app.push_screen(screen, returned)
            detail = screen.query_one("#runtime-trial-status", Static)
            if after_discovery:
                await until(lambda: "Choose a recipe" in str(detail.content))
                stamp.write_text(json.dumps(fields))
                screen.query_one("#runtime-trial-recipe", Select).value = RECIPE
            await until(lambda: "Verification blocked" in str(detail.content))
            await pilot.pause()
            recovery = screen.query_one("#runtime-trial-primary", Button)

            assert "different source commit" in str(detail.content)
            assert not screen.query_one("#runtime-trial-recipe", Select).display
            assert str(recovery.label) == "Open build setup"
            assert await pilot.click(recovery)
            await until(lambda: app.screen is not screen)
            plan, _ = jobs.read_runtime_build(scope, candidate.result.identifier)
            assert returned.call_args.args[0].release == plan.release

    asyncio.run(scenario())


@pytest.mark.parametrize("error", [None, ValueError("Invalid recipe configuration")])
def test_completed_build_distinguishes_no_matches_from_inspection_failure(
    candidate: InstalledCandidate, monkeypatch: pytest.MonkeyPatch, error: ValueError | None
) -> None:
    scope = jobs.BuildScope(candidate.source, candidate.prefix)
    recipes = Mock(return_value=(), side_effect=error)
    monkeypatch.setattr(trial_ui, "trial_recipes", recipes)
    app = SilentApp()

    async def scenario() -> None:
        async with app.run_test(size=(60, 20)) as pilot:
            screen = RuntimeJobsScreen(scope, candidate.result.identifier)
            await app.push_screen(screen)
            detail = screen.query_one("#runtime-trial-status", Static)
            expected = "Verification blocked" if error else "No installed recipes use"
            await until(lambda: expected in str(detail.content))
            await pilot.pause()
            primary = screen.query_one("#runtime-trial-primary", Button)

            assert not screen.query_one("#runtime-trial-recipe", Select).display
            assert primary.display is (error is None)
            if error is None:
                assert str(primary.label) == "Browse recipes"
                assert await pilot.click(primary)

    asyncio.run(scenario())


def test_completed_build_ignores_inspection_for_a_data_root_changed_during_the_check(
    candidate: InstalledCandidate, monkeypatch: pytest.MonkeyPatch
) -> None:
    scope = jobs.BuildScope(candidate.source, candidate.prefix)
    changed = candidate.models / "other root"
    started, finish = threading.Event(), threading.Event()

    def inspect(
        _app: Path, _scope: jobs.BuildScope, _job: str, _recipe: str, models: Path
    ) -> TrialHandoff:
        if models == changed:
            return TrialHandoff("Checking the other root completed")
        started.set()
        assert finish.wait(timeout=5)
        return TrialHandoff("Stale verified result", adopt_command=("llm-recipes", "adopt"))

    monkeypatch.setattr(trial_ui, "trial_recipes", lambda *_: (RECIPE,))
    monkeypatch.setattr(trial_ui, "inspect_trial_handoff", inspect)
    monkeypatch.setattr(trial_ui, "data_home", lambda: candidate.models)
    app = SilentApp()

    async def scenario() -> None:
        async with app.run_test(size=(60, 20)) as pilot:
            screen = RuntimeJobsScreen(scope, candidate.result.identifier)
            await app.push_screen(screen)
            try:
                await until(started.is_set)
                await pilot.pause()
                assert await pilot.click("#runtime-trial-change-root")
                editor = screen.query_one("#runtime-trial-root", Input)
                editor.value = str(changed)
                await pilot.press("enter")
                detail = screen.query_one("#runtime-trial-status", Static)
                await until(lambda: "other root completed" in str(detail.content))
            finally:
                finish.set()
            await app.workers.wait_for_complete()

            assert "Stale verified result" not in str(detail.content)
            assert not screen.query_one("#runtime-trial-primary", Button).display

    asyncio.run(scenario())


def test_returning_to_dashboard_does_not_discard_an_unsubmitted_data_root(
    candidate: InstalledCandidate, monkeypatch: pytest.MonkeyPatch
) -> None:
    scope = jobs.BuildScope(candidate.source, candidate.prefix)
    changed = candidate.models / "other root"
    inspect = Mock(return_value=TrialHandoff("Ready", verify_command=("llm-recipes", "attach")))
    monkeypatch.setattr(trial_ui, "trial_recipes", lambda *_: (RECIPE,))
    monkeypatch.setattr(trial_ui, "inspect_trial_handoff", inspect)
    monkeypatch.setattr(trial_ui, "data_home", lambda: candidate.models)
    app = SilentApp()

    async def scenario() -> None:
        async with app.run_test(size=(60, 20)) as pilot:
            screen = RuntimeJobsScreen(scope, candidate.result.identifier)
            await app.push_screen(screen)
            primary = screen.query_one("#runtime-trial-primary", Button)
            await until(lambda: primary.display)
            await pilot.pause()
            assert await pilot.click(primary)
            assert await pilot.click("#runtime-trial-change-root")
            editor = screen.query_one("#runtime-trial-root", Input)
            editor.value = str(changed)

            app.post_message(events.AppFocus())
            await pilot.pause()

            assert editor.display
            assert editor.value == str(changed)
            assert inspect.call_count == 1
            await pilot.press("enter")
            await until(lambda: inspect.call_count == 2)
            assert inspect.call_args.args[-1] == changed

    asyncio.run(scenario())
