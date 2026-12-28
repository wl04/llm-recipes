import asyncio
from pathlib import Path

import pytest
from textual.widgets import Input, OptionList

from llm_recipes.application.contracts import Job, Receipt, Workspace
from llm_recipes.application.jobs.recovery import Attempt
from llm_recipes.bootstrap import launcher
from llm_recipes.domain.contracts import Problem, Reason, Review, Step
from llm_recipes.infrastructure.database.jobs import Jobs
from llm_recipes.tui.app import LauncherApp
from tests.tui.navigation import activate_action, select_workspace
from tests.tui.shell.test_shell import PRINCIPAL, rendered


async def _settle(app: LauncherApp) -> None:
    async with asyncio.timeout(5):
        await app.workers.wait_for_complete()


@pytest.mark.parametrize("size", PRINCIPAL)
@pytest.mark.parametrize("clear_when", ["never", "before-check", "before-open"])
def test_jobs_recovers_original_submission_in_a_fresh_launcher(
    tmp_path: Path, size: tuple[int, int], clear_when: str
) -> None:
    authority = tmp_path / "authority"
    backend = launcher(None, True, authority=authority)
    store = backend.store.initialize()
    review = Review(store, "prepare", "Original target", (Step("build", "image"),))
    attempt = Attempt.from_review((store, "prepare", "original"), review, "original-key")
    backend.job_recovery().send(attempt, review, backend.jobs.admit)
    receipt = backend.jobs.inspect_submission("original-key")
    assert receipt is not None
    if clear_when == "before-check":
        terminal = backend.jobs.cancel(receipt.job_id, 1)
        backend.jobs.clear(terminal.id, terminal.revision)
    expected = backend.jobs.recent()

    async def journey() -> None:
        fresh = launcher(None, True, authority=authority)
        app = LauncherApp(fresh, operations=fresh.operations(), recovery=fresh.job_recovery())
        async with app.run_test(size=size) as pilot:
            await select_workspace(pilot, app, Workspace.JOBS)
            await _settle(app)
            assert "Needs attention" in rendered(app)
            assert await pilot.click("#shell-job_attention")
            await _settle(app)
            assert "Check submission" in rendered(app)
            await pilot.press("ctrl+k")
            await _settle(app)
            screen = rendered(app)
            assert receipt.job_id in screen
            if clear_when == "before-check":
                assert "History cleared" in screen
                assert "Open job" not in screen
            else:
                assert "Open job" in screen
                await pilot.resize_terminal(79, 24)
                await pilot.press("ctrl+k", "enter")
                await _settle(app)
                await pilot.resize_terminal(*size)
                assert receipt.job_id in rendered(app)
                if clear_when == "before-open":
                    terminal = fresh.jobs.cancel(receipt.job_id, 1)
                    fresh.jobs.clear(terminal.id, terminal.revision)
                assert await pilot.click("#shell-job")
                await _settle(app)
                if clear_when == "before-open":
                    assert "History cleared" in rendered(app)
                    assert app.screen.id == "_default"
                    assert "Open job" not in rendered(app)
                    assert receipt.job_id in rendered(app)
                    assert fresh.jobs.recent() == ()
                    return
                assert "Original target" in rendered(app)
                await pilot.press("escape")
                assert receipt.job_id in rendered(app)
            assert fresh.jobs.recent() == expected

    asyncio.run(journey())


@pytest.mark.parametrize("size", PRINCIPAL)
def test_jobs_searches_retained_detail_beyond_the_default_list(
    tmp_path: Path, size: tuple[int, int]
) -> None:
    backend = launcher(None, True, authority=tmp_path / "authority")
    store = backend.store.initialize()
    for index in range(102):
        target = "Older model" if index == 0 else "Recent model"
        receipt = backend.jobs.admit(
            Review(store, "prepare", target, (Step("build", "image"),)), f"attempt-{index}"
        )
        backend.jobs.cancel(receipt.job_id, 1)
    oldest = backend.jobs.inspect_submission("attempt-0")
    assert oldest is not None
    assert oldest.job_id not in {job.id for job in backend.jobs.recent()}

    async def journey() -> None:
        app = LauncherApp(backend, operations=backend.operations(), recovery=backend.job_recovery())
        async with app.run_test(size=size) as pilot:
            await select_workspace(pilot, app, Workspace.JOBS)
            await activate_action(pilot, app, "shell.job_history")
            assert await pilot.click("#job-search")
            await pilot.press(*"Older", "enter")
            await _settle(app)
            assert "Older model" in rendered(app)
            await pilot.press("right")
            assert app.tabs.active == Workspace.PROFILES
            await pilot.press("left")
            await _settle(app)
            assert app.tabs.active == Workspace.JOBS
            assert app.focused is app.table
            assert "Older model" in rendered(app)
            assert await pilot.click("#shell-job")
            await _settle(app)
            assert oldest.job_id in rendered(app)
            await pilot.press("escape")
            assert "Older model" in rendered(app)

    asyncio.run(journey())


def test_check_drops_the_receipt_when_another_process_replaces_the_selected_handle(
    tmp_path: Path,
) -> None:
    backend = launcher(None, True, authority=tmp_path / "authority")
    store = backend.store.initialize()
    recovery = backend.job_recovery()
    review = Review(store, "prepare", "Model", (Step("build", "image"),))
    intent = (store, "prepare", "model")
    original = Attempt.from_review(intent, review, "original")
    recovery.send(original, review, backend.jobs.admit)
    expected = backend.jobs.inspect_submission("original")
    assert expected is not None

    async def journey() -> None:
        app = LauncherApp(backend, operations=backend.operations(), recovery=recovery)
        async with app.run_test() as pilot:
            await select_workspace(pilot, app, Workspace.JOBS)
            await _settle(app)
            await pilot.click("#shell-job_attention")
            await _settle(app)
            await pilot.press("ctrl+k")
            await _settle(app)
            assert expected.job_id in rendered(app)

            replacement = Attempt.from_review(intent, review, "replacement")
            recovery.acknowledge(original)
            with recovery.attempts.sending(replacement, repeat=False):
                pass
            await pilot.press("r")
            await _settle(app)

            screen = rendered(app)
            assert "Check submission" in screen
            assert "Open job" not in screen
            assert expected.job_id not in screen
            assert backend.jobs.inspect_submission("replacement") is None

    asyncio.run(journey())


def test_attention_refreshes_while_a_job_is_claimed_without_losing_the_checked_handle(
    tmp_path: Path,
) -> None:
    backend = launcher(None, True, authority=tmp_path / "authority")
    store = backend.store.initialize()
    recovery = backend.job_recovery()
    review = Review(store, "prepare", "Background job", (Step("build", "image"),))
    attempt = Attempt.from_review((store, "prepare", "background"), review, "original")
    recovery.send(attempt, review, backend.jobs.admit)
    receipt = backend.jobs.inspect_submission("original")
    assert receipt is not None

    async def journey() -> None:
        app = LauncherApp(backend, operations=backend.operations(), recovery=recovery)
        async with app.run_test(size=(120, 30)) as pilot:
            await select_workspace(pilot, app, Workspace.JOBS)
            await _settle(app)
            assert await pilot.click("#shell-job_attention")
            await _settle(app)
            await pilot.press("ctrl+k")
            await _settle(app)
            focus = app.focused
            assert "Queued" in rendered(app)
            assert receipt.job_id in rendered(app)

            assert backend.jobs.claim(receipt.job_id, 1, "worker", review.digest)
            async with asyncio.timeout(5):
                while "Queued" in rendered(app):
                    await pilot.pause(0.05)

            assert app.focused is focus
            assert receipt.job_id in rendered(app)
            assert "Open job" in rendered(app)

    asyncio.run(journey())


def test_attention_shows_the_exact_selected_key_at_compact_width(tmp_path: Path) -> None:
    backend = launcher(None, True, authority=tmp_path / "authority")
    store = backend.store.initialize()
    recovery = backend.job_recovery()
    review = Review(store, "prepare", "Model", (Step("build", "image"),))
    for key in ("first-key", "second-key"):
        attempt = Attempt.from_review((store, "prepare", key), review, key)
        with recovery.attempts.sending(attempt, repeat=False):
            pass

    async def journey() -> None:
        app = LauncherApp(backend, operations=backend.operations(), recovery=recovery)
        async with app.run_test(size=(80, 24)) as pilot:
            await select_workspace(pilot, app, Workspace.JOBS)
            await _settle(app)
            assert await pilot.click("#shell-job_attention")
            await _settle(app)
            assert "second-key" in rendered(app)
            await pilot.press("down", "ctrl+k")
            await _settle(app)

            assert "first-key" in rendered(app)
            assert "Proven absent" in rendered(app)
            assert "second-key" not in rendered(app)
            assert not backend.jobs.recent()

    asyncio.run(journey())


def test_abandon_requires_current_absence_when_receipt_read_fails(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    backend = launcher(None, True, authority=tmp_path / "authority")
    store = backend.store.initialize()
    recovery = backend.job_recovery()
    review = Review(store, "prepare", "Model", (Step("build", "image"),))
    attempt = Attempt.from_review((store, "prepare", "model"), review, "lost-key")
    with recovery.attempts.sending(attempt, repeat=False):
        pass
    available = True
    read = Jobs.submission_evidence

    def read_evidence(jobs: Jobs, authority: str, key: str) -> tuple[Receipt | None, Job | None]:
        if not available:
            raise Problem(Reason.UNAVAILABLE, "Receipt read failed")
        return read(jobs, authority, key)

    monkeypatch.setattr(Jobs, "submission_evidence", read_evidence)

    async def journey() -> None:
        nonlocal available
        app = LauncherApp(backend, operations=backend.operations(), recovery=recovery)
        async with app.run_test(size=(80, 24)) as pilot:
            await select_workspace(pilot, app, Workspace.JOBS)
            await pilot.press("ctrl+a", "ctrl+k", "ctrl+o")
            menu = app.screen.query_one(OptionList)
            menu.highlighted = menu.get_option_index("shell.job_abandon")
            available = False
            await pilot.press("enter")
            await _settle(app)
            assert recovery.entries(store) == (attempt,)
            assert "Proven absent" not in rendered(app)
            assert "Check submission" in rendered(app)

            available = True
            await pilot.press("ctrl+k", "ctrl+o")
            menu = app.screen.query_one(OptionList)
            menu.highlighted = menu.get_option_index("shell.job_abandon")
            await pilot.press("enter")
            await _settle(app)
            assert not recovery.entries(store)
            assert not backend.jobs.recent()

    asyncio.run(journey())


def test_lookup_does_not_substitute_a_job_for_an_unknown_submission_key(tmp_path: Path) -> None:
    backend = launcher(None, True, authority=tmp_path / "authority")
    store = backend.store.initialize()
    review = Review(store, "prepare", "foreign-key", (Step("build", "image"),))
    receipt = backend.jobs.admit(review, "local-key")

    async def journey() -> None:
        app = LauncherApp(backend, operations=backend.operations(), recovery=backend.job_recovery())
        async with app.run_test(size=(80, 24)) as pilot:
            await select_workspace(pilot, app, Workspace.JOBS)
            await pilot.press("ctrl+l")
            field = app.query_one("#job-search", Input)
            field.value = "foreign-key"
            await pilot.press("enter")
            await _settle(app)
            screen = rendered(app)
            assert "No receipt in this store" in screen
            assert receipt.job_id not in screen
            assert "Open job" not in screen

            field.value = receipt.submission_id
            await pilot.press("enter")
            await _settle(app)
            assert receipt.job_id in rendered(app)
            assert "Open job" in rendered(app)

    asyncio.run(journey())
