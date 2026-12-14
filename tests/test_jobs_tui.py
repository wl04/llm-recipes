import asyncio
import shutil
import threading
from dataclasses import replace
from pathlib import Path

import jobs_tui
import pytest
import runtime_candidate_tests as candidate
from candidate_tests_tui import CandidateTestScreen
from job_archive import ArchivedJob, read_job_archive, save_job_archive
from jobs_tui import JobKey, JobsScope, JobsView, observe_jobs
from preparation_jobs import PreparationSelection, create_job, read_job
from preparation_tui import PreparationJobsScreen
from runtime_build_jobs import BuildJob, BuildScope, run_runtime_build
from runtime_build_plan import TrialInstallation
from runtime_build_tui import RuntimeJobsScreen
from test_preparation_jobs import selection as selection
from test_runtime_build_jobs import DockerBuild, approval
from test_runtime_build_plan import runtime_checkout as runtime_checkout
from textual.app import App, ComposeResult
from textual.widgets import Button, DataTable, Static


class JobsApp(App[None]):
    def __init__(self, scope: JobsScope) -> None:
        super().__init__()
        self.view = JobsView(scope)

    def compose(self) -> ComposeResult:
        yield self.view


def test_observe_jobs_keeps_good_rows_when_history_is_partial(
    runtime_checkout: Path, tmp_path: Path, selection: PreparationSelection
) -> None:
    scope, _, build = approval(runtime_checkout)
    with create_job(scope.prefix, selection, ("download",)) as job:
        preparation = job.record

    corrupt_build = scope.job_directory("b" * 32)
    shutil.copytree(scope.job_directory(build.identifier), corrupt_build)
    (corrupt_build / "record.json").write_text("not a record")
    corrupt_preparation = scope.prefix / "operations/preparation" / ("c" * 32)
    corrupt_preparation.mkdir()
    (corrupt_preparation / "record.json").write_text("not a record")
    elsewhere = JobsScope(scope.prefix, tmp_path / "other-checkout")

    observed = observe_jobs(JobsScope(scope.prefix, scope.checkout))
    observed_elsewhere = observe_jobs(elsewhere)

    assert [row.key for row in observed.rows] == [
        JobKey("build", scope.prefix, scope.checkout, build.identifier),
        JobKey("preparation", scope.prefix, None, preparation.identifier),
    ]
    assert observed.rows[0].created_at == build.created_at
    assert observed.rows[1].created_at == preparation.created_at
    assert len(observed.warnings) == 2
    assert [row.key for row in observed_elsewhere.rows] == [observed.rows[1].key]
    assert observed_elsewhere.warnings == observed.warnings[1:]


def saved_tests(
    runtime_checkout: Path, monkeypatch: pytest.MonkeyPatch, *, exit_code: int
) -> tuple[BuildScope, BuildJob, candidate.CandidateTestBatch]:
    scope, plan, build = approval(runtime_checkout)
    docker = DockerBuild(exit_code=exit_code)
    job = run_runtime_build(scope, build.identifier, run=docker.run, capture=docker.capture)
    attempt = (
        candidate.CandidateTestAttempt(job.identifier, job.attempt, job.image_id)
        if job.attempt and job.image_id
        else None
    )
    review = candidate.CandidateTestReview(
        scope,
        plan.family,
        plan.release,
        plan.fingerprint,
        TrialInstallation(plan.source.commit, "installed"),
        runtime_checkout.parent,
        (1, 2),
        (candidate.CandidateRecipeTest("historical", "on", "cpu", (), ()),),
        None,
    )
    batch = candidate.CandidateTestBatch(
        build.identifier,
        "3" * 32,
        review,
        attempt,
        (candidate.CandidateTestOutcome("historical", "unrun"),),
        ("historical",),
    )
    monkeypatch.setattr(candidate, "candidate_tests_active", lambda *_: False)
    monkeypatch.setattr(candidate, "candidate_recovery_pending", lambda _: False)
    monkeypatch.setattr(candidate, "read_candidate_tests", lambda *_: batch)
    return scope, job, batch


@pytest.mark.parametrize("active", [True, False])
def test_jobs_distinguishes_active_tests_from_unconfirmed_stop(
    runtime_checkout: Path, monkeypatch: pytest.MonkeyPatch, active: bool
) -> None:
    scope, build, saved = saved_tests(runtime_checkout, monkeypatch, exit_code=0)
    batch = replace(
        saved,
        outcomes=(candidate.CandidateTestOutcome("historical", "running"),),
        reconcile_required=True,
        progress=("Repair 1/2: projector",),
    )
    monkeypatch.setattr(candidate, "candidate_recovery_pending", lambda _: True)

    def observe_writer(observed_scope: BuildScope, identifier: str) -> bool:
        assert (observed_scope, identifier) == (scope, build.identifier)
        return active

    monkeypatch.setattr(candidate, "candidate_tests_active", observe_writer)
    monkeypatch.setattr(candidate, "read_candidate_tests", lambda *_: batch)

    rows = observe_jobs(JobsScope(scope.prefix, scope.checkout)).rows

    (tests,) = rows
    assert tests.key == JobKey("build", scope.prefix, scope.checkout, build.identifier)
    assert tests.state == ("running" if active else "needs-recovery")
    if active:
        assert "Repair 1/2" in tests.stage
    assert not tests.is_finished
    assert tests.next_step == ("View tests" if active else "Reconcile tests")


def test_select_job_rejects_candidate_key_without_matching_checkout(tmp_path: Path) -> None:
    key = JobKey("candidate-tests", tmp_path, tmp_path / "source", "a" * 32)

    with pytest.raises(ValueError, match="scope"):
        JobsView(JobsScope(tmp_path, tmp_path / "elsewhere")).select_job(key)
    with pytest.raises(ValueError, match="scope"):
        JobsView(JobsScope(tmp_path)).select_job(replace(key, checkout=None))


@pytest.mark.parametrize("size", [(60, 20), (80, 24)])
def test_jobs_opens_saved_tests_without_loading_the_recipe_picker(
    runtime_checkout: Path, monkeypatch: pytest.MonkeyPatch, size: tuple[int, int]
) -> None:
    import candidate_test_picker as picker

    scope, build, _ = saved_tests(runtime_checkout, monkeypatch, exit_code=1)
    catalog_reads: list[tuple[object, ...]] = []
    monkeypatch.setattr(
        picker, "observe_library", lambda *args, **kwargs: catalog_reads.append(args)
    )
    app = JobsApp(JobsScope(scope.prefix, scope.checkout))

    async def scenario() -> None:
        async with app.run_test(size=size) as pilot:
            await app.workers.wait_for_complete()
            await pilot.pause()
            table = app.query_one(DataTable)
            assert table.row_count == 1
            assert table.get_row_at(0)[1].plain == "Build & test"
            summary = app.query_one("#jobs-history-summary", Static)
            assert "Retry build" in str(summary.content)
            assert "failed" in str(summary.content)
            assert "0/1 passed" in str(summary.content)
            assert app.query_one("#jobs-history-check-finished", Button).disabled
            assert app.query_one("#jobs-history-archive", Button).disabled
            for button in app.query("Button, Checkbox"):
                assert button.region.width > 0
                assert button.region.right <= size[0]
                assert button.region.bottom <= size[1]
            assert await pilot.click("#jobs-history-open")
            await app.workers.wait_for_complete()
            assert isinstance(app.screen, RuntimeJobsScreen)
            await pilot.press("escape")
            await app.workers.wait_for_complete()
            key = JobKey("candidate-tests", scope.prefix, scope.checkout, build.identifier)
            app.view.select_job(key)
            async with asyncio.timeout(5):
                while app.view.selected_job != key:
                    await pilot.pause()
            assert await pilot.click("#jobs-history-open")
            assert isinstance(app.screen, CandidateTestScreen)
            async with asyncio.timeout(5):
                while app.screen.busy:
                    await pilot.pause()
            details = app.screen.query_one("#candidate-review", Static)
            assert "historical: unrun" in str(details.content)
            assert not catalog_reads

    asyncio.run(scenario())


def test_jobs_keeps_archived_tests_visible_when_recovery_evidence_is_unavailable(
    runtime_checkout: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    scope, build, batch = saved_tests(runtime_checkout, monkeypatch, exit_code=0)
    finished = replace(
        batch, outcomes=(candidate.CandidateTestOutcome("historical", "passed"),), pending=()
    )
    monkeypatch.setattr(candidate, "read_candidate_tests", lambda *_: finished)
    tests = JobKey("candidate-tests", scope.prefix, scope.checkout, build.identifier)
    save_job_archive(scope.prefix, {tests.archive_key}, expected=frozenset())

    def unavailable(_: candidate.CandidateTestBatch) -> bool:
        raise PermissionError("data root")

    monkeypatch.setattr(candidate, "candidate_recovery_pending", unavailable)
    app = JobsApp(JobsScope(scope.prefix, scope.checkout))

    async def scenario() -> None:
        async with app.run_test(size=(60, 20)):
            await app.workers.wait_for_complete()

            assert app.query_one(DataTable).row_count == 1
            summary = str(app.query_one("#jobs-history-summary", Static).content)
            assert "Recovery unavailable" in summary
            assert app.query_one("#jobs-history-check-finished", Button).disabled
            assert app.query_one("#jobs-history-archive", Button).disabled

    asyncio.run(scenario())


def test_jobs_archives_finished_pair_without_hiding_new_tests_on_an_archived_build(
    runtime_checkout: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    scope, build, batch = saved_tests(runtime_checkout, monkeypatch, exit_code=0)
    finished = replace(
        batch, outcomes=(candidate.CandidateTestOutcome("historical", "passed"),), pending=()
    )
    monkeypatch.setattr(candidate, "read_candidate_tests", lambda *_: finished)
    key = JobKey("build", scope.prefix, scope.checkout, build.identifier)
    tests = replace(key, kind="candidate-tests")
    save_job_archive(scope.prefix, {key.archive_key}, expected=frozenset())
    app = JobsApp(JobsScope(scope.prefix, scope.checkout))

    async def scenario() -> None:
        async with app.run_test(size=(60, 20)) as pilot:
            await app.workers.wait_for_complete()
            assert app.query_one(DataTable).row_count == 1
            assert await pilot.click("#jobs-history-archive")
            assert await pilot.click("#job-archive-all")
            assert await pilot.click("#job-archive-save")
            await app.workers.wait_for_complete()
            await pilot.pause()

            assert app.query_one(DataTable).row_count == 0
            assert read_job_archive(scope.prefix) == {key.archive_key, tests.archive_key}
            app.view.select_job(key)
            await app.workers.wait_for_complete()
            await pilot.pause()
            assert app.view.selected_job == key
            assert await pilot.click("#jobs-history-other")
            assert isinstance(app.screen, CandidateTestScreen)

    asyncio.run(scenario())


@pytest.mark.parametrize("size", [(60, 20), (80, 24)])
def test_jobs_shows_full_selected_target_when_release_names_share_a_prefix(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, size: tuple[int, int]
) -> None:
    scope = JobsScope(tmp_path)
    targets = ("runtime/long-release-name-alpha", "runtime/long-release-name-beta")
    rows = tuple(
        jobs_tui.JobRow(JobKey("pinned-runtime", tmp_path, None, key * 32), label, "built", None)
        for key, label in zip("ab", targets, strict=True)
    )
    monkeypatch.setattr(jobs_tui, "observe_jobs", lambda _: jobs_tui.JobsObservation(rows, ()))
    app = JobsApp(scope)

    async def scenario() -> None:
        async with app.run_test(size=size) as pilot:
            await app.workers.wait_for_complete()
            app.query_one(DataTable).focus()
            summary = app.query_one("#jobs-history-summary", Static)
            assert targets[0] in str(summary.content)

            await pilot.press("down")

            rendered = "".join(summary.render_line(y).text for y in range(summary.size.height))
            assert targets[1] in rendered
            assert summary.region.bottom < size[1]

    asyncio.run(scenario())


def test_jobs_view_reconciles_interrupted_preparation_without_checkout_or_recipe_library(
    tmp_path: Path, selection: PreparationSelection
) -> None:
    prefix = tmp_path / "prefix"
    with create_job(prefix, selection, ("download",)) as job:
        job.begin_stage("download")
        record, directory = job.record, job.directory
    app = JobsApp(JobsScope(prefix))

    async def scenario() -> None:
        async with app.run_test(size=(60, 20)) as pilot:
            await app.workers.wait_for_complete()
            status = app.query_one("#jobs-history-status", Static)
            assert "checkout" in str(status.content)
            assert app.view.selected_job == JobKey("preparation", prefix, None, record.identifier)

            app.query_one(DataTable).focus()
            await pilot.press("enter")
            await app.workers.wait_for_complete()

            assert isinstance(app.screen, PreparationJobsScreen)
            assert not app.screen.query("#jobs-list")
            detail = app.screen.query_one("#jobs-status", Static)
            assert str(directory) in str(detail.content)
            assert "download: running" in str(detail.content)
            assert await pilot.click("#jobs-recover")
            await app.workers.wait_for_complete()

            assert "Interrupted execution stopped" in str(detail.content)
            assert read_job(directory).state == "failed"

    asyncio.run(scenario())


def test_jobs_view_preserves_selection_on_refresh_without_reusing_id_across_kinds(
    runtime_checkout: Path, selection: PreparationSelection, monkeypatch: pytest.MonkeyPatch
) -> None:
    scope, _, build = approval(runtime_checkout)

    class SameId:
        hex = build.identifier

    monkeypatch.setattr("preparation_jobs.uuid4", SameId)
    with create_job(scope.prefix, selection, ("download",)) as job:
        assert job.record.identifier == build.identifier
    app = JobsApp(JobsScope(scope.prefix, scope.checkout))

    async def scenario() -> None:
        async with app.run_test(size=(80, 24)) as pilot:
            await app.workers.wait_for_complete()
            assert app.view.selected_job == JobKey(
                "build", scope.prefix, scope.checkout, build.identifier
            )
            assert await pilot.click("#jobs-history-open")
            await app.workers.wait_for_complete()
            assert isinstance(app.screen, RuntimeJobsScreen)
            assert not app.screen.query("#runtime-job-picker")
            await pilot.press("escape")
            await app.workers.wait_for_complete()

            table = app.query_one(DataTable)
            table.move_cursor(row=1)
            assert await pilot.click("#jobs-history-refresh")
            await app.workers.wait_for_complete()

            assert app.view.selected_job == JobKey(
                "preparation", scope.prefix, None, build.identifier
            )

    asyncio.run(scenario())


def test_jobs_view_ignores_delayed_history_after_scope_changes(
    tmp_path: Path, selection: PreparationSelection, monkeypatch: pytest.MonkeyPatch
) -> None:
    old_scope = JobsScope(tmp_path / "old-prefix")
    new_scope = JobsScope(tmp_path / "new-prefix")
    with create_job(old_scope.prefix, selection, ("download",)) as job:
        old_record = job.record
    with create_job(new_scope.prefix, selection, ("download",)) as job:
        new_record = job.record
    entered = threading.Event()
    release = threading.Event()

    def observe(scope: JobsScope) -> jobs_tui.JobsObservation:
        if scope == old_scope:
            entered.set()
            assert release.wait(5)
        return observe_jobs(scope)

    monkeypatch.setattr(jobs_tui, "observe_jobs", observe)
    app = JobsApp(old_scope)

    async def scenario() -> None:
        async with app.run_test() as pilot:
            try:
                assert await asyncio.to_thread(entered.wait, 5)
                old_worker = next(iter(app.workers))
                app.view.set_scope(new_scope)
                new_worker = next(worker for worker in app.workers if worker is not old_worker)
                await asyncio.wait_for(new_worker.wait(), 5)
            finally:
                release.set()
            await asyncio.wait_for(old_worker.wait(), 5)
            await pilot.pause()

            assert app.query_one(DataTable).row_count == 1
            assert old_record.identifier != new_record.identifier
            assert app.view.selected_job == JobKey(
                "preparation", new_scope.prefix, None, new_record.identifier
            )

    asyncio.run(scenario())


def test_archive_finished_job_keeps_its_record_and_leaves_unresolved_jobs_visible(
    tmp_path: Path, selection: PreparationSelection
) -> None:
    prefix = tmp_path / "prefix"
    with create_job(prefix, selection, ("download",)) as job:
        job.finish_interrupted(execution_stopped=True, cancelled=True, detail="Cancelled")
        finished, directory = job.record, job.directory
    with create_job(prefix, selection, ("download",)) as job:
        job.begin_stage("download")
        interrupted = job.record
    app = JobsApp(JobsScope(prefix))

    async def scenario() -> None:
        async with app.run_test(size=(60, 20)) as pilot:
            await app.workers.wait_for_complete()
            assert await pilot.click("#jobs-history-archive")
            assert await pilot.click("#job-archive-all")
            assert await pilot.click("#job-archive-save")
            await app.workers.wait_for_complete()
            await pilot.pause()

            table = app.query_one(DataTable)
            assert table.row_count == 1
            assert app.view.selected_job == JobKey(
                "preparation", prefix, None, interrupted.identifier
            )
            assert read_job(directory) == finished

            assert await pilot.click("#jobs-history-archived")
            assert table.row_count == 2

    asyncio.run(scenario())


def test_jobs_cleanup_leaves_scratch_untouched_until_explicit_confirmation(
    runtime_checkout: Path, monkeypatch: pytest.MonkeyPatch, selection: PreparationSelection
) -> None:
    import job_cleanup_tui
    from job_cleanup import CleanupReview, CleanupSelection, apply_job_cleanup

    for directory in runtime_checkout.glob("runtimes/*/container"):
        for path in (directory, *directory.rglob("*")):
            if path.is_dir():
                path.chmod(path.stat().st_mode & ~0o022)
    scope, result, batch = saved_tests(runtime_checkout, monkeypatch, exit_code=0)
    finished = replace(
        batch, outcomes=(candidate.CandidateTestOutcome("historical", "passed"),), pending=()
    )
    monkeypatch.setattr(candidate, "read_candidate_tests", lambda *_: finished)
    key = JobKey("build", scope.prefix, scope.checkout, result.identifier)
    scratch = result.attempt_directory(scope) / "container"

    with create_job(scope.prefix, selection, ("download",)) as preparation:
        preparation.finish_interrupted(execution_stopped=True, cancelled=True, detail="Cancelled")

    def apply(review: CleanupReview, *, confirm_exclusive: bool) -> tuple[str, ...]:
        assert not confirm_exclusive
        assert len(review.items) == 2
        assert CleanupSelection(key, result.attempt) in {item.selection for item in review.items}
        return apply_job_cleanup(review, check_mounts=lambda *_: None)

    monkeypatch.setattr(job_cleanup_tui, "apply_job_cleanup", apply)
    app = JobsApp(JobsScope(scope.prefix, scope.checkout))

    async def scenario() -> None:
        async with app.run_test(size=(60, 20)) as pilot:
            await app.workers.wait_for_complete()
            await pilot.pause()
            assert await pilot.click("#jobs-history-check-finished")
            cleanup = app.query_one("#jobs-history-cleanup", Button)
            assert "(2)" in cleanup.render_line(0).text
            assert app.query_one("#jobs-history-archived").region.right <= 60
            assert await pilot.click("#jobs-history-cleanup")
            await app.workers.wait_for_complete()
            assert scratch.is_dir()

            assert await pilot.click("#job-cleanup-confirm")
            await app.workers.wait_for_complete()

            assert not scratch.exists()
            assert "reviewed cleanup complete" in str(
                app.screen.query_one("#job-cleanup-status", Static).content
            )

    asyncio.run(scenario())


def test_jobs_keeps_archived_build_visible_when_cleanup_needs_recovery(
    runtime_checkout: Path,
) -> None:
    import json

    from build_scratch import SCRATCH_CLEANUP

    scope, _, build = approval(runtime_checkout)
    docker = DockerBuild(exit_code=1)
    result = run_runtime_build(scope, build.identifier, run=docker.run, capture=docker.capture)
    key = ArchivedJob("build", scope.checkout, build.identifier)
    save_job_archive(scope.prefix, {key}, expected=frozenset())
    (result.attempt_directory(scope) / SCRATCH_CLEANUP).write_text(
        json.dumps({"schema": 1, "attempt": result.attempt, "state": "detached"})
    )
    app = JobsApp(JobsScope(scope.prefix, scope.checkout))

    async def scenario() -> None:
        async with app.run_test(size=(80, 24)):
            await app.workers.wait_for_complete()

            assert app.query_one(DataTable).row_count == 1
            assert not app.query_one("#jobs-history-cleanup").disabled
            assert app.query_one("#jobs-history-archive").disabled

    asyncio.run(scenario())
