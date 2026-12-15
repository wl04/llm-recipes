"""Headless checks of verification in the completed runtime build view."""

import asyncio
import json
import sys
import threading
from pathlib import Path
from unittest.mock import Mock

import pytest
import runtime_build_jobs as jobs
import runtime_trial_tui as trial_ui
from preparation_tui import PreparationScreen
from runtime_build_tui import RuntimeJobsScreen
from runtime_trial_run_tui import RuntimeTrialRunScreen, start_trial_process
from runtime_trial_status import TrialHandoff, TrialImageReview
from test_runtime_build_jobs import IMAGE_ID
from test_runtime_build_tui import until
from test_runtime_trial_cli import RECIPES, InstalledCandidate
from test_runtime_trial_cli import candidate as candidate
from test_runtime_trial_cli import runtime_checkout as runtime_checkout
from test_tui import SilentApp
from textual import events
from textual.widgets import Button, Input, Select, Static

RECIPE = RECIPES[0]


@pytest.mark.parametrize("size", [(60, 20), (80, 24)])
@pytest.mark.parametrize("updated_installation", [False, True])
def test_completed_build_shows_one_scoped_next_action_as_verification_progresses(
    candidate: InstalledCandidate,
    monkeypatch: pytest.MonkeyPatch,
    size: tuple[int, int],
    updated_installation: bool,
) -> None:
    scope = jobs.BuildScope(candidate.source, candidate.prefix)
    root = candidate.models
    install = candidate.prefix / "app"
    exe = str(candidate.prefix / "bin/llm-recipes")
    options = {"verification-stamp": "b" * 64} if updated_installation else {}
    verify = (exe, *candidate.command(RECIPE, "attach", **options))
    adopt = (exe, *candidate.command(RECIPE, "adopt", **options))
    image = TrialImageReview(IMAGE_ID, "c" * 40) if updated_installation else None
    prepare = (exe, "prepare", RECIPE, "--models", str(root), "--dry-run")
    inspect = Mock(
        side_effect=[
            TrialHandoff(
                "Image built — not verified",
                ("CPU vision projector missing",),
                verify,
                prepare_command=prepare,
                blockers=("Missing CPU projector source", "Missing local MTP cache"),
                data_root=root,
            ),
            TrialHandoff(
                "Ready to verify", verify_command=verify, data_root=root, existing_image=image
            ),
            TrialHandoff(
                "Verified, not adopted", adopt_command=adopt, data_root=root, existing_image=image
            ),
            TrialHandoff("Adopted locally"),
        ]
    )
    recipes = Mock(return_value=(RECIPE,))
    monkeypatch.setattr(trial_ui, "data_home", lambda: root)
    monkeypatch.setattr(trial_ui, "trial_recipes", recipes)
    monkeypatch.setattr(trial_ui, "inspect_trial_handoff", inspect)
    app = SilentApp()
    copied = Mock(side_effect=AssertionError("the workflow must not require a clipboard"))
    monkeypatch.setattr(app, "copy_to_clipboard", copied)
    started: list[tuple[str, ...]] = []

    async def start(argv: tuple[str, ...]) -> asyncio.subprocess.Process:
        started.append(argv)
        return await asyncio.create_subprocess_exec(
            sys.executable, "-u", "-c", "print('Trial test output')", stdout=asyncio.subprocess.PIPE
        )

    monkeypatch.setattr("runtime_trial_run_tui.start_trial_process", start)
    preview = Mock(side_effect=ValueError("Test preview"))
    monkeypatch.setattr("preparation_tui.plan_recipe_preparation", preview)

    async def scenario() -> None:
        async with app.run_test(size=size) as pilot:
            screen = RuntimeJobsScreen(scope, candidate.result.identifier)
            await app.push_screen(screen)
            await open_recovery(screen)
            primary = screen.query_one("#runtime-trial-primary", Button)
            await until(lambda: str(primary.label) == "Review preparation")
            await pilot.pause()

            assert screen.query_one("#runtime-trial-recipe", Select).value == RECIPE
            recipes.assert_called_once_with(install, scope, candidate.result.identifier)
            inspect.assert_called_once_with(
                install, scope, candidate.result.identifier, RECIPE, root
            )
            blockers = screen.query_one("#runtime-trial-blockers", Static)
            assert "Missing CPU projector source" in str(blockers.content)
            assert "Missing local MTP cache" in str(blockers.content)
            assert str(root) not in str(blockers.content)
            assert not await pilot.click("#runtime-trial-error")

            assert await pilot.click(primary)
            await until(lambda: app.screen is not screen)
            await pilot.pause()
            preparation = app.screen
            assert isinstance(preparation, PreparationScreen)
            assert preparation.query_one("#prep-root", Input).value == str(root)
            await until(lambda: not preparation.busy)
            await pilot.pause()
            assert await pilot.click("#prep-close")
            verify_label = "Verify existing image" if updated_installation else "Verify recipe"
            await until(lambda: str(primary.label) == verify_label)
            await pilot.pause()

            assert await pilot.click(primary)
            await until(lambda: isinstance(app.screen, RuntimeTrialRunScreen))
            await pilot.pause()
            assert started == []
            if image is not None:
                review = app.screen.query_one("#runtime-trial-run-image", Static)
                assert IMAGE_ID in str(review.content)
                assert image.launcher_commit[:12] in str(review.content)
            assert await pilot.click("#runtime-trial-run-confirm")
            run_screen = app.screen
            status = run_screen.query_one("#runtime-trial-run-status", Static)
            await until(lambda: "Finished" in str(status.content))
            assert started == [verify]
            await pilot.press("escape")
            await until(lambda: str(primary.label) == "Use for this recipe")
            await pilot.pause()

            assert await pilot.click(primary)
            await until(lambda: isinstance(app.screen, RuntimeTrialRunScreen))
            await pilot.pause()
            await pilot.press("enter")
            assert started == [verify]
            await until(lambda: app.screen is screen)
            await pilot.pause()
            assert await pilot.click(primary)
            await until(lambda: isinstance(app.screen, RuntimeTrialRunScreen))
            await pilot.pause()
            assert await pilot.click("#runtime-trial-run-confirm")
            status = app.screen.query_one("#runtime-trial-run-status", Static)
            await until(lambda: "Finished" in str(status.content))
            assert started == [verify, adopt]
            await pilot.press("escape")
            result = screen.query_one("#runtime-trial-status", Static)
            await until(lambda: str(result.content) == "Adopted locally")
            assert not primary.display
            copied.assert_not_called()

    asyncio.run(scenario())


def test_trial_process_uses_noninteractive_mode_and_combines_output() -> None:
    async def scenario() -> None:
        script = "import sys; print(sys.argv[1:]); print(repr(sys.stdin.read()), file=sys.stderr)"

        process = await start_trial_process((sys.executable, "-c", script, "attach"))
        output, _ = await asyncio.wait_for(process.communicate(), timeout=5)

        assert process.returncode == 0
        assert "['--non-interactive', 'attach']" in output.decode()
        assert "''" in output.decode()

    asyncio.run(scenario())


def test_trial_run_keeps_dashboard_open_until_the_verifier_exits(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    children: list[asyncio.subprocess.Process] = []

    async def start(_argv: tuple[str, ...]) -> asyncio.subprocess.Process:
        process = await asyncio.create_subprocess_exec(
            sys.executable,
            "-u",
            "-c",
            "import sys; print('Checking model'); sys.stdin.read(); sys.exit(7)",
            stdin=asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.PIPE,
        )
        children.append(process)
        return process

    monkeypatch.setattr("runtime_trial_run_tui.start_trial_process", start)

    async def scenario() -> None:
        app = SilentApp()
        async with app.run_test(size=(60, 20)) as pilot:
            run = RuntimeTrialRunScreen(
                "resume",
                ("llm-recipes", "resume"),
                "strata/v0.2.30",
                RECIPE,
                "/models",
                lambda: True,
            )
            await app.push_screen(run)
            try:
                assert await pilot.click("#runtime-trial-run-confirm")
                await until(lambda: bool(children))

                await pilot.press("escape", "q", "ctrl+q")

                assert app.screen is run
                assert run.busy
            finally:
                for child in children:
                    assert child.stdin is not None
                    child.stdin.close()
                    await asyncio.wait_for(child.wait(), timeout=5)
            status = run.query_one("#runtime-trial-run-status", Static)
            await until(lambda: "failed (exit 7)" in str(status.content))
            assert not run.busy
            await pilot.press("escape")
            assert app.screen is not run

    asyncio.run(scenario())


def test_preparation_rechecks_scope_when_the_selected_root_alias_moves(
    candidate: InstalledCandidate, monkeypatch: pytest.MonkeyPatch
) -> None:
    original = candidate.models
    replacement = original.parent / "other models"
    replacement.mkdir()
    alias = original.parent / "current models"
    alias.symlink_to(original, target_is_directory=True)
    preview = Mock(side_effect=ValueError("Test preview"))

    def inspect(
        _app: Path, _scope: jobs.BuildScope, _job: str, _recipe: str, root: Path
    ) -> TrialHandoff:
        checked_root = root.resolve(strict=True)
        return TrialHandoff(
            "Not verified",
            verify_command=("llm-recipes", "resume"),
            data_root=checked_root,
        )

    monkeypatch.setattr(trial_ui, "data_home", lambda: alias)
    monkeypatch.setattr(trial_ui, "trial_recipes", lambda *_: (RECIPE,))
    monkeypatch.setattr(trial_ui, "inspect_trial_handoff", inspect)
    monkeypatch.setattr("preparation_tui.plan_recipe_preparation", preview)

    async def scenario() -> None:
        app = SilentApp()
        async with app.run_test(size=(60, 20)) as pilot:
            scope = jobs.BuildScope(candidate.source, candidate.prefix)
            screen = RuntimeJobsScreen(scope, candidate.result.identifier)
            await app.push_screen(screen)
            await open_recovery(screen)
            root_label = screen.query_one("#runtime-trial-root-summary", Static)
            secondary = screen.query_one("#runtime-trial-prepare", Button)
            secondary.active_effect_duration = 0
            await until(lambda: secondary.display)
            await pilot.pause()
            assert str(root_label.content) == str(original)
            alias.unlink()
            alias.symlink_to(replacement, target_is_directory=True)

            assert await pilot.click(secondary)
            await until(lambda: str(root_label.content) == str(replacement))

            assert app.screen is screen
            preview.assert_not_called()
            await pilot.pause()
            assert await pilot.click(secondary)
            await until(lambda: isinstance(app.screen, PreparationScreen))
            assert app.screen.query_one("#prep-root", Input).value == str(replacement)

    asyncio.run(scenario())


async def open_recovery(screen: RuntimeJobsScreen) -> None:
    await until(lambda: screen.query_one("#runtime-job-recovery").is_on_screen)
    screen.query_one("#runtime-job-recovery", Button).press()


def test_open_build_skips_trial_discovery_until_explicit_recovery(
    candidate: InstalledCandidate, monkeypatch: pytest.MonkeyPatch
) -> None:
    scope = jobs.BuildScope(candidate.source, candidate.prefix)
    discover = Mock(return_value=())
    monkeypatch.setattr(trial_ui, "trial_recipes", discover)

    async def scenario() -> None:
        app = SilentApp()
        async with app.run_test(size=(60, 20)) as pilot:
            screen = RuntimeJobsScreen(scope, candidate.result.identifier)
            await app.push_screen(screen)
            await until(lambda: screen.query_one("#runtime-job-candidate-tests").is_on_screen)
            await pilot.pause()
            discover.assert_not_called()

            assert await pilot.click("#runtime-job-recovery")
            await until(lambda: discover.called)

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
            await open_recovery(screen)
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
def test_completed_build_offers_fresh_setup_when_installation_uses_another_checkout(
    candidate: InstalledCandidate, after_discovery: bool
) -> None:
    scope = jobs.BuildScope(candidate.source, candidate.prefix)
    stamp = candidate.prefix / "app" / "VERSION"
    fields = json.loads(stamp.read_text())
    fields["source_checkout"] = str(candidate.source.with_name("different checkout"))
    if not after_discovery:
        stamp.write_text(json.dumps(fields))
    assert all((candidate.prefix / "app" / "recipes" / recipe).is_dir() for recipe in RECIPES)
    app = SilentApp()
    returned = Mock()

    async def scenario() -> None:
        async with app.run_test(size=(60, 20)) as pilot:
            screen = RuntimeJobsScreen(scope, candidate.result.identifier)
            await app.push_screen(screen, returned)
            await open_recovery(screen)
            detail = screen.query_one("#runtime-trial-status", Static)
            if after_discovery:
                await until(lambda: "Choose a recipe" in str(detail.content))
                stamp.write_text(json.dumps(fields))
                screen.query_one("#runtime-trial-recipe", Select).value = RECIPE
            await until(lambda: "Verification blocked" in str(detail.content))
            await pilot.pause()
            recovery = screen.query_one("#runtime-trial-primary", Button)

            assert "different checkout" in str(detail.content)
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
            await open_recovery(screen)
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
        return TrialHandoff(
            "Stale verified result", adopt_command=("llm-recipes", "adopt"), data_root=models
        )

    monkeypatch.setattr(trial_ui, "trial_recipes", lambda *_: (RECIPE,))
    monkeypatch.setattr(trial_ui, "inspect_trial_handoff", inspect)
    monkeypatch.setattr(trial_ui, "data_home", lambda: candidate.models)
    app = SilentApp()

    async def scenario() -> None:
        async with app.run_test(size=(60, 20)) as pilot:
            screen = RuntimeJobsScreen(scope, candidate.result.identifier)
            await app.push_screen(screen)
            await open_recovery(screen)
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
    inspect = Mock(
        return_value=TrialHandoff(
            "Ready", verify_command=("llm-recipes", "attach"), data_root=candidate.models
        )
    )
    monkeypatch.setattr(trial_ui, "trial_recipes", lambda *_: (RECIPE,))
    monkeypatch.setattr(trial_ui, "inspect_trial_handoff", inspect)
    monkeypatch.setattr(trial_ui, "data_home", lambda: candidate.models)
    app = SilentApp()

    async def scenario() -> None:
        async with app.run_test(size=(60, 20)) as pilot:
            screen = RuntimeJobsScreen(scope, candidate.result.identifier)
            await app.push_screen(screen)
            await open_recovery(screen)
            primary = screen.query_one("#runtime-trial-primary", Button)
            await until(lambda: primary.display)
            await pilot.pause()
            app.post_message(events.AppBlur())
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
