import asyncio
from contextlib import nullcontext
from dataclasses import replace
from pathlib import Path
from threading import Event
from types import SimpleNamespace

import pytest
from textual.widgets import OptionList

from llm_recipes.application.contracts import Job, JobState, Progress, Request, Workspace
from llm_recipes.bootstrap import launcher
from llm_recipes.domain.contracts import Problem, Reason, Review, Step
from llm_recipes.tui.app import LauncherApp
from llm_recipes.tui.workspaces.jobs import detail
from tests.tui.jobs.test_detail import Jobs
from tests.tui.navigation import select_workspace
from tests.tui.shell.test_shell import PRINCIPAL, check_bar, rendered
from tests.tui.waits import wait_until


@pytest.mark.parametrize("compact", [False, True])
def test_quit_requires_a_fresh_decision_when_work_changes_during_confirmation(
    tmp_path: Path,
    compact: bool,
) -> None:
    jobs = Jobs()
    app = LauncherApp(jobs, operations=jobs)

    async def exercise() -> None:
        async with app.run_test(size=(80, 24)) as pilot:
            await app.workers.wait_for_complete()
            if compact:
                await pilot.resize_terminal(40, 12)
            await pilot.press("ctrl+q")
            await app.workers.wait_for_complete()
            assert "job1" in check_bar(app)
            assert "Build" in rendered(app)
            if not compact:
                assert "Esc Stay" in check_bar(app)
                assert "queued" in rendered(app)
                assert "Work will continue" not in rendered(app)
                assert app.focused is app.screen.query_one("#quit-back")
                app.save_screenshot("X12.svg", path=str(tmp_path))

            jobs.job = replace(jobs.job, state=JobState.SUCCEEDED)
            await pilot.click("#quit-confirm")
            await app.workers.wait_for_complete()
            await pilot.pause()

            assert app.is_running
            assert "job1" not in rendered(app)
            assert "changed" in rendered(app)
            assert app.focused is app.screen.query_one("#quit-back")
            assert jobs.commands == []

    asyncio.run(exercise())


@pytest.mark.parametrize("compact", [False, True])
def test_quit_refuses_exit_when_a_session_worker_starts_after_review(compact: bool) -> None:
    jobs = Jobs()
    app = LauncherApp(jobs, operations=jobs)

    async def exercise() -> None:
        async with app.run_test(size=(80, 24)) as pilot:
            await app.workers.wait_for_complete()
            if compact:
                await pilot.resize_terminal(40, 12)
            await pilot.press("ctrl+q")
            await app.workers.wait_for_complete()
            assert app.screen.query_one("#quit-confirm").display
            assert app.commands
            app.commands.session_job = replace(jobs.job, id="job2")

            await pilot.click("#quit-confirm")
            assert app.is_running
            assert not app.screen.query_one("#quit-confirm").display
            assert "Keep the launcher open" in check_bar(app)
            assert "job2" in rendered(app)
            assert jobs.commands == []

    asyncio.run(exercise())


def test_check_access_observes_work_claimed_during_a_failed_probe(tmp_path: Path) -> None:
    backend = launcher(None, True, authority=tmp_path / "authority")
    store = backend.store.initialize()
    review = Review(store, "build image", "Image", (Step("build", "image", access=("docker",)),))
    receipt = backend.jobs.admit(review, "access-race")
    queued = backend.jobs.inspect_job(receipt.job_id)

    def probe(_request: Request) -> Review:
        assert backend.jobs.claim(queued.id, queued.revision, "worker", review.digest)
        raise Problem(Reason.INTERACTIVE, "Docker requires foreground access")

    async def run() -> None:
        operations = replace(backend.operations(), plan=probe)
        app = LauncherApp(
            backend,
            operations=operations,
            check_access=operations.check_docker_job_access,
            run_here=lambda _: pytest.fail("Started another worker"),
            authenticate=lambda: pytest.fail("Prompted after another worker claimed the Job"),
        )
        async with app.run_test(size=(80, 24)) as pilot:
            await select_workspace(pilot, app, Workspace.JOBS)
            await pilot.press("enter", "k")
            await app.workers.wait_for_complete()

            assert "Running" in rendered(app)
            assert "Docker requires foreground access" not in rendered(app)
            assert "Authenticate Docker" not in rendered(app)
            assert backend.jobs.inspect_job(queued.id).state == JobState.RUNNING

    asyncio.run(run())


@pytest.mark.parametrize(
    "outcome", ["resume", "cancel", "denied", "changed", "already-claimed", "claimed-after-grant"]
)
def test_resume_requires_a_separate_authentication_and_run_for_the_same_job(
    monkeypatch: pytest.MonkeyPatch,
    outcome: str,
) -> None:
    jobs = Jobs()
    build = Step("build", "image", access=("docker",))
    jobs.job = replace(jobs.job, review=replace(jobs.job.review, steps=(build,)))
    challenges: list[str] = []

    def check_access(expected: Job) -> Job:
        assert expected.id == "job1"
        if not challenges:
            raise Problem(Reason.INTERACTIVE, "Docker access requires authentication")
        return jobs.job

    def run_here(expected: Job) -> Job:
        assert challenges
        return jobs.resume(expected.id, expected.revision)

    def claim() -> None:
        jobs.job = replace(jobs.job, revision=8, state=JobState.RUNNING, actions=("cancel",))

    def authenticate() -> None:
        challenges.append("challenge")
        if outcome == "cancel":
            raise KeyboardInterrupt
        if outcome == "denied":
            raise Problem(Reason.DENIED, "Authentication denied")
        if outcome == "changed":
            claim()

    app = LauncherApp(
        jobs,
        operations=jobs,
        authenticate=authenticate,
        run_here=run_here,
        check_access=check_access,
    )
    monkeypatch.setattr(app, "suspend", nullcontext)

    async def run() -> None:
        async with app.run_test(size=(80, 24)) as pilot:
            await select_workspace(pilot, app, Workspace.JOBS)
            await pilot.press("enter", "g")
            assert not challenges
            assert "Check session access" in check_bar(app)
            assert "--foreground" not in rendered(app)
            await pilot.press("x", "k", "k")
            await app.workers.wait_for_complete()
            assert "Authenticate Docker" in check_bar(app)
            assert not challenges
            assert not jobs.commands

            auth_button = app.screen.query_one("#job-reauthenticate")
            if outcome == "already-claimed":
                await pilot.press("question_mark")
                claim()
                await pilot.press("escape", "g")
            elif outcome == "resume":
                assert await pilot.click("#job-reauthenticate")
            else:
                if outcome == "cancel":
                    auth_button.focus()
                    await pilot.pause()
                    assert app.focused is auth_button
                await pilot.press("g")
            await app.workers.wait_for_complete()

            assert challenges == ([] if outcome == "already-claimed" else ["challenge"])
            assert not jobs.commands
            if outcome == "resume":
                assert "Docker access checked" in rendered(app)
                assert await pilot.click("#job-run_here")
                await app.workers.wait_for_complete()
                assert jobs.commands == [("resume", "job1", 7)]
            elif outcome == "cancel":
                assert "Authentication cancelled" in rendered(app)
                assert "Check session access" in check_bar(app)
                assert app.focused is app.screen.query_one("#job-back")
            elif outcome == "denied":
                assert "Authentication denied" in rendered(app)
                assert "Check session access" in check_bar(app)
                assert "Authenticate Docker" not in rendered(app)
                assert "Run in this session" not in rendered(app)
                assert jobs.job.state == JobState.QUEUED
                await pilot.press("x", "k")
                await wait_until(
                    pilot, lambda: "Run in this session" in rendered(app), "noninteractive recheck"
                )
                assert challenges == ["challenge"]
                assert not jobs.commands
            elif outcome == "claimed-after-grant":
                assert "Docker access checked" in rendered(app)
                claim()
                app.poll()
                await wait_until(
                    pilot, lambda: "Running / see current step" in rendered(app), "claim"
                )
                assert "Choose Run in this session" not in rendered(app)
            else:
                assert "Running / see current step" in rendered(app)
                assert "Authenticate Docker" not in rendered(app)
            check_bar(app)

    asyncio.run(run())


@pytest.mark.parametrize(
    ("reason", "message"),
    [
        (Reason.UNSUPPORTED, "In-session execution unsupported in this terminal"),
        (Reason.DENIED, "Docker access denied"),
        (Reason.UNAVAILABLE, "Worker launch failed"),
    ],
)
def test_resume_displays_the_refusal_and_leaves_the_job_queued(
    reason: Reason, message: str
) -> None:
    jobs = Jobs()
    build = Step("build", "image", access=("docker",))
    jobs.job = replace(jobs.job, review=replace(jobs.job.review, steps=(build,)))

    def refuse(_: Job) -> Job:
        raise Problem(reason, message)

    app = LauncherApp(jobs, operations=jobs, run_here=refuse, check_access=lambda job: job)

    async def exercise() -> None:
        async with app.run_test(size=(80, 24)) as pilot:
            await select_workspace(pilot, app, Workspace.JOBS)
            await pilot.press("enter", "k", "x")
            await app.workers.wait_for_complete()
            assert message in rendered(app)
            assert "Authenticate Docker" not in rendered(app)
            assert "Check session access" in check_bar(app)
            assert (jobs.job.state, jobs.job.revision) == (JobState.QUEUED, 7)
            assert not jobs.commands

    asyncio.run(exercise())


@pytest.mark.parametrize("compact", [False, True])
def test_resume_keeps_progress_and_quit_guard_across_back_and_resize_while_running(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, compact: bool
) -> None:
    jobs = Jobs()
    steps = (
        Step("register-packaged-bundle", "package"),
        Step("pull-base", "base@example", access=("docker", "network")),
        Step("build-image", "image", access=("docker",)),
    )
    jobs.job = replace(
        jobs.job, review=replace(jobs.job.review, operation="runtimes.build", steps=steps)
    )
    monkeypatch.setattr(detail, "time", SimpleNamespace(time=lambda: 73))
    finish = Event()

    def run_here(expected: Job) -> Job:
        jobs.resume(expected.id, expected.revision)
        jobs.job = replace(
            jobs.job,
            progress=(
                Progress("succeeded"),
                Progress("running", "compiling", 43),
                Progress("unstarted"),
            ),
        )
        assert finish.wait(10)
        jobs.job = replace(
            jobs.job,
            state=JobState.UNCERTAIN,
            revision=10,
            actions=("reconcile",),
            progress=(
                Progress("succeeded"),
                Progress("uncertain", "Stop not confirmed"),
                Progress("unstarted"),
            ),
        )
        return jobs.job

    app = LauncherApp(jobs, operations=jobs, run_here=run_here, check_access=lambda job: job)

    async def exercise() -> None:
        async with app.run_test(size=(80, 24)) as pilot:
            try:
                await select_workspace(pilot, app, Workspace.JOBS)
                await pilot.press("enter", "k", "x", "x")
                await wait_until(pilot, lambda: "compiling" in rendered(app), "running progress")
                assert "Keep the launcher open" in rendered(app)
                assert "Downloading the pinned base" in check_bar(app)
                assert "This session" in rendered(app)
                assert "Transfer size unknown" in rendered(app)
                assert "1 of 3 steps complete" in rendered(app)
                assert "01:12 elapsed" in rendered(app)
                app.save_screenshot("B07.svg", path=str(tmp_path))
                await pilot.press("ctrl+o")
                more = app.screen.query_one(OptionList)
                assert "Disabled: This Job is already running" in rendered(app)
                assert "Disabled: Wait for the in-session Job" in rendered(app)
                more.highlighted = more.get_option_index("job.run_here")
                await pilot.press("enter")
                assert app.screen.id == "more"
                assert await pilot.click(more, offset=(2, more.get_option_index("job.quit")))
                assert app.screen.id == "more"
                assert jobs.commands == [("resume", "job1", 7)]
                await pilot.press("escape")
                await pilot.resize_terminal(79, 24)
                await pilot.press("x", "ctrl+q")
                assert app.screen.id == "compact-quit"
                assert not app.screen.query_one("#quit-confirm").display
                assert "Keep the launcher open" in rendered(app)
                assert "Quit unavailable" in rendered(app)
                assert "Build Engine" in rendered(app)
                assert "job1" in rendered(app)
                assert app.focused is app.screen.query_one("#quit-back")
                await pilot.press("escape")
                await pilot.resize_terminal(80, 24)
                await pilot.press("escape", "ctrl+q")
                assert app.screen.id == "quit"
                assert not app.screen.query_one("#quit-confirm").display
                assert "Keep the launcher open" in rendered(app)
                assert "Quit unavailable" in rendered(app)
                assert "Build Engine" in rendered(app)
                assert "job1" in rendered(app)
                assert "Go Back and check Jobs." in " ".join(rendered(app).split())
                assert "Esc Back" in check_bar(app)
                assert app.focused is app.screen.query_one("#quit-back")
                app.save_screenshot("X14.svg", path=str(tmp_path))
                await pilot.press("escape", "enter")
                await wait_until(pilot, lambda: "compiling" in rendered(app), "reopened job")
                assert "Run in this session" not in rendered(app)
                await pilot.press("c")
                assert "Docker command may continue" in " ".join(rendered(app).split())
                assert await pilot.click("#cancel-confirm")
                await wait_until(pilot, lambda: "Cancellation requested" in rendered(app), "cancel")
                assert "Keep the launcher open" in rendered(app)
                assert "Quit is unavailable" in rendered(app)
                assert jobs.commands == [("resume", "job1", 7), ("cancel", "job1", 8)]
                if compact:
                    await pilot.resize_terminal(79, 24)
                else:
                    await pilot.press("escape")
                await pilot.press("ctrl+q")
                assert app.screen.id == ("compact-quit" if compact else "quit")
                assert "Build Engine" in rendered(app)
                assert not app.screen.query_one("#quit-confirm").display
                finish.set()
                await app.workers.wait_for_complete()
                assert "Keep the launcher open" in rendered(app)
                assert not app.screen.query_one("#quit-confirm").display
                if not compact:
                    refusal = app.screen
                    await pilot.resize_terminal(79, 24)
                    await pilot.resize_terminal(120, 30)
                    await pilot.pause()
                    assert app.screen is refusal
                    assert not refusal.query_one("#quit-confirm").display
                    assert app.focused is refusal.query_one("#quit-back")
                await pilot.press("escape", "ctrl+q")
                assert app.screen.query_one("#quit-confirm").display
                fresh = rendered(app)
                assert "job1" in fresh
                assert "needs_reconciliation" in fresh
                assert "Quit will not cancel work" in fresh
                assert "will continue" not in fresh
                await pilot.press("escape")
                if compact:
                    await pilot.resize_terminal(80, 24)
                else:
                    await pilot.press("enter")

                await wait_until(
                    pilot, lambda: "Stop not confirmed" in rendered(app), "uncertain result"
                )
                await pilot.press("ctrl+o")
                assert "Reconcile" in rendered(app)
                assert "Run in this session" not in rendered(app)
            finally:
                finish.set()

    asyncio.run(exercise())


def test_resume_preserves_read_only_mode_without_operations() -> None:
    async def run() -> None:
        jobs = Jobs()
        app = LauncherApp(jobs)
        async with app.run_test() as pilot:
            await select_workspace(pilot, app, Workspace.JOBS)
            await pilot.press("enter", "u", "x", "c")

            assert app.screen.id == "details"
            assert "Engine" in rendered(app)
            assert not jobs.inspections
            assert not jobs.commands

    asyncio.run(run())


def test_resume_names_exact_upstream_step_and_blocks_offline_launch() -> None:
    async def run() -> None:
        jobs = Jobs()
        jobs.current = replace(jobs.current, offline=True)
        pull = Step("pull", "image:v1", access=("docker", "network"))
        jobs.job = replace(jobs.job, review=replace(jobs.job.review, steps=(pull,)))
        app = LauncherApp(
            jobs, operations=jobs, run_here=lambda job: jobs.resume(job.id, job.revision)
        )
        async with app.run_test() as pilot:
            await select_workspace(pilot, app, Workspace.JOBS)
            await pilot.press("enter", "u", "x")

            assert "Offline" in rendered(app)
            assert "pull: image:v1 / upstream required" in rendered(app)
            assert "Resume queued job" not in rendered(app)
            assert "Run in this session" not in rendered(app)
            assert not jobs.commands

    asyncio.run(run())


def test_resume_shows_external_claim_when_revision_changes_during_more() -> None:
    async def run() -> None:
        jobs = Jobs()
        app = LauncherApp(jobs, operations=jobs)
        async with app.run_test(size=(80, 24)) as pilot:
            await select_workspace(pilot, app, Workspace.JOBS)
            await pilot.press("enter", "ctrl+o")
            assert app.screen.id == "more"
            jobs.job = replace(
                jobs.job,
                state=JobState.RUNNING,
                revision=8,
                actions=("cancel", "reconcile"),
                progress=(Progress("running", "External claim"),),
            )

            await pilot.press("escape", "u")

            assert "External claim" in rendered(app)
            assert "Resume queued job" not in rendered(app)
            assert not jobs.commands
            check_bar(app)

    asyncio.run(run())


@pytest.mark.parametrize("size", PRINCIPAL)
@pytest.mark.parametrize(("key", "view"), [("ctrl+o", "more"), ("ctrl+p", "help")])
def test_controls_refresh_job_actions_when_the_session_worker_finishes(
    size: tuple[int, int], key: str, view: str
) -> None:
    jobs = Jobs()
    build = Step("build", "image", access=("docker",))
    jobs.job = replace(jobs.job, review=replace(jobs.job.review, steps=(build,)))
    finish = Event()

    def run_here(expected: Job) -> Job:
        jobs.resume(expected.id, expected.revision)
        assert finish.wait(10)
        jobs.job = replace(jobs.job, state=JobState.SUCCEEDED, revision=9, actions=())
        return jobs.job

    async def exercise() -> None:
        app = LauncherApp(jobs, operations=jobs, run_here=run_here, check_access=lambda job: job)
        async with app.run_test(size=size) as pilot:
            try:
                await select_workspace(pilot, app, Workspace.JOBS)
                await pilot.press("enter", "k", "x")
                await wait_until(pilot, lambda: "compiling" in rendered(app), "running progress")
                await pilot.press(key)
                assert "Cancel job" in rendered(app)
                assert "Job job1" in rendered(app)
                menu = app.screen.query_one(OptionList)
                quit_index = menu.get_option_index("job.quit")
                if view == "more":
                    await pilot.press("home", *("down" for _ in range(quit_index)))
                else:
                    menu.highlighted = quit_index
                assert menu.highlighted == quit_index
                await pilot.press("enter")
                assert app.screen.id == view
                assert "Disabled: Wait for the in-session Job" in rendered(app)

                finish.set()
                await app.workers.wait_for_complete()
                await pilot.pause()

                assert app.screen.id == view
                assert "Cancel job" not in rendered(app)
                assert "Disabled: Wait for the in-session Job" not in rendered(app)
                assert menu.highlighted == menu.get_option_index("job.quit")
                await pilot.press("enter")
                if view == "more":
                    assert app.screen.id == "quit"
                    assert app.screen.query_one("#quit-confirm").display
                else:
                    assert app.screen.id == "help"
                    await pilot.press("escape")
                    assert app.screen.id == "job"
                assert jobs.commands == [("resume", "job1", 7)]
            finally:
                finish.set()

    asyncio.run(exercise())


def test_cancel_rejects_lost_revision_when_confirmation_resizes() -> None:
    async def run() -> None:
        jobs = Jobs()
        app = LauncherApp(jobs, operations=jobs)
        async with app.run_test() as pilot:
            await select_workspace(pilot, app, Workspace.JOBS)
            await pilot.press("enter", "c", "tab")
            await pilot.resize_terminal(79, 24)
            await pilot.press("enter")
            assert not jobs.commands
            jobs.job = replace(
                jobs.job, state=JobState.UNCERTAIN, revision=8, actions=("reconcile",)
            )

            await pilot.resize_terminal(80, 24)
            await pilot.click("#cancel-confirm")

            assert not jobs.commands
            assert "Effects uncertain" in rendered(app)
            await pilot.press("ctrl+o")
            assert "Reconcile…" in rendered(app)
            assert "Cancel job" not in rendered(app)

    asyncio.run(run())
