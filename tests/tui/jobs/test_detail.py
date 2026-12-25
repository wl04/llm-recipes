import asyncio
from dataclasses import replace
from pathlib import Path
from threading import Event

import pytest
from textual.events import MouseDown, MouseMove, MouseUp
from textual.widgets import OptionList, Static

from llm_recipes.application.contracts import (
    Job,
    JobState,
    Progress,
    Receipt,
    Row,
    Snapshot,
    Workspace,
)
from llm_recipes.application.models.importing import IMPORT, import_request
from llm_recipes.bootstrap import launcher
from llm_recipes.domain.contracts import Problem, Reason, Review, Step
from llm_recipes.infrastructure.database.jobs import Jobs as Journal
from llm_recipes.tui.app import LauncherApp
from llm_recipes.tui.components.inventory import Target
from llm_recipes.tui.workspaces.jobs.detail import JobDetail
from tests.contracts.fakes import Approvals
from tests.contracts.test_interfaces import Inventory
from tests.models.fixtures import gguf
from tests.tui.navigation import select_workspace
from tests.tui.shell.test_shell import PRINCIPAL, check_bar, rendered
from tests.tui.waits import wait_until


class Jobs(Approvals, Inventory):
    def __init__(self) -> None:
        super().__init__(Snapshot(Workspace.JOBS, "store", "1", 5))
        self.job = Job(
            "job1",
            Review("store", "Build", "Engine", (Step("build", "tag1"),)),
            JobState.QUEUED,
            7,
            (Progress("unstarted"),),
            ("resume_queued", "cancel"),
        )
        self.commands: list[tuple[str, str, int]] = []
        self.inspections: list[str] = []

    def observe(self, scope: Workspace, subject: str = "") -> Snapshot:
        assert not subject
        row = Row(
            "job1",
            str(self.job.revision),
            "Build",
            self.job.state,
            "Engine",
            (("steps", 1), ("attempt", 1), ("completed", 0), ("started_at", None)),
        )
        return replace(self.current, scope=scope, rows=(row,) if scope == Workspace.JOBS else ())

    def inspect_job(self, job_id: str) -> Job:
        self.inspections.append(job_id)
        return self.job

    def resume(self, job_id: str, revision: int) -> Job:
        self.commands.append(("resume", job_id, revision))
        self.job = replace(
            self.job,
            state=JobState.RUNNING,
            revision=8,
            actions=("cancel", "reconcile"),
            progress=(Progress("running", "compiling", 43),),
            started_at=1,
        )
        return self.job

    def cancel(self, job_id: str, revision: int) -> Job:
        self.commands.append(("cancel", job_id, revision))
        self.job = replace(
            self.job,
            state=JobState.CANCELLING,
            revision=9,
            actions=("reconcile",),
            cancel_requested=True,
        )
        return self.job

    def reconcile(self, job_id: str, revision: int) -> Job:
        self.commands.append(("reconcile", job_id, revision))
        raise Problem(Reason.UNCERTAIN, "Owner still active")

    def retry_failed(self, job_id: str, revision: int) -> Review:
        self.commands.append(("retry_failed", job_id, revision))
        return replace(self.job.review, steps=(Step("build", "tag2"),))


@pytest.mark.parametrize("size", PRINCIPAL)
def test_jobs_shows_recorded_elapsed_and_attempt_for_a_completed_operation(
    size: tuple[int, int],
) -> None:
    class CompletedJobs(Jobs):
        def observe(self, scope: Workspace, subject: str = "") -> Snapshot:
            snapshot = super().observe(scope, subject)
            if not snapshot.rows:
                return snapshot
            (row,) = snapshot.rows
            details = (
                ("steps", 2),
                ("completed", 2),
                ("attempt", 3),
                ("started_at", 10),
                ("ended_at", 28),
            )
            return replace(
                snapshot, rows=(replace(row, state=JobState.SUCCEEDED, details=details),)
            )

    async def run() -> None:
        jobs = CompletedJobs()
        app = LauncherApp(jobs, operations=jobs)
        async with app.run_test(size=size) as pilot:
            await select_workspace(pilot, app, Workspace.JOBS)

            text = rendered(app)
            assert "2 of 2 steps" in text
            assert "00:18" in text
            assert "job1" in text
            assert "attempt 3" in text
            assert not jobs.commands

    asyncio.run(run())


def test_jobs_shows_measured_transfer_for_running_import(tmp_path: Path) -> None:
    backend = launcher(None, True, authority=tmp_path / "authority")
    backend.store.initialize()
    source = tmp_path / "model.gguf"
    payload = gguf("transfer")
    source.write_bytes(payload)
    operations = backend.operations(spawn=lambda *_: None)
    review = operations.preview(
        import_request((source,), "copy"), backend.observe(Workspace.MODELS)
    )
    receipt = backend.jobs.admit(review, "measured-transfer")
    assert backend.jobs.claim(receipt.job_id, 1, "worker", review.digest)
    intent = backend.jobs.begin(receipt.job_id, "worker", 0)
    assert intent is not None
    backend.jobs.report_import(intent, review.steps[0], 12)

    async def run() -> None:
        app = LauncherApp(backend, operations=operations)
        async with app.run_test(size=(80, 24)) as pilot:
            await select_workspace(pilot, app, Workspace.JOBS)

            assert f"12 B / {len(payload)} B" in rendered(app)

    asyncio.run(run())


@pytest.mark.parametrize("size", PRINCIPAL)
def test_more_does_not_resume_when_pointer_press_starts_on_refresh(size: tuple[int, int]) -> None:
    async def run() -> None:
        jobs = Jobs()
        build = Step("build", "image", access=("docker",))
        jobs.job = replace(jobs.job, review=replace(jobs.job.review, steps=(build,)))
        app = LauncherApp(
            jobs,
            operations=jobs,
            check_access=lambda job: job,
            run_here=lambda _: pytest.fail("Resume queued job is not Run in this session"),
        )
        async with app.run_test(size=size) as pilot:
            await select_workspace(pilot, app, Workspace.JOBS)
            await pilot.press("enter", "ctrl+o")
            menu = app.screen.query_one(OptionList)
            x = menu.region.x + 2
            refresh_y = menu.region.y + menu.get_option_index("job.refresh")
            resume_y = menu.region.y + menu.get_option_index("job.resume_queued")

            # Post driver events to exercise Textual's click synthesis across rows.
            app.post_message(MouseDown(None, x, refresh_y, 0, 0, 1, False, False, False))
            await pilot.pause()
            app.post_message(
                MouseMove(None, x, resume_y, 0, resume_y - refresh_y, 1, False, False, False)
            )
            release = MouseUp(None, x, resume_y, 0, 0, 1, False, False, False)
            app.post_message(release)
            await pilot.pause()
            await app.workers.wait_for_complete()

            assert not jobs.commands
            assert app.screen.id == "more"

            app.post_message(MouseDown(None, x, resume_y, 0, 0, 1, False, False, False))
            fresh_release = MouseUp(None, x, resume_y, 0, 0, 1, False, False, False)
            fresh_release.time = release.time + 0.1
            app.post_message(fresh_release)
            await pilot.pause()
            await app.workers.wait_for_complete()

            assert jobs.commands == [("resume", "job1", 7)]

    asyncio.run(run())


@pytest.mark.parametrize("size", PRINCIPAL)
def test_cancel_preserves_completed_effects_and_leaves_remaining_step_unstarted(
    tmp_path: Path, size: tuple[int, int]
) -> None:
    backend = launcher(None, True, authority=tmp_path / "authority")
    store = backend.store.initialize()
    steps = (Step("build", "kept"), Step("build", "active"), Step("build", "remaining"))
    review = Review(store, "prepare", "Test operation", steps)
    receipt = backend.jobs.admit(review, "cancel-key")
    job_id = receipt.job_id
    assert backend.jobs.claim(job_id, 1, "worker", review.digest)
    first = backend.jobs.begin(job_id, "worker", 0)
    assert first is not None
    kept = Progress("succeeded", outputs=(("evidence", "kept-effect"),))
    backend.jobs.finish(job_id, "worker", first, kept)
    active = backend.jobs.begin(job_id, "worker", 1)
    assert active is not None

    async def run() -> None:
        app = LauncherApp(backend, operations=backend.operations())
        async with asyncio.timeout(8), app.run_test(size=size) as pilot:
            await select_workspace(pilot, app, Workspace.JOBS)
            await pilot.press("enter", "c", "escape")
            assert not backend.jobs.inspect_job(job_id).cancel_requested

            await pilot.press("c")
            assert await pilot.click("#cancel-confirm", times=2)
            await app.workers.wait_for_complete()
            assert "Cancellation requested" in rendered(app)
            assert "stop not yet confirmed" in rendered(app)
            assert backend.jobs.inspect_job(job_id).state == JobState.CANCELLING

            finished = backend.jobs.finish(job_id, "worker", active, Progress("cancelled"))
            await pilot.press("r", "s")
            await app.workers.wait_for_complete()
            assert "Cancelled" in rendered(app)
            assert "kept-effect" in rendered(app)
            assert finished.progress == (kept, Progress("cancelled"), Progress("unstarted"))

    asyncio.run(run())


@pytest.mark.parametrize("size", PRINCIPAL)
@pytest.mark.parametrize("finishes", [False, True])
def test_cancel_explains_refusal_when_the_journal_revision_changes_at_commit(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, size: tuple[int, int], finishes: bool
) -> None:
    backend = launcher(None, True, authority=tmp_path / "authority")
    store = backend.store.initialize()
    operation = "prepare" if finishes else "runtimes.build"
    review = Review(store, operation, "Test operation", (Step("build", "image"),))
    job_id = backend.jobs.admit(review, "cancel-race").job_id
    assert backend.jobs.claim(job_id, 1, "worker", review.digest)
    cancel = Journal.cancel

    def race(journal: Journal, key: str, revision: int) -> Job:
        assert key == job_id
        begun = journal.begin(key, "worker", 0)
        assert begun is not None
        if finishes:
            journal.finish(key, "worker", begun, Progress("succeeded"))
        return cancel(journal, key, revision)

    monkeypatch.setattr(Journal, "cancel", race)
    expected = (
        "Already finished. No cancellation requested."
        if finishes
        else "Job changed. No cancellation requested."
    )

    async def run() -> None:
        app = LauncherApp(backend, operations=backend.operations())
        async with app.run_test(size=size) as pilot:
            await select_workspace(pilot, app, Workspace.JOBS)
            await pilot.press("enter", "c")
            await wait_until(pilot, lambda: app.screen.id == "cancel", "cancel confirmation")
            assert await pilot.click("#cancel-confirm")
            await wait_until(pilot, lambda: expected in rendered(app), "cancellation refusal")

            job = backend.jobs.inspect_job(job_id)
            assert not job.cancel_requested
            assert job.state == (JobState.SUCCEEDED if finishes else JobState.RUNNING)
            assert f"Revision: {job.revision}" in rendered(app)

    asyncio.run(run())


@pytest.mark.parametrize(
    ("cancel_refused", "cleared"), [(False, False), (True, False), (True, True)]
)
def test_job_detail_retains_receipt_evidence_when_detail_cannot_be_read(
    cancel_refused: bool, cleared: bool
) -> None:
    class ChangedJobs(Jobs):
        def cancel(self, job_id: str, revision: int) -> Job:
            assert (job_id, revision) == (self.job.id, self.job.revision)
            self.available = False
            raise Problem(Reason.CHANGED, "Cancellation not available")

        def inspect_job(self, job_id: str) -> Job:
            if not self.available:
                reason = Reason.MISSING if cleared else Reason.UNAVAILABLE
                raise Problem(reason, "Cannot read the current Job")
            return super().inspect_job(job_id)

        def inspect_submission(self, submission_id: str) -> Receipt | None:
            assert self.receipt is not None
            assert submission_id == self.receipt.submission_id
            return self.receipt

    async def run() -> None:
        jobs = ChangedJobs()
        job = jobs.job
        receipt = Receipt(job.review.store, "original-key", job.review.digest, job.id, 7, "queued")
        jobs.receipt = (
            replace(receipt, history_cleared=True, disposition="succeeded") if cleared else receipt
        )
        jobs.available = cancel_refused
        app = LauncherApp(jobs, operations=jobs)
        async with app.run_test(size=(80, 24)) as pilot:
            assert app.commands is not None
            detail = JobDetail(
                app.reads,
                app.commands,
                Target(receipt.store, receipt.job_id, ""),
                False,
                receipt=receipt,
            )
            await app.push_screen(detail)
            if cancel_refused:
                await wait_until(pilot, lambda: "Queued" in rendered(app), "retained detail")
                await pilot.press("c")
                await wait_until(pilot, lambda: app.screen.id == "cancel", "cancel confirmation")
                assert await pilot.click("#cancel-confirm")
            message = "History cleared" if cleared else "Cannot read the current Job"
            await wait_until(pilot, lambda: message in rendered(app), "receipt or read failure")

            screen = rendered(app)
            assert ("This cancellation request was not recorded." in screen) == cancel_refused
            assert f"Store: {receipt.store}" in screen
            assert f"Submission: {receipt.submission_id}" in screen
            assert f"Job: {receipt.job_id}" in screen
            assert "Cancel job" not in check_bar(app)

    asyncio.run(run())


def test_resume_explains_same_import_continuation_after_reconciliation() -> None:
    jobs = Jobs()
    jobs.job = replace(
        jobs.job,
        state=JobState.BLOCKED,
        review=replace(jobs.job.review, operation=IMPORT),
        actions=("resume_queued", "cancel"),
    )

    async def run() -> None:
        app = LauncherApp(jobs, operations=jobs)
        async with app.run_test() as pilot:
            await select_workspace(pilot, app, Workspace.JOBS)
            await pilot.press("enter")
            assert "Continue this import" in rendered(app)
            assert "Review failed" not in rendered(app)
            await pilot.press("u")
            assert jobs.commands == [("resume", jobs.job.id, 7)]

    asyncio.run(run())


@pytest.mark.parametrize("size", PRINCIPAL)
def test_cancel_explains_refusal_when_only_the_job_revision_changes(size: tuple[int, int]) -> None:
    async def run() -> None:
        jobs = Jobs()
        app = LauncherApp(jobs, operations=jobs)
        async with app.run_test(size=size) as pilot:
            await select_workspace(pilot, app, Workspace.JOBS)
            await pilot.press("enter", "ctrl+o")
            menu = app.screen.query_one(OptionList)
            await pilot.press("home", *(["down"] * menu.get_option_index("job.cancel")))
            jobs.job = replace(jobs.job, revision=8)

            await pilot.press("enter")
            await app.workers.wait_for_complete()
            await pilot.pause()

            assert app.screen.id == "job"
            assert "Job changed before confirmation" in str(
                app.screen.query_one(".status", Static).content
            )
            assert not jobs.commands

            await pilot.press("c")
            await app.workers.wait_for_complete()
            await pilot.pause()

            assert app.screen.id == "cancel"
            assert "Revision: 8" in rendered(app)
            assert not jobs.commands

    asyncio.run(run())


@pytest.mark.parametrize("size", PRINCIPAL)
@pytest.mark.parametrize(
    ("state", "status"),
    [
        (JobState.BLOCKED, "Blocked / check prerequisites"),
        (JobState.UNCERTAIN, "Effects uncertain / reconcile before retry"),
        (JobState.SUCCEEDED, "Succeeded / inspect outputs"),
    ],
)
def test_cancel_preserves_status_when_the_job_state_changes_during_more(
    size: tuple[int, int], state: JobState, status: str
) -> None:
    async def run() -> None:
        jobs = Jobs()
        app = LauncherApp(jobs, operations=jobs)
        async with app.run_test(size=size) as pilot:
            await select_workspace(pilot, app, Workspace.JOBS)
            await pilot.press("enter", "ctrl+o")
            menu = app.screen.query_one(OptionList)
            await pilot.press("home", *(["down"] * menu.get_option_index("job.cancel")))
            jobs.job = replace(jobs.job, state=state, revision=8, actions=())

            await pilot.press("enter")
            await app.workers.wait_for_complete()
            await pilot.pause()

            assert app.screen.id == "job"
            assert str(app.screen.query_one(".status", Static).content) == status
            assert "Job changed before confirmation" in rendered(app)
            if state == JobState.SUCCEEDED:
                assert "Already finished" in rendered(app)
            assert not jobs.commands

    asyncio.run(run())


def test_resume_keeps_the_refusal_in_status_when_the_job_stays_queued() -> None:
    class DeniedJobs(Jobs):
        def resume(self, job_id: str, revision: int) -> Job:
            self.commands.append(("resume", job_id, revision))
            raise Problem(Reason.DENIED, "Resume denied by approval policy")

    async def run() -> None:
        jobs = DeniedJobs()
        app = LauncherApp(jobs, operations=jobs)
        async with app.run_test(size=(80, 24)) as pilot:
            await select_workspace(pilot, app, Workspace.JOBS)
            await pilot.press("enter", "u")
            await app.workers.wait_for_complete()
            await pilot.pause()

            assert jobs.job.state == JobState.QUEUED
            assert jobs.commands == [("resume", "job1", 7)]
            assert "Resume denied by approval policy" in str(
                app.screen.query_one(".status", Static).content
            )

    asyncio.run(run())


@pytest.mark.parametrize("size", PRINCIPAL)
def test_resume_uses_durable_identity_and_displays_progress_after_reopen(
    size: tuple[int, int],
) -> None:
    async def run() -> None:
        jobs = Jobs()
        app = LauncherApp(jobs, operations=jobs)
        async with app.run_test(size=size) as pilot:
            await select_workspace(pilot, app, Workspace.JOBS)
            await pilot.press("enter")
            assert "Resume queued job" in rendered(app)
            check_bar(app)
            await pilot.press("u", "u")
            assert jobs.commands == [("resume", "job1", 7)]
            assert "Resume queued job" not in rendered(app)
            assert "43 / ?" in rendered(app)
            assert "compiling" in rendered(app)
            check_bar(app)
            await pilot.press("escape")
            assert app.tabs.active == "jobs"

        reopened = LauncherApp(jobs, operations=jobs)
        async with reopened.run_test(size=size) as pilot:
            await select_workspace(pilot, reopened, Workspace.JOBS)
            await pilot.click("#shell-job")
            assert "running" in rendered(reopened)
            jobs.job = replace(
                jobs.job,
                state=JobState.SUCCEEDED,
                actions=(),
                revision=9,
                ended_at=9,
                progress=(Progress("succeeded", outputs=(("digest", "exact-output"),)),),
            )
            reopened.poll()
            await reopened.workers.wait_for_complete()
            await pilot.pause()
            before = list(jobs.inspections)
            reopened.poll()
            await pilot.press("u", "c", "s")
            assert jobs.inspections == before
            assert "exact-output" in rendered(reopened)
            assert "Elapsed: 00:08" in rendered(reopened)
            assert reopened.screen.id == "job"
            assert jobs.commands == [("resume", "job1", 7)]

    asyncio.run(run())


def test_cancel_confirms_exact_revision_and_keeps_uncertain_effects_visible() -> None:
    async def run() -> None:
        jobs = Jobs()
        app = LauncherApp(jobs, operations=jobs)
        async with app.run_test(size=(80, 24)) as pilot:
            await select_workspace(pilot, app, Workspace.JOBS)
            await pilot.press("enter", "c")
            assert "job1" in rendered(app)
            assert app.focused is app.screen.query_one("#cancel-back")
            await pilot.press("enter")
            assert not jobs.commands
            await pilot.press("ctrl+o")
            choices = app.screen.query_one(OptionList)
            assert await pilot.click(choices, offset=(2, choices.get_option_index("job.cancel")))
            await pilot.click("#cancel-confirm")
            assert jobs.commands == [("cancel", "job1", 7)]
            assert "cancel_requested" in rendered(app)
            assert "Cancel job" not in rendered(app)
            await pilot.press("ctrl+o")
            choices = app.screen.query_one(OptionList)
            choices.highlighted = choices.get_option_index("job.reconcile")
            await pilot.press("enter")
            await pilot.click("#reconcile-confirm")
            assert jobs.commands[-1] == ("reconcile", "job1", 9)
            assert "Owner still active" in str(app.screen.query_one(".status", Static).content)
            assert "Resume" not in rendered(app)

    asyncio.run(run())


def test_retry_failed_shows_only_backend_preview_without_admitting_any_work() -> None:
    async def run() -> None:
        jobs = Jobs()
        jobs.job = replace(
            jobs.job,
            review=replace(jobs.job.review, steps=(*jobs.job.review.steps, Step("build", "tag2"))),
            state=JobState.FAILED,
            progress=(Progress("succeeded"), Progress("failed")),
            actions=("retry_failed",),
        )
        app = LauncherApp(jobs, operations=jobs)
        async with app.run_test() as pilot:
            await select_workspace(pilot, app, Workspace.JOBS)
            await pilot.press("enter")
            await pilot.click("#job-retry_failed")
            assert jobs.commands == [("retry_failed", "job1", 7)]
            assert "tag2" in rendered(app)
            assert "tag1" not in rendered(app)
            assert jobs.receipt is None

    asyncio.run(run())


@pytest.mark.parametrize("mismatch", ["store", "id", "eligibility"])
def test_resume_refuses_another_authority_or_ineligible_job(mismatch: str) -> None:
    async def run() -> None:
        jobs = Jobs()
        if mismatch == "store":
            jobs.job = replace(jobs.job, review=replace(jobs.job.review, store="other"))
        elif mismatch == "id":
            jobs.job = replace(jobs.job, id="other")
        else:
            jobs.job = replace(jobs.job, actions=())
        app = LauncherApp(jobs, operations=jobs)
        async with app.run_test() as pilot:
            await select_workspace(pilot, app, Workspace.JOBS)
            await pilot.press("enter", "r", "u", "c")
            assert app.screen.id == "job"
            assert "Resume queued job" not in rendered(app)
            assert not jobs.commands

    asyncio.run(run())


class SlowResume(Jobs):
    def __init__(self) -> None:
        super().__init__()
        self.started = Event()
        self.release = Event()

    def resume(self, job_id: str, revision: int) -> Job:
        self.started.set()
        assert self.release.wait(5)
        return super().resume(job_id, revision)


def test_resume_survives_refresh_resize_and_back_without_duplicate_command() -> None:
    async def run() -> None:
        jobs = SlowResume()
        app = LauncherApp(jobs, operations=jobs)
        async with app.run_test() as pilot:
            try:
                await select_workspace(pilot, app, Workspace.JOBS)
                await pilot.press("enter")
                await pilot.click("#job-resume_queued")
                assert await asyncio.to_thread(jobs.started.wait, 2)
                await pilot.press("r", "u")
                await pilot.resize_terminal(60, 20)
                await pilot.press("u", "escape")
                await pilot.resize_terminal(80, 24)
                await pilot.press("escape")
                assert app.tabs.active == "jobs"
            finally:
                jobs.release.set()
            await app.workers.wait_for_complete()
            await pilot.pause()
            assert jobs.commands == [("resume", "job1", 7)]
            assert len(app.screen_stack) == 1

    asyncio.run(run())
