import asyncio
from dataclasses import replace
from threading import Event

import pytest
from textual.widgets import OptionList, Static

from llm_recipes.application.contracts import Job, JobState, Progress, Row, Snapshot, Workspace
from llm_recipes.domain.contracts import Problem, Reason, Review, Step
from llm_recipes.tui.app import LauncherApp
from tests.contracts.fakes import Approvals
from tests.contracts.test_interfaces import Inventory
from tests.tui.shell.test_shell import PRINCIPAL, check_bar, rendered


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


def test_cancel_refuses_a_job_that_finishes_while_more_is_open() -> None:
    async def run() -> None:
        jobs = Jobs()
        app = LauncherApp(jobs, operations=jobs)
        async with app.run_test(size=(80, 24)) as pilot:
            await pilot.press("alt+5", "enter", "ctrl+o")
            menu = app.screen.query_one(OptionList)
            menu.highlighted = menu.get_option_index("job.cancel")
            jobs.job = replace(jobs.job, state=JobState.SUCCEEDED, revision=8, actions=())

            await pilot.press("enter")
            await app.workers.wait_for_complete()
            await pilot.pause()

            assert app.screen.id == "job"
            assert "Succeeded" in rendered(app)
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
            await pilot.press("alt+5", "enter", "u")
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
            await pilot.press("alt+5", "enter")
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
            await pilot.press("alt+5")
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
            assert "8s" in rendered(reopened)
            assert reopened.screen.id == "job"
            assert jobs.commands == [("resume", "job1", 7)]

    asyncio.run(run())


def test_cancel_confirms_exact_revision_and_keeps_uncertain_effects_visible() -> None:
    async def run() -> None:
        jobs = Jobs()
        app = LauncherApp(jobs, operations=jobs)
        async with app.run_test(size=(80, 24)) as pilot:
            await pilot.press("alt+5", "enter", "c")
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
            await pilot.press("alt+5", "enter")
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
            await pilot.press("alt+5", "enter", "r", "u", "c")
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
                await pilot.press("alt+5", "enter")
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
