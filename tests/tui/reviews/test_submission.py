import asyncio
from dataclasses import replace
from pathlib import Path
from threading import Event

import pytest

from llm_recipes.application.contracts import Job, JobState, Receipt, Request, Snapshot
from llm_recipes.bootstrap import launcher
from llm_recipes.domain.contracts import Problem, Reason, Review
from llm_recipes.tui.app import LauncherApp
from tests.tui.reviews.test_review import Planner
from tests.tui.shell.test_shell import PRINCIPAL, check_bar, rendered
from tests.tui.waits import wait_until


class ProgressPlanner(Planner):
    def __init__(self) -> None:
        super().__init__()
        self.detail: Job | Problem = Problem(Reason.UNAVAILABLE, "Cannot read job details")

    def inspect_job(self, job_id: str) -> Job:
        assert job_id == "exact-job"
        if isinstance(self.detail, Problem):
            raise self.detail
        return self.detail


@pytest.mark.parametrize("size", PRINCIPAL)
@pytest.mark.parametrize("first_read_fails", [False, True])
def test_progress_recovers_without_refresh_after_a_transient_read_failure(
    size: tuple[int, int], first_read_fails: bool
) -> None:
    async def run() -> None:
        planner = ProgressPlanner()
        unavailable = Problem(Reason.UNAVAILABLE, "Temporary read failure")
        planner.detail = (
            unavailable if first_read_fails else Job("exact-job", planner.plan, JobState.RUNNING, 2)
        )
        app = LauncherApp(planner, operations=planner)
        async with app.run_test(size=size) as pilot:
            await pilot.press("down", "p", "tab", "enter")
            if not first_read_fails:
                await wait_until(pilot, lambda: "View job" in rendered(app), "verified progress")
                planner.detail = unavailable
            await wait_until(
                pilot, lambda: "Temporary read failure" in rendered(app), "read failure"
            )
            assert "View job" not in rendered(app)

            planner.detail = Job("exact-job", planner.plan, JobState.SUCCEEDED, 3)
            await wait_until(pilot, lambda: "Succeeded" in rendered(app), "completed progress")
            assert app.focused is app.screen.query_one("#review-back")
            assert "View job" in rendered(app)
            assert len(planner.approvals) == 1

    asyncio.run(run())


@pytest.mark.parametrize("size", PRINCIPAL)
def test_follow_opens_only_retained_detail_and_returns_to_progress(size: tuple[int, int]) -> None:
    async def run() -> None:
        planner = ProgressPlanner()
        app = LauncherApp(planner, operations=planner)
        async with app.run_test(size=size) as pilot:
            planner.release.clear()
            try:
                await pilot.press("down", "p", "tab", "enter")
                assert await asyncio.to_thread(planner.started.wait, 2)
                await pilot.press("enter", "enter")
            finally:
                planner.release.set()
            await app.workers.wait_for_complete()
            await app.workers.wait_for_complete()
            await pilot.pause()

            assert planner.receipt is not None
            assert len(planner.approvals) == 1
            assert "Cannot read job details" in rendered(app)
            assert "View job" not in rendered(app)
            assert app.focused is app.screen.query_one("#review-back")

            planner.detail = Job("exact-job", planner.plan, JobState.RUNNING, 2)
            await pilot.press("r")
            await app.workers.wait_for_complete()
            assert "Running" in rendered(app)
            assert "View job" in rendered(app)
            assert app.focused is app.screen.query_one("#review-back")

            if size[0] == 80:
                await pilot.press("tab", "enter")
            else:
                assert await pilot.click("#review-job")
            await app.workers.wait_for_complete()
            assert app.screen.id == "job"
            assert "exact-job" in rendered(app)
            await pilot.press("escape")
            await app.workers.wait_for_complete()
            assert app.screen.id == "review"
            assert app.focused is app.screen.query_one("#review-job")

            planner.detail = Problem(Reason.MISSING, "No retained detail")
            planner.receipt = replace(
                planner.receipt, history_cleared=True, disposition="succeeded"
            )
            await pilot.press("r")
            await app.workers.wait_for_complete()
            assert "History cleared" in rendered(app)
            assert "View job" not in rendered(app)
            assert "Approve preparation" not in rendered(app)
            await pilot.press("escape")
            assert app.focused is app.table
            assert app.table.selected == planner.current.rows[1]
            assert len(planner.approvals) == 1

    asyncio.run(run())


@pytest.mark.parametrize("cleared", [False, True])
def test_check_submission_recovers_original_admission_after_lost_response(cleared: bool) -> None:
    async def run() -> None:
        planner = Planner()
        planner.lose = True
        planner.available = False
        app = LauncherApp(planner, operations=planner)
        async with app.run_test() as pilot:
            await pilot.press("down", "p")
            await pilot.click("#review-prepare")
            assert planner.receipt
            submission = planner.receipt.submission_id
            assert submission in rendered(app)
            await pilot.press("escape", "p")
            await pilot.click("#review-check")
            assert submission in rendered(app)
            assert "Check submission" in rendered(app)
            assert "Approve" not in rendered(app)
            planner.available = True
            planner.receipt = replace(
                planner.receipt, history_cleared=cleared, disposition="failed"
            )
            await pilot.press("k")
            status = "History cleared" if cleared else "Succeeded"
            await wait_until(pilot, lambda: status in rendered(app), status)

            assert planner.checks == [submission, submission]
            assert len(planner.approvals) == 1
            screen = rendered(app)
            assert "exact-job" in screen
            assert ("failed" if cleared else "Succeeded") in screen
            assert "Approve" not in screen
            assert ("View job" in screen) != cleared
            assert ("History cleared" in screen) == cleared
            check_bar(app)

    asyncio.run(run())


def test_check_submission_retains_store_and_key_while_receipt_read_is_pending() -> None:
    checking, release = Event(), Event()

    class PendingReceipt(Planner):
        def inspect_submission(self, submission_id: str) -> Receipt | None:
            checking.set()
            assert release.wait(5)
            return super().inspect_submission(submission_id)

    async def run() -> None:
        planner = PendingReceipt()
        planner.lose = True
        app = LauncherApp(planner, operations=planner)
        async with app.run_test(size=(80, 24)) as pilot:
            await pilot.press("down", "p", "tab", "enter")
            await app.workers.wait_for_complete()
            assert planner.receipt is not None
            try:
                await pilot.press("k")
                assert await asyncio.to_thread(checking.wait, 2)
                screen = rendered(app)
                assert "Checking submission" in screen
                assert f"Store: {planner.receipt.store}" in screen
                assert f"Submission: {planner.receipt.submission_id}" in screen
                assert "Approve preparation" not in screen
            finally:
                release.set()
            await wait_until(pilot, lambda: "Succeeded" in rendered(app), "recovered submission")

    asyncio.run(run())


def test_prepare_withholds_duplicate_after_history_cleared_until_digest_changes() -> None:
    async def run() -> None:
        planner = Planner()
        planner.lose = True
        app = LauncherApp(planner, operations=planner)
        async with app.run_test() as pilot:
            await pilot.press("down", "p")
            await pilot.click("#review-prepare")
            assert planner.receipt
            planner.receipt = replace(planner.receipt, history_cleared=True, disposition="failed")
            await pilot.press("k", "escape", "p", "r")

            assert planner.receipt.submission_id in rendered(app)
            assert "History cleared" in rendered(app)
            assert "Approve" not in rendered(app)
            planner.plan = replace(planner.plan, claims=("port:8001",))
            await pilot.press("escape", "p")
            assert "Approve preparation" in rendered(app)
            assert len(planner.approvals) == 1

    asyncio.run(run())


def test_check_submission_allows_same_id_only_after_proven_absence() -> None:
    async def run() -> None:
        planner = Planner()
        planner.absent = True
        app = LauncherApp(planner, operations=planner)
        async with app.run_test() as pilot:
            await pilot.press("down", "p")
            await pilot.click("#review-prepare")
            await pilot.press("r")
            assert "Approve" not in rendered(app)
            planner.absent = False
            await pilot.click("#review-check")
            await app.workers.wait_for_complete()
            await pilot.pause()

            assert len(planner.approvals) == 1
            assert len(planner.previews) == 2
            assert "Approve preparation" in rendered(app)
            await pilot.click("#review-prepare")
            assert planner.approvals == [planner.approvals[0]] * 2
            assert planner.checks == [planner.approvals[0][1]]

    asyncio.run(run())


@pytest.mark.parametrize("field", ["store", "submission_id", "digest"])
def test_check_submission_withholds_job_when_receipt_mismatches(field: str) -> None:
    async def run() -> None:
        planner = Planner()
        planner.lose = True
        app = LauncherApp(planner, operations=planner)
        async with app.run_test() as pilot:
            await pilot.press("down", "p")
            await pilot.click("#review-prepare")
            assert planner.receipt
            if field == "store":
                planner.receipt = replace(planner.receipt, store="replacement")
            elif field == "digest":
                planner.receipt = replace(planner.receipt, digest="other")
            else:
                planner.receipt = replace(planner.receipt, submission_id="other")
            await pilot.press("k", "j")

            assert "Check submission" in rendered(app)
            assert "View job" not in rendered(app)
            assert not planner.inspections

    asyncio.run(run())


def test_approve_prevents_replay_when_command_survives_resize_and_return() -> None:
    async def run() -> None:
        planner = Planner()
        planner.release.clear()
        app = LauncherApp(planner, operations=planner)
        async with app.run_test() as pilot:
            await pilot.press("down", "p")
            await pilot.click("#review-prepare")
            try:
                assert await asyncio.to_thread(planner.started.wait, 2)
                await pilot.resize_terminal(79, 24)
                await pilot.press("enter", "p", "r", "alt+5")
                await pilot.resize_terminal(80, 24)
                await pilot.press("escape", "p", "k")
                assert not planner.checks
                assert "Approve preparation" not in rendered(app)
            finally:
                planner.release.set()
            await app.workers.wait_for_complete()
            await pilot.press("k")

            assert len(planner.approvals) == 1
            assert "exact-job" in rendered(app)

    asyncio.run(run())


def test_review_reloads_without_resubmitting_when_reopened_before_refusal(tmp_path: Path) -> None:
    class RefusingPlanner(Planner):
        def approve(self, review: Review, submission_id: str) -> Receipt | Review:
            self.approvals.append((review, submission_id))
            self.started.set()
            assert self.release.wait(5)
            raise Problem(Reason.DENIED, "Approval refused")

    async def run() -> None:
        backend = launcher(None, True, authority=tmp_path / "authority")
        store = backend.store.initialize()
        planner = RefusingPlanner()
        planner.current = replace(planner.current, store=store)
        planner.plan = replace(planner.plan, store=store)
        planner.release.clear()
        app = LauncherApp(planner, operations=planner, recovery=backend.job_recovery())
        async with app.run_test(size=(80, 24)) as pilot:
            await pilot.press("down", "p")
            await pilot.click("#review-prepare")
            try:
                assert await asyncio.to_thread(planner.started.wait, 2)
                await pilot.press("escape", "p")
                assert "Submitting…" in rendered(app)
            finally:
                planner.release.set()
            async with asyncio.timeout(5):
                await app.workers.wait_for_complete()
            await app.workers.wait_for_complete()
            await pilot.pause()

            assert "Approve preparation" in rendered(app)
            assert len(planner.approvals) == 1
            assert not backend.jobs.recent()

    asyncio.run(run())


def test_refresh_reviews_changed_material_after_another_client_abandons(tmp_path: Path) -> None:
    async def run() -> None:
        backend = launcher(None, True, authority=tmp_path / "authority")
        store = backend.store.initialize()
        recovery = backend.job_recovery()
        planner = Planner()
        planner.current = replace(planner.current, store=store)
        planner.plan = replace(planner.plan, store=store)
        planner.absent = True
        app = LauncherApp(planner, operations=planner, recovery=recovery)
        async with app.run_test(size=(80, 24)) as pilot:
            await pilot.press("down", "p")
            async with asyncio.timeout(5):
                await app.workers.wait_for_complete()
            assert await pilot.click("#review-prepare")
            async with asyncio.timeout(5):
                await app.workers.wait_for_complete()
            await pilot.press("k")
            async with asyncio.timeout(5):
                await app.workers.wait_for_complete()
            (attempt,) = recovery.entries(store)
            download, convert = planner.plan.steps
            planner.plan = replace(planner.plan, steps=(replace(download, size=1024), convert))
            await pilot.press("r")
            async with asyncio.timeout(5):
                await app.workers.wait_for_complete()
            assert "Review changed" in rendered(app)

            backend.job_recovery().abandon_absent(attempt)
            await pilot.press("r")
            async with asyncio.timeout(5):
                await app.workers.wait_for_complete()
            await pilot.pause()

            assert "Approve preparation" in rendered(app)
            assert len(planner.approvals) == 1
            assert not backend.jobs.recent()

    asyncio.run(run())


class DelayedPreview(Planner):
    def __init__(self) -> None:
        super().__init__()
        self.finished = Event()

    def preview(self, request: Request, snapshot: Snapshot) -> Review:
        plan = super().preview(request, snapshot)
        if len(self.previews) == 1:
            self.started.set()
            assert self.release.wait(5)
            self.finished.set()
        return plan


def test_preview_ignores_stale_result_after_resize_invalidation() -> None:
    async def run() -> None:
        planner = DelayedPreview()
        planner.release.clear()
        app = LauncherApp(planner, operations=planner)
        async with app.run_test() as pilot:
            await pilot.press("down", "p")
            try:
                assert await asyncio.to_thread(planner.started.wait, 2)
                assert "Approve preparation" not in rendered(app)
                await pilot.resize_terminal(80, 23)
                planner.plan = replace(planner.plan, blockers=("Mount unavailable",))
                await pilot.resize_terminal(80, 24)
                await app.workers.wait_for_complete()
            finally:
                planner.release.set()
            assert await asyncio.to_thread(planner.finished.wait, 2)
            await pilot.pause()

            assert "Mount unavailable" in rendered(app)
            assert "Approve preparation" not in rendered(app)
            assert not planner.approvals

    asyncio.run(run())
