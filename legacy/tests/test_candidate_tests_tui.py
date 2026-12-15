"""Exercise explicit candidate test approval without starting Docker."""

import asyncio
from contextlib import nullcontext
from dataclasses import replace
from pathlib import Path
from unittest.mock import AsyncMock

import pytest
import runtime_candidate_tests as candidate
from recipe_library import CatalogEntry, LibraryObservation
from runtime_build_jobs import BuildScope
from runtime_build_plan import TrialInstallation, plan_exact_build
from runtime_candidate_tests import CandidateRecipeTest, CandidateTestReview
from test_runtime_build_plan import runtime_checkout as runtime_checkout
from test_tui import RECIPE
from textual.app import App
from textual.widgets import Button, Input, SelectionList


@pytest.mark.parametrize("change", ["data root", "authentication"])
def test_candidate_review_invalidates_approval_when_review_inputs_change(
    change: str, runtime_checkout: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import candidate_test_picker as picker
    import candidate_tests_tui as ui

    prefix = tmp_path / "prefix"
    plan = plan_exact_build(runtime_checkout, prefix, "strata", "default")
    review = CandidateTestReview(
        BuildScope(runtime_checkout, prefix),
        "strata",
        "default",
        plan.fingerprint,
        TrialInstallation(plan.source.commit, "installed"),
        tmp_path,
        (1, 2),
        (CandidateRecipeTest("alpha", "on", "cpu", (), ()),),
        None,
    )
    monkeypatch.setattr(
        picker,
        "observe_library",
        lambda *args, **kwargs: LibraryObservation(
            ("alpha",), {"alpha": CatalogEntry(replace(RECIPE, name="alpha"))}
        ),
    )

    def preview(plan: object, ids: tuple[str, ...], root: Path) -> CandidateTestReview:
        if root != tmp_path:
            raise ValueError("Missing data root")
        return review

    monkeypatch.setattr(candidate, "review_candidate_test_plan", preview)
    monkeypatch.setattr(ui, "refresh_sudo_ticket", lambda: None)
    screen = ui.CandidateTestScreen(plan)
    approved: list[CandidateTestReview | str | None] = []

    async def scenario() -> None:
        app: App[None] = App()
        monkeypatch.setattr(app, "suspend", nullcontext)
        async with app.run_test(size=(60, 20)) as pilot:
            await app.push_screen(screen, approved.append)
            choices = screen.query_one(SelectionList)
            approve = screen.query_one("#candidate-approve", Button)
            async with asyncio.timeout(5):
                while not choices.option_count:
                    await pilot.pause()
            assert approve.disabled
            choices.select("alpha")
            screen.query_one("#candidate-data-root", Input).value = str(tmp_path)
            assert choices.is_on_screen
            async with asyncio.timeout(5):
                while approve.disabled:
                    await pilot.pause()
            assert not approved
            if change == "authentication":
                assert await pilot.click("#candidate-auth")
            else:
                screen.query_one("#candidate-data-root", Input).value = str(tmp_path / "other")
            await pilot.pause()
            assert approve.disabled
            assert not approved

    asyncio.run(scenario())


def test_new_tests_review_binds_saved_batch_and_root_after_success(
    runtime_checkout: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from unittest.mock import Mock

    from candidate_tests_tui import CandidateTestScreen
    from lifecycle_locks import data_root_identity
    from textual.widgets import Static

    prefix = tmp_path / "prefix"
    plan = plan_exact_build(runtime_checkout, prefix, "strata", "default")
    attempt = candidate.CandidateTestAttempt("1" * 32, "2" * 32, "sha256:" + "3" * 64)
    prior = CandidateTestReview(
        BuildScope(runtime_checkout, prefix),
        plan.family,
        plan.release,
        plan.fingerprint,
        TrialInstallation(plan.source.commit, "installed"),
        tmp_path,
        data_root_identity(tmp_path),
        (CandidateRecipeTest("alpha", "on", "cpu", (), ()),),
        attempt,
    )
    outcome = candidate.CandidateTestOutcome("alpha", "passed")
    saved = candidate.CandidateTestBatch(
        attempt.identifier, "4" * 32, prior, attempt, (outcome,), ()
    )
    fresh = replace(prior, recipes=(CandidateRecipeTest("beta", "on", "cpu", (), ()),))
    review = Mock(return_value=fresh)
    monkeypatch.setattr(candidate, "read_candidate_tests", lambda *_: saved)
    monkeypatch.setattr(candidate, "candidate_recovery_pending", lambda _: False)
    monkeypatch.setattr(candidate, "review_candidate_tests", review)
    monkeypatch.setattr(
        "candidate_test_picker.observe_library",
        lambda *a, **kw: LibraryObservation(("beta",), {"beta": CatalogEntry(RECIPE)}),
    )
    monkeypatch.setattr("candidate_tests_tui.inspect_trial_handoff", Mock(side_effect=ValueError))

    async def scenario() -> None:
        app: App[None] = App()
        async with app.run_test(size=(60, 20)) as pilot:
            screen = CandidateTestScreen(plan, existing=attempt)
            await app.push_screen(screen)
            await app.workers.wait_for_complete()
            await pilot.pause()
            assert await pilot.click("#candidate-new")
            await app.workers.wait_for_complete()
            choices = screen.query_one(SelectionList)
            assert not choices.selected
            choices.select("beta")
            async with asyncio.timeout(5):
                while screen.query_one("#candidate-approve", Button).disabled:
                    await pilot.pause()
            review.assert_called_once_with(
                prefix / "app",
                prior.scope,
                attempt.identifier,
                ("beta",),
                tmp_path,
                replace_batch=saved,
            )
            text = str(screen.query_one("#candidate-review", Static).content)
            assert "MTP draft" in text
            assert "beta" in text

    asyncio.run(scenario())


def test_candidate_retry_requires_review_and_keeps_prior_passes_visible(
    runtime_checkout: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import candidate_tests_tui as ui
    from lifecycle_locks import data_root_identity
    from runtime_trial_run_tui import RuntimeTrialRunScreen
    from runtime_trial_status import TrialHandoff
    from textual.widgets import Select, Static

    prefix = tmp_path / "prefix"
    plan = plan_exact_build(runtime_checkout, prefix, "strata", "default")
    scope = BuildScope(runtime_checkout, prefix)
    attempt = candidate.CandidateTestAttempt("1" * 32, "2" * 32, "sha256:" + "3" * 64)
    targets = tuple(CandidateRecipeTest(name, "on", "cpu", (), ()) for name in ("alpha", "beta"))
    review = CandidateTestReview(
        scope,
        plan.family,
        plan.release,
        plan.fingerprint,
        TrialInstallation(plan.source.commit, "installed"),
        tmp_path,
        data_root_identity(tmp_path),
        targets,
        attempt,
    )
    retry_review = replace(review, recipes=targets[1:], retry_of="4" * 32)
    results = (
        candidate.CandidateTestOutcome("alpha", "passed"),
        candidate.CandidateTestOutcome("beta", "failed"),
    )
    batch = candidate.CandidateTestBatch(attempt.identifier, "4" * 32, review, attempt, results, ())
    retry = replace(batch, review=retry_review, pending=("beta",), generation="5" * 32)
    current = batch
    approvals: list[CandidateTestReview] = []

    def approve(reviewed: CandidateTestReview) -> candidate.CandidateTestBatch:
        approvals.append(reviewed)
        return retry

    def run(
        approved: candidate.CandidateTestBatch, *, noninteractive: bool
    ) -> candidate.CandidateTestResult:
        nonlocal current
        assert approved == retry
        assert noninteractive
        current = replace(
            retry, pending=(), outcomes=(*results[:1], replace(results[1], status="passed"))
        )
        return candidate.CandidateTestResult(attempt, current.outcomes)

    monkeypatch.setattr(candidate, "read_candidate_tests", lambda *_: current)
    monkeypatch.setattr(candidate, "review_candidate_test_retry", lambda _: retry_review)
    monkeypatch.setattr(candidate, "approve_candidate_tests", approve)
    monkeypatch.setattr(candidate, "run_candidate_tests", run)
    inspected: list[str] = []
    command = ("llm-recipes", "runtime-trial", "--recipe", "alpha", "adopt")

    def handoff(
        application: Path, selected: BuildScope, job: str, recipe: str, root: Path
    ) -> TrialHandoff:
        assert (application, selected, job, root) == (
            prefix / "app",
            scope,
            attempt.identifier,
            tmp_path,
        )
        inspected.append(recipe)
        if recipe != "alpha":
            return TrialHandoff(
                "Verified on a different installation",
                data_root=tmp_path,
                adopt_command=command,
                verification_current=True,
                installation=TrialInstallation(plan.source.commit, "reinstalled"),
            )
        return TrialHandoff(
            "Current",
            data_root=tmp_path,
            adopt_command=command,
            verification_current=True,
            installation=review.installation,
        )

    monkeypatch.setattr(candidate, "candidate_recovery_pending", lambda _: False)
    monkeypatch.setattr(ui, "inspect_trial_handoff", handoff)
    spawn = AsyncMock(side_effect=AssertionError("Stale approval must not start adoption"))
    monkeypatch.setattr("runtime_trial_run_tui.start_trial_process", spawn)
    screen = ui.CandidateTestScreen(plan, existing=attempt)

    async def scenario() -> None:
        nonlocal current
        app: App[None] = App()
        async with app.run_test(size=(60, 20)) as pilot:
            await app.push_screen(screen)
            retry_button = screen.query_one("#candidate-preview", Button)
            async with asyncio.timeout(5):
                while retry_button.disabled:
                    await pilot.pause()
            details = screen.query_one("#candidate-review", Static)
            assert "alpha: passed" in str(details.content)
            assert "beta: failed" in str(details.content)
            assert await pilot.click(retry_button)
            approve_button = screen.query_one("#candidate-approve", Button)
            async with asyncio.timeout(5):
                while approve_button.disabled:
                    await pilot.pause()
            assert not approvals

            assert await pilot.click(approve_button)
            async with asyncio.timeout(5):
                while "beta: passed" not in str(details.content):
                    await pilot.pause()
            assert approvals == [retry_review]
            assert "alpha: passed" in str(details.content)

            assert inspected == ["alpha", "alpha", "beta"]
            assert screen.query_one("#candidate-adoption-recipe", Select).value == "alpha"
            assert await pilot.click("#candidate-use")
            adoption = app.screen
            assert isinstance(adoption, RuntimeTrialRunScreen)
            assert (adoption.operation, adoption.recipe, adoption.models, adoption.argv) == (
                "adopt",
                "alpha",
                str(tmp_path),
                (
                    *command[:-1],
                    "--adoption-scope",
                    attempt.attempt,
                    review.installation.stamp,
                    *map(str, review.data_root_identity),
                    "adopt",
                ),
            )
            assert not adoption.busy

            current = replace(current, generation="6" * 32)
            assert await pilot.click("#runtime-trial-run-confirm")
            status = adoption.query_one("#runtime-trial-run-status", Static)
            async with asyncio.timeout(5):
                while "changed" not in str(status.content):
                    await pilot.pause()
            spawn.assert_not_called()
            assert await pilot.click("#runtime-trial-run-close")
            assert app.screen is screen

    asyncio.run(scenario())


def test_candidate_reconcile_publishes_evidence_without_resuming_tests(
    runtime_checkout: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from candidate_tests_tui import CandidateTestScreen
    from textual.widgets import Static

    prefix = tmp_path / "prefix"
    plan = plan_exact_build(runtime_checkout, prefix, "strata", "default")
    scope = BuildScope(runtime_checkout, prefix)
    attempt = candidate.CandidateTestAttempt("1" * 32, "2" * 32, "sha256:" + "3" * 64)
    review = CandidateTestReview(
        scope,
        plan.family,
        plan.release,
        plan.fingerprint,
        TrialInstallation(plan.source.commit, "installed"),
        tmp_path,
        (1, 2),
        (CandidateRecipeTest("alpha", "on", "cpu", (), ()),),
        attempt,
    )
    outcome = candidate.CandidateTestOutcome("alpha", "running")
    interrupted = candidate.CandidateTestBatch(
        attempt.identifier,
        "4" * 32,
        review,
        attempt,
        (outcome,),
        ("alpha",),
        reconcile_required=True,
    )
    current = interrupted
    reconciled: list[candidate.CandidateTestBatch] = []

    def reconcile(batch: candidate.CandidateTestBatch) -> candidate.CandidateTestBatch:
        nonlocal current
        reconciled.append(batch)
        current = replace(
            batch,
            outcomes=(replace(outcome, status="failed"),),
            pending=(),
            reconcile_required=False,
        )
        return current

    def forbidden(*_args: object, **_kwargs: object) -> None:
        pytest.fail("Reconciliation must not run a test")

    monkeypatch.setattr(candidate, "read_candidate_tests", lambda *_: current)
    monkeypatch.setattr(candidate, "reconcile_candidate_tests", reconcile)
    monkeypatch.setattr(candidate, "run_candidate_tests", forbidden)
    screen = CandidateTestScreen(plan, existing=attempt)

    async def scenario() -> None:
        app: App[None] = App()
        async with app.run_test(size=(60, 20)) as pilot:
            await app.push_screen(screen)
            async with asyncio.timeout(5):
                while screen.busy:
                    await pilot.pause()
            assert not screen.query_one("#candidate-continue", Button).display
            assert not reconciled

            assert await pilot.click("#candidate-reconcile")
            async with asyncio.timeout(5):
                while screen.busy:
                    await pilot.pause()
            assert reconciled == [interrupted]
            assert "alpha: failed" in str(screen.query_one("#candidate-review", Static).content)
            assert screen.query_one("#candidate-approve", Button).disabled

    asyncio.run(scenario())


def test_candidate_progress_can_close_while_app_finishes_the_approved_tests(
    runtime_checkout: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from threading import Event

    from candidate_tests_tui import CandidateTestScreen
    from job_progress_tui import owned_jobs_active
    from lifecycle_locks import data_root_identity
    from textual.widgets import Static

    prefix = tmp_path / "prefix"
    plan = plan_exact_build(runtime_checkout, prefix, "strata", "default")
    scope = BuildScope(runtime_checkout, prefix)
    attempt = candidate.CandidateTestAttempt("1" * 32, "2" * 32, "sha256:" + "3" * 64)
    reviewed = CandidateTestReview(
        scope,
        plan.family,
        plan.release,
        plan.fingerprint,
        TrialInstallation(plan.source.commit, "installed"),
        tmp_path,
        data_root_identity(tmp_path),
        (CandidateRecipeTest("alpha", "on", "cpu", (), ()),),
        attempt,
    )
    outcome = candidate.CandidateTestOutcome("alpha", "unrun")
    saved = candidate.CandidateTestBatch(
        attempt.identifier, "4" * 32, reviewed, attempt, (outcome,), ("alpha",)
    )
    current = saved
    started, finish = Event(), Event()

    def run(
        batch: candidate.CandidateTestBatch, *, noninteractive: bool
    ) -> candidate.CandidateTestResult:
        nonlocal current
        assert batch == saved
        assert noninteractive
        started.set()
        assert finish.wait(6)
        current = replace(saved, pending=(), outcomes=(replace(outcome, status="passed"),))
        return candidate.CandidateTestResult(attempt, current.outcomes)

    monkeypatch.setattr(candidate, "read_candidate_tests", lambda *_: current)
    monkeypatch.setattr(candidate, "run_candidate_tests", run)
    monkeypatch.setattr(candidate, "candidate_recovery_pending", lambda _: False)
    monkeypatch.setattr(
        candidate, "candidate_tests_active", lambda *_: started.is_set() and current == saved
    )

    async def scenario() -> None:
        app: App[None] = App()
        async with app.run_test(size=(60, 20)) as pilot:
            screen = CandidateTestScreen(plan, existing=attempt)
            await app.push_screen(screen)
            await app.workers.wait_for_complete()
            await pilot.pause()
            assert await pilot.click("#candidate-continue")
            try:
                async with asyncio.timeout(5):
                    while not started.is_set():
                        await pilot.pause()
                assert owned_jobs_active(app)
                assert await pilot.click("#candidate-back")
                assert screen not in app.screen_stack
                reopened = CandidateTestScreen(
                    plan, existing=attempt, identifier=attempt.identifier
                )
                await app.push_screen(reopened)
                status = reopened.query_one("#candidate-status", Static)
                async with asyncio.timeout(5):
                    while "Approved tests are running" not in str(status.content):
                        await pilot.pause()
                assert reopened.query_one("#candidate-continue", Button).disabled
            finally:
                finish.set()
            await app.workers.wait_for_complete()
            results = reopened.query_one("#candidate-review", Static)
            async with asyncio.timeout(5):
                while "alpha: passed" not in str(results.content):
                    await pilot.pause()

    asyncio.run(scenario())
    assert current.outcomes[0].status == "passed"
