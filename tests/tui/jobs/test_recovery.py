import asyncio
from dataclasses import replace

from textual.widgets import OptionList

from llm_recipes.application.contracts import JobState, Progress
from llm_recipes.domain.contracts import Step
from llm_recipes.tui.app import LauncherApp
from tests.tui.jobs.test_detail import Jobs
from tests.tui.shell.test_shell import check_bar, rendered


def test_resume_preserves_read_only_mode_without_operations() -> None:
    async def run() -> None:
        jobs = Jobs()
        app = LauncherApp(jobs)
        async with app.run_test() as pilot:
            await pilot.press("alt+5", "enter", "u", "c")

            assert app.screen.id == "details"
            assert "Engine" in rendered(app)
            assert not jobs.inspections
            assert not jobs.commands

    asyncio.run(run())


def test_resume_names_exact_upstream_step_and_blocks_offline_launch() -> None:
    async def run() -> None:
        jobs = Jobs()
        jobs.current = replace(jobs.current, offline=True)
        pull = Step("pull", "image:v1", access=("network",))
        jobs.job = replace(jobs.job, review=replace(jobs.job.review, steps=(pull,)))
        app = LauncherApp(jobs, operations=jobs)
        async with app.run_test() as pilot:
            await pilot.press("alt+5", "enter", "u")

            assert "Offline" in rendered(app)
            assert "pull: image:v1 / upstream required" in rendered(app)
            assert "Resume queued job" not in rendered(app)
            assert not jobs.commands

    asyncio.run(run())


def test_resume_shows_external_claim_when_revision_changes_during_palette() -> None:
    async def run() -> None:
        jobs = Jobs()
        app = LauncherApp(jobs, operations=jobs)
        async with app.run_test(size=(80, 24)) as pilot:
            await pilot.press("alt+5", "ctrl+p")
            choices = app.screen.query_one(OptionList)
            choices.highlighted = choices.get_option_index("shell.job")
            await pilot.press("enter", "question_mark")
            choices = app.screen.query_one(OptionList)
            choices.highlighted = choices.get_option_index("job.resume_queued")
            jobs.job = replace(
                jobs.job,
                state=JobState.RUNNING,
                revision=8,
                actions=("cancel", "reconcile"),
                progress=(Progress("running", "External claim"),),
            )

            await pilot.press("enter")

            assert "External claim" in rendered(app)
            assert "Resume queued job" not in rendered(app)
            assert not jobs.commands
            check_bar(app)

    asyncio.run(run())


def test_cancel_rejects_lost_revision_when_confirmation_resizes() -> None:
    async def run() -> None:
        jobs = Jobs()
        app = LauncherApp(jobs, operations=jobs)
        async with app.run_test() as pilot:
            await pilot.press("alt+5", "enter", "c", "tab")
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
            assert "Reconcile…" in rendered(app)
            assert "Cancel job" not in rendered(app)

    asyncio.run(run())
