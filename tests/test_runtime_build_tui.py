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
from runtime_build_tui import RuntimeBuildReview, RuntimeBuildView, RuntimeJobsScreen
from test_runtime_build_jobs import IMAGE_ID, DockerBuild
from test_runtime_build_plan import runtime_checkout as runtime_checkout
from test_tui import INSTANCE_RECORD, RECIPE, SilentApp
from textual import events
from textual.containers import VerticalScroll
from textual.screen import ModalScreen
from textual.widgets import (
    Button,
    Collapsible,
    DataTable,
    Input,
    RichLog,
    Select,
    Static,
    TabbedContent,
)
from textual.widgets.select import InvalidSelectValueError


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
            assert app.query_one(TabbedContent).active == "dashboard-jobs"
            await pilot.press("escape")
            assert len(app.screen_stack) == 1
            assert app.query_one(TabbedContent).active == "runtimes"
            forbidden.assert_not_called()

    asyncio.run(scenario())


def test_build_only_builds_exact_reviewed_release_with_empty_library(
    app: SilentApp, runtime_checkout: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    fake = DockerBuild()
    lookup = Mock(side_effect=AssertionError("pinned planning must not contact upstream"))
    monkeypatch.setattr(builds, "plan_latest_build", lookup)
    real_run = jobs.run_runtime_build

    def jobs_execute(
        scope: jobs.BuildScope, identifier: str, *, expected_job: jobs.BuildJob
    ) -> jobs.BuildJob:
        return real_run(
            scope, identifier, expected_job=expected_job, run=fake.run, capture=fake.capture
        )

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
            assert await pilot.click("#runtime-build-pinned")
            await until(lambda: isinstance(app.screen, RuntimeBuildReview))
            summary = app.screen.query_one("#runtime-preview-summary", Static)
            review = app.screen.query_one("#runtime-review", Static)
            assert f"Candidate: comfyui/{release}" in str(summary.content)
            assert release in str(review.content)
            assert "@sha256:" in str(review.content)
            assert "requires_gpu_or_models" in str(review.content)
            assert not prefix.exists()
            run.assert_not_called()

            assert await pilot.click("#runtime-review-back")
            run.assert_not_called()
            assert await pilot.click("#runtime-build-pinned")
            await until(lambda: isinstance(app.screen, RuntimeBuildReview))
            approval = app.screen.query_one("#runtime-build", Button)
            assert str(approval.label) == "Build only"
            assert await pilot.click(approval)
            await until(lambda: bool(fake.commands))
            await app.workers.wait_for_complete()
            scope, identifier = run.call_args.args
            plan, job = jobs.read_runtime_build(scope, identifier)
            assert scope == jobs.BuildScope(runtime_checkout, prefix)
            assert plan.release == release
            assert not plan.latest
            assert job.image_id == IMAGE_ID
            assert app.screen is app.screen_stack[0]
            assert "succeeded" in str(app.query_one("#runtime-status", Static).content)
            lookup.assert_not_called()
            run.assert_called_once()

    asyncio.run(scenario())


def test_runtime_job_device_check_requires_a_separate_approval_at_small_size(
    app: SilentApp, runtime_checkout: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import runtime_candidate_device as device
    from docker_endpoint import DockerEngine
    from test_runtime_build_jobs import approval as approve_build

    scope, plan, pending = approve_build(runtime_checkout)
    fake = DockerBuild()
    job = jobs.run_runtime_build(scope, pending.identifier, run=fake.run, capture=fake.capture)
    assert job.attempt is not None
    review = device.CandidateDeviceReview(
        scope,
        job.identifier,
        job.attempt,
        IMAGE_ID,
        job.plan_sha256,
        plan.family,
        plan.release,
        DockerEngine("unix:///tmp/test-candidate.sock", interactive=False),
        "cpu-fixture-daemon",
    )
    preview = Mock(return_value=review)
    execute = Mock(return_value=0)
    monkeypatch.setattr(device, "review_candidate_device_check", preview)
    monkeypatch.setattr(device, "run_candidate_device_check", execute)

    async def scenario() -> None:
        async with app.run_test(size=(60, 20)) as pilot:
            details = RuntimeJobsScreen(scope, selected=job.identifier)
            await app.push_screen(details)
            build_status = details.query_one("#runtime-job-status", Static)
            await until(lambda: "Image built" in str(build_status.content))
            preview.assert_not_called()
            execute.assert_not_called()
            await pilot.pause()

            assert await pilot.click("#runtime-job-device")
            button = app.screen.query_one("#candidate-device-run", Button)
            await until(lambda: not button.disabled)
            preview.assert_called_once_with(scope, job.identifier, job.attempt)
            execute.assert_not_called()
            assert IMAGE_ID in str(app.screen.query_one("#candidate-device-review", Static).content)
            assert await pilot.click(button)
            status = app.screen.query_one("#candidate-device-status", Static)
            await until(lambda: "passed" in str(status.content))
            execute.assert_called_once_with(review)
            assert len(fake.commands) == 1

    asyncio.run(scenario())


def test_runtime_job_retry_can_finish_after_closing_details(
    app: SilentApp, runtime_checkout: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from test_runtime_build_jobs import approval as approve_build

    scope, _, job = approve_build(runtime_checkout)
    started = threading.Event()
    release = threading.Event()
    builder = DockerBuild(exit_code=3)
    execute = jobs.run_runtime_build

    def run(
        scope: jobs.BuildScope, identifier: str, *, expected_job: jobs.BuildJob
    ) -> jobs.BuildJob:
        started.set()
        assert release.wait(6)
        return execute(scope, identifier, expected_job=expected_job, run=builder.run)

    monkeypatch.setattr(jobs, "run_runtime_build", run)

    async def scenario() -> None:
        async with app.run_test(size=(60, 20)) as pilot:
            details = RuntimeJobsScreen(scope, selected=job.identifier)
            await app.push_screen(details)
            retry = details.query_one("#runtime-job-retry", Button)
            await until(lambda: retry.display and not retry.disabled)
            await pilot.pause()
            assert await pilot.click(retry)
            try:
                await until(started.is_set)
                assert await pilot.click("#runtime-job-close")
                await until(lambda: not details.children)
            finally:
                release.set()
            await app.workers.wait_for_complete()
            assert app.screen is app.screen_stack[0]

    asyncio.run(scenario())
    assert jobs.runtime_build_status(scope, job.identifier).state == "failed"


def test_build_and_test_records_exact_batch_before_building_after_one_approval(
    app: SilentApp, runtime_checkout: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import candidate_test_picker as picker
    import runtime_build_tui as ui
    import runtime_candidate_tests as candidate
    from candidate_tests_tui import CandidateTestScreen
    from recipe_library import CatalogEntry, LibraryObservation
    from textual.widgets import SelectionList

    chosen = "selected-recipe"
    monkeypatch.setattr(
        picker,
        "observe_library",
        lambda *args, **kwargs: LibraryObservation(
            (chosen,), {chosen: CatalogEntry(replace(RECIPE, name=chosen))}
        ),
    )
    monkeypatch.setattr(
        candidate,
        "review_candidate_test_plan",
        lambda plan, identifiers, root: candidate.CandidateTestReview(
            jobs.BuildScope(runtime_checkout, plan.prefix),
            plan.family,
            plan.release,
            plan.fingerprint,
            builds.TrialInstallation(plan.source.commit, "installed"),
            root,
            (1, 2),
            tuple(candidate.CandidateRecipeTest(name, "on", "cpu", (), ()) for name in identifiers),
            None,
        ),
    )
    order: list[str] = []
    fake = DockerBuild()
    real_build = jobs.run_runtime_build

    def record(review: candidate.CandidateTestReview, *, identifier: str) -> object:
        order.append("approve")
        plan, _ = jobs.read_runtime_build(review.scope, identifier)
        assert plan.fingerprint == review.plan_sha256
        assert [recipe.recipe_id for recipe in review.recipes] == [chosen]
        assert review.data_root == runtime_checkout.parent
        return object()

    def build(
        scope: jobs.BuildScope, identifier: str, *, expected_job: jobs.BuildJob
    ) -> jobs.BuildJob:
        order.append("build")
        return real_build(
            scope, identifier, expected_job=expected_job, run=fake.run, capture=fake.capture
        )

    def run(_: object, *, noninteractive: bool) -> candidate.CandidateTestResult:
        order.append("test")
        assert noninteractive
        return candidate.CandidateTestResult(
            None, (candidate.CandidateTestOutcome(chosen, "failed"),)
        )

    monkeypatch.setattr(ui, "approve_candidate_tests", record)
    monkeypatch.setattr(jobs, "run_runtime_build", build)
    monkeypatch.setattr(ui, "run_candidate_tests", run)

    async def scenario() -> None:
        async with app.run_test(size=(60, 20)) as pilot:
            enter_runtimes(app)
            app.query_one("#runtime-family", Select).value = "strata"
            await pilot.pause()
            app.query_one("#runtime-build-pinned", Button).focus()
            await pilot.press("enter")
            await until(lambda: isinstance(app.screen, RuntimeBuildReview))
            assert isinstance(app.screen, CandidateTestScreen)
            assert app.screen.query_one("#runtime-build", Button).is_on_screen
            choices = app.screen.query_one(SelectionList)
            await until(lambda: choices.option_count > 0)
            choices.select(chosen)
            app.screen.query_one("#candidate-data-root", Input).value = str(runtime_checkout.parent)
            await pilot.pause()
            assert choices.is_on_screen
            approve = app.screen.query_one("#candidate-approve", Button)
            await until(lambda: not approve.disabled)
            assert not order

            assert await pilot.click(approve)
            await until(
                lambda: "Tests passed" in str(app.query_one("#runtime-status", Static).content)
            )
            assert order == ["approve", "build", "test"]
            assert "succeeded" in str(app.query_one("#runtime-status", Static).content)
            assert "0/1" in str(app.query_one("#runtime-status", Static).content)

    asyncio.run(scenario())


def test_build_latest_routes_owned_job_with_reviewed_scope_and_restores_progress(
    app: SilentApp, runtime_checkout: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    prefix = runtime_checkout.parent / "prefix"
    scope = jobs.BuildScope(runtime_checkout, prefix)
    baseline = "v0.2.28-rocm10.2.0-dec8d4292541"
    plan = replace(
        builds.plan_exact_build(runtime_checkout, prefix, "strata", baseline),
        latest=True,
        release="v0.47.0",
        rejected_releases=("v0.48.0: incompatible stack",),
    )
    lookup = Mock(return_value=plan)
    approve_started, record_job = threading.Event(), threading.Event()
    run_started, finish_job = threading.Event(), threading.Event()
    approve = jobs.approve_runtime_build
    run = jobs.run_runtime_build
    fake = DockerBuild()

    def approve_blocked(approved: builds.RuntimeBuildPlan) -> jobs.BuildJob:
        approve_started.set()
        assert record_job.wait(timeout=5)
        return approve(approved)

    def run_blocked(
        scope: jobs.BuildScope, identifier: str, *, expected_job: jobs.BuildJob
    ) -> jobs.BuildJob:
        run_started.set()
        assert finish_job.wait(timeout=5)
        return run(scope, identifier, expected_job=expected_job, run=fake.run, capture=fake.capture)

    record = Mock(side_effect=approve_blocked)
    execute = Mock(side_effect=run_blocked)
    route = Mock()
    monkeypatch.setattr(builds, "plan_latest_build", lookup)
    monkeypatch.setattr(jobs, "approve_runtime_build", record)
    monkeypatch.setattr(jobs, "run_runtime_build", execute)

    async def scenario() -> None:
        async with app.run_test(size=(80, 24)) as pilot:
            enter_runtimes(app)
            await pilot.pause()
            app.query_one("#runtime-family", Select).value = "strata"
            await pilot.pause()
            view = app.query_one(RuntimeBuildView)
            monkeypatch.setattr(view, "_open_build_job", route)
            lookup.assert_not_called()
            assert await pilot.click("#runtime-preview-build")
            await until(lambda: isinstance(app.screen, RuntimeBuildReview))
            summary = str(app.screen.query_one("#runtime-preview-summary", Static).content)
            assert "Latest compatible stable" in summary
            assert f"Baseline: {baseline}" in summary
            assert "Candidate: strata/v0.47.0" in summary
            assert plan.source.commit in summary
            assert "v0.48.0: incompatible stack" in summary
            record.assert_not_called()

            try:
                assert await pilot.click("#runtime-build")
                await until(approve_started.is_set)
                record.assert_called_once_with(plan)
                assert app.screen is app.screen_stack[0]
                assert view.building
                assert app.query_one("#runtime-view-job", Button).disabled
                await app.action_quit()
                assert "running" in str(app.query_one("#status", Static).content)

                tabs = app.query_one(TabbedContent)
                tabs.active = "recipes"
                record_job.set()
                await until(lambda: run_started.is_set() or not view.building)
                assert run_started.is_set(), str(view.query_one("#runtime-status", Static).content)
                assert tabs.active == "recipes"
                assert app.screen is app.screen_stack[0]
                route.assert_not_called()
                tabs.active = "runtimes"
                app.query_one("#runtime-source", Input).value = str(runtime_checkout.parent)
                await pilot.pause()
                _, identifier = execute.call_args.args
                assert await pilot.click("#runtime-view-job")
                route.assert_called_once_with(scope, identifier)
                assert view.building
            finally:
                record_job.set()
                finish_job.set()
            await app.workers.wait_for_complete()

            looked_up = jobs.read_runtime_build(scope, identifier)
            assert looked_up[0] == plan
            assert looked_up[1].image_id == IMAGE_ID
            assert not view.building
            lookup.assert_called_once_with(runtime_checkout, prefix, "strata", baseline)

    asyncio.run(scenario())


def test_build_latest_offers_explicit_pinned_path_after_lookup_failure(
    app: SilentApp, monkeypatch: pytest.MonkeyPatch
) -> None:
    lookup = Mock(side_effect=ValueError("Upstream metadata unavailable"))
    exact = Mock(wraps=builds.plan_exact_build)
    monkeypatch.setattr(builds, "plan_latest_build", lookup)
    monkeypatch.setattr(builds, "plan_exact_build", exact)

    async def scenario() -> None:
        async with app.run_test() as pilot:
            enter_runtimes(app)
            await pilot.pause()
            pinned = app.query_one("#runtime-build-pinned", Button)
            assert not pinned.disabled
            lookup.assert_not_called()
            assert await pilot.click("#runtime-preview-build")
            await app.workers.wait_for_complete()

            assert app.screen is app.screen_stack[0]
            assert "Upstream metadata unavailable" in str(
                app.query_one("#runtime-status", Static).content
            )
            exact.assert_not_called()
            assert await pilot.click(pinned)
            await until(lambda: isinstance(app.screen, RuntimeBuildReview))
            exact.assert_called_once()
            lookup.assert_called_once()

    asyncio.run(scenario())


def test_runtime_family_excludes_radiance_from_candidate_builds(app: SilentApp) -> None:
    async def scenario() -> None:
        async with app.run_test() as pilot:
            enter_runtimes(app)
            await pilot.pause()
            family = app.query_one("#runtime-family", Select)

            with pytest.raises(InvalidSelectValueError):
                family.value = "radiance"

    asyncio.run(scenario())


@pytest.mark.parametrize("size", [(60, 20), (80, 24)])
def test_build_pinned_keeps_review_and_jobs_reachable_in_a_small_terminal(
    app: SilentApp, size: tuple[int, int]
) -> None:
    async def scenario() -> None:
        async with app.run_test(size=size) as pilot:
            enter_runtimes(app)
            await pilot.pause()
            dashboard = app.screen
            primary = app.query_one("#runtime-preview-build", Button)
            assert str(primary.label) == "Build latest…"
            assert primary.variant == "primary"
            trigger = app.query_one("#runtime-build-pinned", Button)
            assert trigger.size.width > 0
            trigger.focus()

            await pilot.press("enter")
            await until(lambda: app.screen is not dashboard)
            await pilot.pause()
            review = app.screen
            scroll = review.query_one("#runtime-preview", VerticalScroll)
            assert scroll.size.height >= 10
            assert scroll.has_focus
            await pilot.press("enter")
            assert app.screen is review
            review.query_one("#runtime-preview-details", Collapsible).collapsed = False
            await pilot.pause()
            assert scroll.max_scroll_y > 0
            assert await pilot.click("#runtime-review-back")
            await until(lambda: app.screen is dashboard)
            assert trigger.has_focus

            await pilot.press("j")
            assert app.query_one(TabbedContent).active == "dashboard-jobs"

    asyncio.run(scenario())


@pytest.mark.parametrize("destination", ["jobs", "focus"])
def test_build_pinned_does_not_steal_focus_when_preview_finishes(
    app: SilentApp, runtime_checkout: Path, monkeypatch: pytest.MonkeyPatch, destination: str
) -> None:
    plan = builds.plan_exact_build(
        runtime_checkout, runtime_checkout.parent / "prefix", "comfyui", "default"
    )
    started, finish = threading.Event(), threading.Event()

    def preview(*_: object) -> builds.RuntimeBuildPlan:
        started.set()
        assert finish.wait(timeout=5)
        return plan

    monkeypatch.setattr(builds, "plan_exact_build", preview)

    async def scenario() -> None:
        async with app.run_test(size=(60, 20)) as pilot:
            enter_runtimes(app)
            await pilot.pause()
            try:
                assert await pilot.click("#runtime-build-pinned")
                await until(started.is_set)
                focus = app.query_one("#runtime-family", Select)
                if destination == "jobs":
                    await pilot.press("j")
                    assert app.query_one(TabbedContent).active == "dashboard-jobs"
                else:
                    focus.focus()
                    await until(lambda: focus.has_focus)
                current_screen = app.screen
            finally:
                finish.set()
            await app.workers.wait_for_complete()

            assert app.screen is current_screen
            if destination == "jobs":
                await pilot.press("escape")
            else:
                assert focus.has_focus
            assert not app.query_one("#runtime-build-pinned", Button).disabled

    asyncio.run(scenario())


@pytest.mark.parametrize("preview_while_blurred", [True, False])
def test_runtime_review_restores_keyboard_focus_when_the_terminal_regains_focus(
    app: SilentApp, preview_while_blurred: bool
) -> None:
    async def scenario() -> None:
        async with app.run_test(size=(60, 20)) as pilot:
            enter_runtimes(app)
            await pilot.pause()
            dashboard = app.screen

            async def blur() -> None:
                app.post_message(events.AppBlur())
                await until(lambda: not app.app_focus)

            if preview_while_blurred:
                await blur()
            assert await pilot.click("#runtime-build-pinned")
            await until(lambda: app.screen is not dashboard)
            await pilot.pause()
            target: Button | VerticalScroll
            if preview_while_blurred:
                target = app.screen.query_one("#runtime-preview", VerticalScroll)
            else:
                target = app.screen.query_one("#runtime-review-back", Button)
                target.focus()
                await until(lambda: target.has_focus)
                await blur()
            assert not target.has_focus

            app.post_message(events.AppFocus())
            await pilot.pause()

            assert target.has_focus

    asyncio.run(scenario())


@pytest.mark.parametrize("phase", ["lookup", "review"])
def test_build_latest_rejects_stale_approval_when_source_changes_back(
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
            app.query_one("#runtime-release", Select).value = "default"
            await pilot.pause()
            lookup.assert_not_called()
            await pilot.click("#runtime-preview-build")
            await until(started.is_set)
            lookup.assert_called_once_with(
                runtime_checkout, runtime_checkout.parent / "prefix", "comfyui", "default"
            )
            if phase != "lookup":
                release.set()
                await until(lambda: app.screen is not app.screen_stack[0])
                await pilot.pause()
            source.value = str(runtime_checkout.parent)
            source.value = str(runtime_checkout)
            if phase == "review":
                await pilot.click("#runtime-build")
            else:
                release.set()
                await app.workers.wait_for_complete()
            assert len(app.screen_stack) == 1
            approve.assert_not_called()

    try:
        asyncio.run(scenario())
    finally:
        release.set()


def test_build_only_rejects_approval_when_review_was_covered(
    app: SilentApp, monkeypatch: pytest.MonkeyPatch
) -> None:
    approve = Mock(side_effect=AssertionError("a superseded review cannot authorize a build"))
    monkeypatch.setattr(jobs, "approve_runtime_build", approve)

    async def scenario() -> None:
        async with app.run_test() as pilot:
            enter_runtimes(app)
            await pilot.pause()
            assert await pilot.click("#runtime-build-pinned")
            await until(lambda: isinstance(app.screen, RuntimeBuildReview))
            review = app.screen

            await app.push_screen(ModalScreen[None]())
            await app.pop_screen()
            assert app.screen is review
            assert await pilot.click("#runtime-build")

            assert app.screen is app.screen_stack[0]
            approve.assert_not_called()

    asyncio.run(scenario())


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
    path = interrupted.attempt_directory(scope) / "build.log"
    lines = "".join(f"Output {index}\n" for index in range(70)) + "builder stopped\n"
    path.write_text(lines)
    other_source = runtime_checkout.parent / "other"
    recover = jobs.reconcile_runtime_build
    reconcile = Mock(
        side_effect=lambda scope, identifier, **kwargs: recover(
            scope, identifier, capture=fake.capture, **kwargs
        )
    )
    cancel = Mock(wraps=jobs.cancel_runtime_build)
    monkeypatch.setattr(jobs, "cancel_runtime_build", cancel)
    monkeypatch.setattr(jobs, "reconcile_runtime_build", reconcile)
    run = jobs.run_runtime_build
    retried = DockerBuild()
    retry = Mock(
        side_effect=lambda *args, **kwargs: run(
            *args, **kwargs, run=retried.run, capture=retried.capture
        )
    )
    upstream = Mock(side_effect=AssertionError("Retry must not resolve upstream"))
    monkeypatch.setattr(jobs, "run_runtime_build", retry)
    monkeypatch.setattr(builds, "plan_latest_build", upstream)

    async def scenario() -> None:
        async with app.run_test(size=(120, 42)) as pilot:
            enter_runtimes(app)
            await pilot.pause()
            await pilot.press("j")
            await until(lambda: not app.query_one("#jobs-history-open", Button).disabled)
            assert await pilot.click("#jobs-history-open")
            assert isinstance(app.screen, RuntimeJobsScreen)
            status = app.screen.query_one("#runtime-job-status", Static)
            await until(lambda: "running" in str(status.content))
            assert not app.screen.query_one("#runtime-trial-primary", Button).display
            assert interrupted.attempt is not None
            assert interrupted.attempt[:8] in str(status.content)
            log = app.screen.query_one(RichLog)
            assert any("builder stopped" in line.text for line in log.lines)
            log.scroll_to(y=7, animate=False, immediate=True)
            assert log.scroll_y == 7

            path.write_text(lines + "Later output\n")
            assert await pilot.click("#runtime-job-refresh")
            await until(lambda: any("Later output" in line.text for line in log.lines))
            assert log.scroll_y == 7
            cancel.assert_not_called()
            reconcile.assert_not_called()
            await pilot.click("#runtime-job-cancel")
            await until(lambda: "Cancellation requested" in str(status.content))
            cancel.assert_called_once_with(
                scope, pending.identifier, expected_attempt=interrupted.attempt
            )
            await pilot.click("#runtime-job-reconcile")
            await until(lambda: "cancelled" in str(status.content))
            reconcile.assert_called_once_with(
                scope, pending.identifier, expected_attempt=interrupted.attempt
            )
            cancelled = jobs.runtime_build_status(scope, pending.identifier)
            retry.assert_not_called()
            assert await pilot.click("#runtime-job-retry")
            await until(lambda: "Image built" in str(status.content))
            retry.assert_called_once_with(scope, pending.identifier, expected_job=cancelled)
            assert len(retried.commands) == 1
            upstream.assert_not_called()
            await pilot.press("escape")
            app.query_one("#runtime-source", Input).value = str(other_source)
            await pilot.pause()
            assert app.query_one(TabbedContent).active == "dashboard-jobs"
            status = app.query_one("#jobs-history-status", Static)
            await until(lambda: "No jobs found" in str(status.content))

            scope_note = app.query_one("#jobs-history-scope", Static)
            assert f"Checkout: {other_source}" in str(scope_note.tooltip)
            assert f"Installation: {prefix}" in str(scope_note.tooltip)

    asyncio.run(scenario())


@pytest.mark.parametrize("snapshot", ["app", "app.prev"])
def test_runtime_jobs_require_an_active_installation_and_an_explicit_checkout(
    runtime_checkout: Path, monkeypatch: pytest.MonkeyPatch, snapshot: str
) -> None:
    prefix = runtime_checkout.parent / "installed"
    application = prefix / snapshot
    application.mkdir(parents=True)
    monkeypatch.setattr(tui, "ROOT", application)
    list_jobs = Mock(return_value=[])
    monkeypatch.setattr("jobs_tui.list_runtime_builds", list_jobs)
    app = SilentApp()

    async def scenario() -> None:
        async with app.run_test(size=(80, 24)) as pilot:
            enter_runtimes(app)
            await pilot.pause()
            source = app.query_one("#runtime-source", Input)
            assert source.value == ""
            await pilot.press("j")
            assert app.query_one(TabbedContent).active == "dashboard-jobs"
            list_jobs.assert_not_called()
            await pilot.press("escape")

            source.value = str(runtime_checkout)
            await pilot.pause()
            await pilot.press("j")
            assert app.query_one(TabbedContent).active == "dashboard-jobs"
            if snapshot == "app":
                await until(lambda: list_jobs.called)
                assert all(
                    call.args == (jobs.BuildScope(runtime_checkout, prefix),)
                    for call in list_jobs.call_args_list
                )
            else:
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
