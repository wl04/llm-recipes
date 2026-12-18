import asyncio
from dataclasses import replace
from pathlib import Path
from threading import Event

import pytest

from llm_recipes.application.contracts import Receipt, Request, Snapshot
from llm_recipes.bootstrap import launcher
from llm_recipes.domain.contracts import Problem, Reason, Review
from llm_recipes.tui.app import LauncherApp
from tests.tui.reviews.test_review import Planner
from tests.tui.shell.test_shell import check_bar, rendered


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

            assert planner.checks == [submission, submission]
            assert len(planner.approvals) == 1
            screen = rendered(app)
            assert "exact-job" in screen
            assert "failed" in screen
            assert "Approve" not in screen
            assert ("View job" in screen) != cleared
            assert ("History cleared" in screen) == cleared
            check_bar(app)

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


def test_check_refreshes_reopened_review_after_admission_is_refused(tmp_path: Path) -> None:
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
                assert "Check submission" in rendered(app)
            finally:
                planner.release.set()
            async with asyncio.timeout(5):
                await app.workers.wait_for_complete()
            await pilot.press("k")
            async with asyncio.timeout(5):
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
