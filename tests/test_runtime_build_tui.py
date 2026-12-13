"""Headless runtime dashboard tests using tracked inputs and a fake Docker build."""

import asyncio
import json
import threading
from collections.abc import Callable
from dataclasses import replace
from pathlib import Path
from unittest.mock import Mock

import install
import paths
import pytest
import runtime_build_jobs as jobs
import runtime_build_plan as builds
import tui
from runtime_build_tui import RuntimeJobsScreen
from test_runtime_build_jobs import IMAGE_ID, DockerBuild
from test_runtime_build_plan import runtime_checkout as runtime_checkout
from test_tui import INSTANCE_RECORD, RECIPE, SilentApp
from textual.containers import VerticalScroll
from textual.widgets import Button, DataTable, Input, RichLog, Select, Static, TabbedContent


@pytest.fixture
def app(runtime_checkout: Path, monkeypatch: pytest.MonkeyPatch) -> SilentApp:
    monkeypatch.setattr(tui, "ROOT", runtime_checkout)
    monkeypatch.setenv(paths.RUNTIME_PREFIX_ENV, str(runtime_checkout.parent / "prefix"))
    return SilentApp()


async def until(predicate: Callable[[], bool]) -> None:
    async with asyncio.timeout(5):
        while not predicate():
            await asyncio.sleep(0.01)


def enter_runtimes(app: SilentApp) -> None:
    app.query_one(TabbedContent).active = "runtimes"


def test_runtime_source_defaults_to_the_checkout_used_for_installation(
    runtime_checkout: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    application = runtime_checkout.parent / "custom-prefix/app"
    install.build_snapshot(runtime_checkout, application)
    monkeypatch.setattr(tui, "ROOT", application)
    forbidden = Mock(side_effect=AssertionError("opening Runtimes must not resolve a build"))
    monkeypatch.setattr(builds, "source_identity", forbidden)
    monkeypatch.setattr(builds, "plan_latest_build", forbidden)

    async def scenario() -> None:
        app = SilentApp()
        async with app.run_test() as pilot:
            enter_runtimes(app)
            await pilot.pause()

            source = app.query_one("#runtime-source", Input)
            assert source.value == str(runtime_checkout)
            assert not source.disabled
            forbidden.assert_not_called()

    asyncio.run(scenario())


@pytest.mark.parametrize("metadata", ["invalid", "relative", "missing", "redirected"])
def test_runtime_source_stays_blank_when_the_recorded_checkout_is_unusable(
    metadata: str, runtime_checkout: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    application = runtime_checkout.parent / "prefix/app"
    application.mkdir(parents=True)
    checkout = runtime_checkout.parent / "alias"
    checkout.symlink_to(runtime_checkout, target_is_directory=True)
    values = {
        "relative": "source",
        "missing": str(application.parent / "gone"),
        "redirected": str(checkout),
    }
    (application / "VERSION").write_text(
        "not JSON" if metadata == "invalid" else json.dumps({"source_checkout": values[metadata]})
    )
    monkeypatch.setattr(tui, "ROOT", application)

    async def scenario() -> None:
        app = SilentApp()
        async with app.run_test() as pilot:
            enter_runtimes(app)
            await pilot.pause()

            source = app.query_one("#runtime-source", Input)
            assert source.value == ""
            assert not source.disabled

    asyncio.run(scenario())


def test_runtime_navigation_does_not_execute_actions_when_other_tabs_have_selections(
    app: SilentApp, monkeypatch: pytest.MonkeyPatch
) -> None:
    forbidden = Mock(side_effect=AssertionError("navigation must not do any work"))
    monkeypatch.setattr(builds, "plan_exact_build", forbidden)
    monkeypatch.setattr(builds, "plan_latest_build", forbidden)
    monkeypatch.setattr(jobs, "run_runtime_build", forbidden)
    monkeypatch.setattr(app, "stop_instance", forbidden)

    async def scenario() -> None:
        async with app.run_test(size=(120, 40)) as pilot:
            app._fill_recipes({RECIPE.name: RECIPE})
            app._fill_instances([INSTANCE_RECORD])
            enter_runtimes(app)
            await pilot.pause()
            app.query_one("#runtime-family", Select).value = "strata"
            await pilot.press("s", "d", "p", "R", "c", "x", "l", "j")
            assert app.screen.query_one("#runtime-jobs-list", Select)
            await pilot.press("escape")
            assert len(app.screen_stack) == 1
            assert app.query_one(TabbedContent).active == "runtimes"
            forbidden.assert_not_called()

    asyncio.run(scenario())


def test_runtime_approval_builds_exact_reviewed_release_without_a_recipe(
    app: SilentApp, runtime_checkout: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    fake = DockerBuild()
    real_run = jobs.run_runtime_build

    def jobs_execute(scope: jobs.BuildScope, identifier: str) -> jobs.BuildJob:
        return real_run(scope, identifier, run=fake.run, capture=fake.capture)

    run = Mock(side_effect=jobs_execute)
    monkeypatch.setattr(jobs, "run_runtime_build", run)
    release = "v0.46.0-rocm10.2.0-torch2.15.0"
    prefix = runtime_checkout.parent / "prefix"

    async def scenario() -> None:
        async with app.run_test(size=(120, 42)) as pilot:
            enter_runtimes(app)
            await pilot.pause()
            assert app.query_one("#recipe-table", DataTable).row_count == 0
            app.query_one("#runtime-release", Select).value = release
            await pilot.click("#runtime-preview-build")
            review = app.query_one("#runtime-review", Static)
            await until(lambda: "held_components" in str(review.content))
            assert release in str(review.content)
            assert "@sha256:" in str(review.content)
            assert "requires_gpu_or_models" in str(review.content)
            assert not prefix.exists()
            run.assert_not_called()

            await pilot.click("#runtime-build")
            await pilot.click("#runtime-confirm-cancel")
            run.assert_not_called()
            await pilot.click("#runtime-build")
            await pilot.click("#runtime-confirm-build")
            await until(lambda: bool(fake.commands))
            await app.workers.wait_for_complete()
            scope, identifier = run.call_args.args
            plan, job = jobs.read_runtime_build(scope, identifier)
            assert scope == jobs.BuildScope(runtime_checkout, prefix)
            assert plan.release == release
            assert not plan.latest
            assert job.image_id == IMAGE_ID
            status = app.screen.query_one("#runtime-job-status", Static)
            await until(lambda: "Image built" in str(status.content))
            details = app.screen.query_one("#runtime-job-details", Static)
            assert IMAGE_ID in str(details.content)
            verification = app.screen.query_one("#runtime-trial-status", Static)
            await until(lambda: "Verification blocked" in str(verification.content))
            assert "no launcher installation" in str(verification.content)

    asyncio.run(scenario())


@pytest.mark.parametrize("size", [(60, 20), (80, 24)])
def test_runtime_setup_keeps_preview_and_jobs_reachable_in_a_small_terminal(
    app: SilentApp, size: tuple[int, int]
) -> None:
    async def scenario() -> None:
        async with app.run_test(size=size) as pilot:
            enter_runtimes(app)
            await pilot.pause()
            preview = app.query_one("#runtime-preview", VerticalScroll)
            assert preview.size.height >= 6

            assert await pilot.click("#runtime-preview-build")
            review = app.query_one("#runtime-review", Static)
            await until(lambda: "plan_sha256" in str(review.content))
            await pilot.pause()
            assert await pilot.click("#runtime-build")
            assert await pilot.click("#runtime-confirm-cancel")
            assert await pilot.click("#runtime-jobs")
            assert isinstance(app.screen, RuntimeJobsScreen)

    asyncio.run(scenario())


@pytest.mark.parametrize("phase", ["lookup", "confirmation"])
def test_runtime_approval_rejects_a_changed_source_even_when_changed_back(
    app: SilentApp, runtime_checkout: Path, monkeypatch: pytest.MonkeyPatch, phase: str
) -> None:
    started, release = threading.Event(), threading.Event()
    plan = builds.plan_exact_build(
        runtime_checkout, runtime_checkout.parent / "prefix", "comfyui", "default"
    )

    def latest(*_: object) -> builds.RuntimeBuildPlan:
        started.set()
        assert release.wait(timeout=5)
        return replace(plan, latest=True)

    approve = Mock(side_effect=AssertionError("stale preview cannot be approved"))
    lookup = Mock(side_effect=latest)
    monkeypatch.setattr(builds, "plan_latest_build", lookup)
    monkeypatch.setattr(jobs, "approve_runtime_build", approve)

    async def scenario() -> None:
        async with app.run_test(size=(120, 42)) as pilot:
            enter_runtimes(app)
            await pilot.pause()
            source = app.query_one("#runtime-source", Input)
            lookup.assert_not_called()
            app.query_one("#runtime-mode", Select).value = "latest"
            await pilot.pause()
            lookup.assert_not_called()
            await pilot.click("#runtime-preview-build")
            await until(started.is_set)
            lookup.assert_called_once_with(
                runtime_checkout, runtime_checkout.parent / "prefix", "comfyui", "default"
            )
            if phase == "confirmation":
                release.set()
                await app.workers.wait_for_complete()
                await pilot.pause()
                assert await pilot.click("#runtime-build")
            source.value = str(runtime_checkout.parent)
            source.value = str(runtime_checkout)
            if phase == "confirmation":
                await pilot.click("#runtime-confirm-build")
            else:
                release.set()
                await app.workers.wait_for_complete()
                assert not app.query_one("#runtime-build", Button).display
                assert len(app.screen_stack) == 1
            approve.assert_not_called()

    try:
        asyncio.run(scenario())
    finally:
        release.set()


def test_runtime_jobs_only_show_and_act_on_jobs_in_the_selected_checkout(
    app: SilentApp, runtime_checkout: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    prefix = runtime_checkout.parent / "prefix"
    scope = jobs.BuildScope(runtime_checkout, prefix)
    plan = builds.plan_exact_build(runtime_checkout, prefix, "strata", "default")
    pending = jobs.approve_runtime_build(plan)
    fake = DockerBuild(interrupt=True)
    with pytest.raises(RuntimeError, match="lost frontend"):
        jobs.run_runtime_build(scope, pending.identifier, run=fake.run, capture=fake.capture)
    interrupted = jobs.runtime_build_status(scope, pending.identifier)
    (interrupted.attempt_directory(scope) / "build.log").write_text("builder stopped\n")
    other_source = runtime_checkout.parent / "other"
    recover = jobs.reconcile_runtime_build
    reconcile = Mock(
        side_effect=lambda scope, identifier: recover(scope, identifier, capture=fake.capture)
    )
    cancel = Mock(wraps=jobs.cancel_runtime_build)
    monkeypatch.setattr(jobs, "cancel_runtime_build", cancel)
    monkeypatch.setattr(jobs, "reconcile_runtime_build", reconcile)

    async def scenario() -> None:
        async with app.run_test(size=(120, 42)) as pilot:
            enter_runtimes(app)
            await pilot.pause()
            await pilot.click("#runtime-jobs")
            current = app.screen.query_one("#runtime-jobs-list", Select)
            status = app.screen.query_one("#runtime-job-status", Static)
            await until(lambda: "running" in str(status.content))
            assert not app.screen.query_one("#runtime-trial-primary", Button).display
            assert current.value == pending.identifier
            log = app.screen.query_one(RichLog)
            assert any("builder stopped" in line.text for line in log.lines)
            cancel.assert_not_called()
            reconcile.assert_not_called()
            await pilot.click("#runtime-job-cancel")
            await until(lambda: "Cancellation requested" in str(status.content))
            cancel.assert_called_once_with(scope, pending.identifier)
            await pilot.click("#runtime-job-reconcile")
            await until(lambda: "cancelled" in str(status.content))
            reconcile.assert_called_once_with(scope, pending.identifier)
            await pilot.press("escape")
            app.query_one("#runtime-source", Input).value = str(other_source)
            await pilot.click("#runtime-jobs")
            status = app.screen.query_one("#runtime-job-status", Static)
            await until(lambda: "No runtime build jobs" in str(status.content))

    asyncio.run(scenario())


@pytest.mark.parametrize("snapshot", ["app", "app.prev"])
def test_runtime_jobs_require_an_active_installation_and_an_explicit_checkout(
    app: SilentApp, runtime_checkout: Path, monkeypatch: pytest.MonkeyPatch, snapshot: str
) -> None:
    prefix = runtime_checkout.parent / "installed"
    application = prefix / snapshot
    application.mkdir(parents=True)
    monkeypatch.setattr(tui, "ROOT", application)
    list_jobs = Mock(return_value=[])
    monkeypatch.setattr(jobs, "list_runtime_builds", list_jobs)

    async def scenario() -> None:
        async with app.run_test(size=(80, 24)) as pilot:
            enter_runtimes(app)
            await pilot.pause()
            source = app.query_one("#runtime-source", Input)
            assert source.value == ""
            await pilot.click("#runtime-jobs")
            assert len(app.screen_stack) == 1
            list_jobs.assert_not_called()

            source.value = str(runtime_checkout)
            await pilot.pause()
            await pilot.press("j")
            if snapshot == "app":
                await until(lambda: list_jobs.called)
                list_jobs.assert_called_once_with(jobs.BuildScope(runtime_checkout, prefix))
            else:
                assert len(app.screen_stack) == 1
                status = app.query_one("#runtime-status", Static)
                assert "installed launcher" in str(status.content)
                list_jobs.assert_not_called()

    asyncio.run(scenario())


def test_runtime_startup_skips_host_inspection_when_the_catalog_is_empty(
    runtime_checkout: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(tui, "ROOT", runtime_checkout)
    monkeypatch.setattr(tui, "load_instances", list)
    host_check = Mock(side_effect=AssertionError("runtime-only startup must not probe the host"))
    monkeypatch.setattr(tui, "inspect_host", host_check)

    async def scenario() -> None:
        app = tui.LlmRecipesApp()
        async with app.run_test() as pilot:
            await pilot.pause()
            await app.workers.wait_for_complete()
            assert app.query_one("#recipe-table", DataTable).row_count == 0
            host_check.assert_not_called()

    asyncio.run(scenario())
