import asyncio
from threading import Event

import pytest

from llm_recipes.application.contracts import Row, Snapshot, Workspace
from llm_recipes.tui.app import LauncherApp
from llm_recipes.tui.navigation.dialogs import Decision, Result
from llm_recipes.tui.storage import StorageApp
from tests.tui.shell.test_shell import Catalog, check_bar, rendered


def test_quit_rechecks_jobs_when_resized_during_compact_inspection() -> None:
    started, release = Event(), Event()

    class DelayedJobs(Catalog):
        def observe(self, scope: Workspace, subject: str = "") -> Snapshot:
            if scope == Workspace.JOBS:
                started.set()
                assert release.wait(5)
            return super().observe(scope, subject)

    async def run() -> None:
        app = LauncherApp(DelayedJobs())
        async with app.run_test(size=(80, 24)) as pilot:
            await app.workers.wait_for_complete()
            await pilot.resize_terminal(60, 20)
            try:
                await pilot.press("ctrl+q")
                assert await asyncio.to_thread(started.wait, 2)

                await pilot.resize_terminal(59, 20)
            finally:
                release.set()
            await app.workers.wait_for_complete()
            await pilot.pause()

            assert "Beta" in check_bar(app)
            assert app.screen.query_one("#quit-confirm").display
            assert "Check Jobs after reopening." in rendered(app)
            assert app.focused is app.screen.query_one("#quit-back")
            await pilot.resize_terminal(39, 12)
            assert app.screen.id == "guard"
            assert app.is_running

    asyncio.run(run())


def test_quit_repaints_all_effects_when_compact_confirmation_fits_again() -> None:
    async def run() -> None:
        catalog = Catalog()
        source = "/lab/" + "a" * 140
        catalog.rows = (Row("job1", "1", "models.import", "running", source),)
        app = LauncherApp(catalog)
        async with app.run_test(size=(80, 24)) as pilot:
            await pilot.resize_terminal(79, 23)
            await pilot.press("ctrl+q", "tab")
            assert app.focused is app.screen.query_one("#quit-confirm")

            await pilot.resize_terminal(40, 12)
            assert "Resize to quit safely" in check_bar(app)
            assert not app.screen.query_one("#quit-confirm").display
            await pilot.resize_terminal(79, 23)
            await pilot.pause()

            text = check_bar(app)
            assert "Quit will not cancel work" in text
            assert source in text.replace("\n", "")
            assert "job1" in text
            assert "Store: store" in text
            assert "Running services are not stopped." in text
            assert app.focused is app.screen.query_one("#quit-back")
            assert app.screen.query_one("#quit-confirm").display

    asyncio.run(run())


def test_quit_withholds_confirmation_when_all_effects_do_not_fit() -> None:
    async def run() -> None:
        catalog = Catalog()
        catalog.rows = (Row("job1", "1", "界" * 100, "running"),)
        app = LauncherApp(catalog)
        async with app.run_test(size=(120, 30)) as pilot:
            await app.workers.wait_for_complete()
            await pilot.resize_terminal(40, 12)
            await pilot.press("ctrl+q")
            await app.workers.wait_for_complete()

            assert "Resize to quit safely" in check_bar(app)
            assert not app.screen.query_one("#quit-confirm").display
            await pilot.resize_terminal(120, 30)
            assert len(app.screen_stack) == 1
            assert app.is_running

    asyncio.run(run())


def test_quit_withholds_confirmation_when_job_exceeds_the_full_frame() -> None:
    async def run() -> None:
        catalog = Catalog()
        catalog.rows = (Row("job1", "1", "界" * 600, "running"),)
        app = LauncherApp(catalog)
        async with app.run_test(size=(80, 24)) as pilot:
            await app.workers.wait_for_complete()

            await pilot.press("ctrl+q")
            await app.workers.wait_for_complete()
            await pilot.pause()

            assert "Resize to quit safely" in check_bar(app)
            assert not app.screen.query_one("#quit-confirm").display
            assert app.focused is app.screen.query_one("#quit-back")

    asyncio.run(run())


def test_decision_keeps_confirmation_inert_until_all_effects_fit() -> None:
    async def run() -> None:
        app = LauncherApp(Catalog())
        effects = "\n".join(f"Effect {index + 1}" for index in range(16))
        decision = Decision(
            "cancel", target="Job A", state="Confirm", question="Cancel?", effects=effects, hint=""
        )
        outcome: list[Result | None] = []
        async with app.run_test(size=(80, 24)) as pilot:
            await app.push_screen(decision, outcome.append)
            await pilot.pause()

            assert "Resize to see all consequences" in rendered(app)
            assert app.focused is decision.query_one("#cancel-back")
            confirm = decision.query_one("#cancel-confirm")
            assert not confirm.display or confirm.disabled
            if confirm.display:
                await pilot.click(confirm)
            else:
                await pilot.press("tab")
            assert app.screen is decision
            assert not outcome

            await pilot.resize_terminal(120, 30)

            assert "Effect 16" in rendered(app)
            assert confirm.display
            assert not confirm.disabled
            assert app.focused is decision.query_one("#cancel-back")
            assert await pilot.click(confirm)
            (result,) = outcome
            assert result is not None
            assert result.action.id == "cancel.confirm"

    asyncio.run(run())


def test_guard_prioritizes_resize_instructions_when_only_one_line_fits() -> None:
    async def run() -> None:
        app = LauncherApp(Catalog())
        async with app.run_test(size=(80, 24)) as pilot:
            await pilot.resize_terminal(33, 1)
            await pilot.press("ctrl+q")

            assert app.screen.id == "guard"
            assert "Resize to 80\u00d724" in rendered(app)
            await pilot.resize_terminal(40, 11)
            await pilot.press("ctrl+q")
            assert "Resize to quit safely" in rendered(app)
            assert app.screen.id == "guard"

    asyncio.run(run())


def test_quit_keeps_safe_confirmation_when_guard_covers_existing_quit() -> None:
    async def run() -> None:
        app = LauncherApp(Catalog())
        async with app.run_test() as pilot:
            await pilot.press("ctrl+q")
            original = app.screen
            await pilot.resize_terminal(60, 20)
            await pilot.press("ctrl+q")

            assert app.screen is original
            assert app.focused is app.screen.query_one("#quit-back")
            check_bar(app)
            await pilot.resize_terminal(80, 24)
            assert app.screen is original
            assert app.is_running
            await pilot.press("escape")
            assert len(app.screen_stack) == 1

    asyncio.run(run())


@pytest.mark.parametrize("storage", [False, True])
def test_quit_back_dismisses_confirmation_before_restoring_size(storage: bool) -> None:
    async def run() -> None:
        app = StorageApp(None, None, None) if storage else LauncherApp(Catalog())
        async with app.run_test(size=(80, 24)) as pilot:
            await app.workers.wait_for_complete()
            origin = app.screen
            await pilot.press("ctrl+q")
            await pilot.resize_terminal(60, 20)
            await pilot.press("ctrl+q")
            assert app.screen.id == "quit"

            await pilot.press("escape")
            assert app.screen.id == "guard"
            await pilot.resize_terminal(80, 24)

            assert app.screen is origin
            assert app.is_running

    asyncio.run(run())


def test_details_invalidate_removed_selection_when_resize_guard_closes() -> None:
    async def run() -> None:
        catalog = Catalog()
        app = LauncherApp(catalog)
        async with app.run_test() as pilot:
            await pilot.pause()
            await pilot.press("down", "enter")
            assert "exact" in rendered(app)
            await pilot.resize_terminal(79, 24)
            catalog.rows = catalog.rows[:1]
            await pilot.resize_terminal(80, 24)
            await app.workers.wait_for_complete()
            await pilot.pause()

            assert app.screen.id == "details"
            assert "unavailable" in rendered(app)
            assert "exact" not in rendered(app)
            await pilot.press("escape")
            assert app.table.selected is None

    asyncio.run(run())
