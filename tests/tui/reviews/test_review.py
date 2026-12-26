import asyncio
from dataclasses import asdict, replace
from threading import Event

import pytest
from textual.containers import VerticalScroll
from textual.events import MouseDown, MouseUp
from textual.widgets import OptionList, Static

from llm_recipes.application.contracts import (
    Allocation,
    Estimate,
    Job,
    JobState,
    Progress,
    Receipt,
    Request,
    Row,
    Snapshot,
    Workspace,
)
from llm_recipes.domain.contracts import Problem, Reason, Review, Step, canonical
from llm_recipes.tui.app import LauncherApp
from llm_recipes.tui.navigation.registry import edges
from tests.tui.instances.test_managed import activate
from tests.tui.jobs.test_detail import Jobs
from tests.tui.navigation import select_workspace
from tests.tui.shell.test_shell import BREAKPOINTS, PRINCIPAL, check_bar, click_action, rendered


class Planner(Jobs):
    def __init__(self) -> None:
        super().__init__()
        self.current = Snapshot(
            Workspace.PROFILES,
            "store",
            "v3",
            5,
            (
                Row("p1", "1", "First", "ready"),
                Row("p2", "2", "Second", "missing", actions=("prepare",)),
            ),
        )
        resource = {
            "role": "primary",
            "key": "[blue]Q4",
            "state": "verified",
            "reason": "checked",
            "remedy": "reuse",
            "bytes": 8192,
        }
        estimate = Estimate(
            (Allocation("GPU", "KV", None, "unknown", "metadata"),), None, "unknown", ("one slot",)
        )
        self.plan = Review(
            "store",
            "prepare",
            "p2",
            (
                Step(
                    "download",
                    "[red]projector",
                    (("path", "/stage"),),
                    size=512,
                    access=("network",),
                ),
                Step("convert", "output", requires=("download",), allow_reuse=True),
            ),
            facts=(
                ("identity", canonical({"revision": 2})),
                ("compatibility", "preparation_required"),
                ("peak_disk", None),
                ("transfer_bytes", 512),
                ("resources", canonical([resource])),
                ("settings", canonical({"context": 4096})),
                ("estimate", canonical(asdict(estimate))),
                ("bundle", "sha256:abc"),
            ),
            claims=("port:8000",),
            warnings=("[bold]visible\x1b[31m",),
        )
        self.previews: list[tuple[Request, Snapshot]] = []
        self.approvals: list[tuple[Review, str]] = []
        self.checks: list[str] = []
        self.lose = False
        self.absent = False
        self.started = Event()
        self.release = Event()
        self.release.set()

    def observe(self, scope: Workspace, subject: str = "") -> Snapshot:
        if scope == Workspace.PROFILES:
            return self.current
        return super().observe(scope, subject)

    def preview(self, request: Request, snapshot: Snapshot) -> Review:
        self.previews.append((request, snapshot))
        return self.plan

    def approve(self, review: Review, submission_id: str) -> Receipt | Review:
        self.approvals.append((review, submission_id))
        self.started.set()
        assert self.release.wait(5)
        if self.plan.digest != review.digest:
            return self.plan
        if self.absent:
            raise TimeoutError
        self.receipt = Receipt("store", submission_id, review.digest, "exact-job", 7, "queued")
        if self.lose:
            raise Problem(Reason.UNCERTAIN, "Response lost")
        return self.receipt

    def inspect_submission(self, submission_id: str) -> Receipt | None:
        self.checks.append(submission_id)
        if not self.available:
            raise Problem(Reason.UNAVAILABLE, "Cannot read receipts")
        return self.receipt

    def inspect_job(self, job_id: str) -> Job:
        if job_id == "exact-job":
            self.inspections.append(job_id)
            return Job(job_id, self.plan, JobState.SUCCEEDED, 2)
        return super().inspect_job(job_id)


@pytest.mark.layout
@pytest.mark.parametrize("size", [*PRINCIPAL, *BREAKPOINTS])
def test_prepare_shows_exact_material_without_approval_at_supported_sizes(
    size: tuple[int, int],
) -> None:
    async def run() -> None:
        planner = Planner()
        app = LauncherApp(planner, operations=planner)
        async with app.run_test(size=size) as pilot:
            await pilot.press("p")
            assert not planner.previews
            await pilot.press("down")
            check_bar(app)
            await pilot.click("#shell-prepare")
            await app.workers.wait_for_complete()
            await pilot.pause()

            assert planner.previews == [(Request("prepare", "p2"), planner.current)]
            assert app.screen.id == "review"
            screen = check_bar(app)
            for label in (
                "p2",
                "[bold]visible",
                "Size 512 B",
                "Disk peak",
                "Download asset",
                "Convert asset",
                "network required",
                "Approve preparation",
            ):
                assert label in screen
            assert screen.index("Download asset") < screen.index("Convert asset")
            assert "\x1b" not in screen
            assert await click_action(pilot, "#review-expand")
            details = str(app.screen.query_one("#review-details", Static).content)
            for label in (
                "[red]projector",
                "[blue]Q4",
                "reuse",
                "8192",
                "context",
                "4096",
                "GPU",
                "one slot",
                "sha256:abc",
                "port:8000",
                "/stage",
                planner.plan.digest,
            ):
                assert label in details
            await pilot.press("end")
            assert "port:8000" in rendered(app)
            await pilot.press("escape")
            assert app.focused is app.screen.query_one("#review-back")
            await pilot.press("escape")
            assert not planner.approvals
            assert app.table.selected == planner.current.rows[1]

    asyncio.run(run())


@pytest.mark.parametrize("size", PRINCIPAL)
def test_help_restores_review_focus_and_scroll_when_evidence_is_expanded(
    size: tuple[int, int],
) -> None:
    async def run() -> None:
        planner = Planner()
        app = LauncherApp(planner, operations=planner)
        async with app.run_test(size=size) as pilot:
            await pilot.press("down", "p", "s", "end")
            review = app.screen
            approve = review.query_one("#review-prepare")
            evidence = review.query_one("#review-details")
            viewport = review.query_one(VerticalScroll)
            assert viewport.scroll_y > 0
            assert not approve.display
            focused = app.focused
            assert focused is viewport
            assert evidence.display
            scroll = viewport.scroll_y

            await pilot.press("ctrl+p")
            assert app.screen.id == "help"
            await pilot.press("escape")
            await app.workers.wait_for_complete()
            await pilot.pause()

            assert app.screen is review
            assert app.focused is focused
            assert evidence.display
            assert viewport.scroll_y == scroll
            assert not planner.approvals

    asyncio.run(run())


@pytest.mark.parametrize("size", PRINCIPAL)
def test_approve_opens_only_receipted_job_on_explicit_handoff(size: tuple[int, int]) -> None:
    async def run() -> None:
        planner = Planner()
        app = LauncherApp(planner, operations=planner)
        async with app.run_test(size=size) as pilot:
            await pilot.press("down", "p")
            assert app.focused is app.screen.query_one("#review-back")
            await pilot.press("tab", "enter")
            await app.workers.wait_for_complete()
            await pilot.pause()

            assert len(planner.approvals) == 1
            assert planner.approvals[0][0] == planner.plan
            assert "exact-job" in rendered(app)
            assert app.screen.id == "review"
            check_bar(app)
            await pilot.click("#review-job")
            assert set(planner.inspections) == {"exact-job"}
            assert app.screen.id == "job"
            await pilot.press("escape", "escape")
            assert len(app.screen_stack) == 1
            assert app.tabs.active == "profiles"
            assert app.table.selected == planner.current.rows[1]

    asyncio.run(run())


@pytest.mark.parametrize(
    ("state", "step_state"),
    [
        (JobState.FAILED, "failed"),
        (JobState.UNCERTAIN, "uncertain"),
        (JobState.BLOCKED, "unstarted"),
    ],
)
def test_prepare_progress_shows_recorded_reason_in_origin_and_job(
    state: JobState, step_state: str
) -> None:
    reason = "Fixture: source disappeared during conversion"

    class RecordedFailure(Planner):
        def inspect_job(self, job_id: str) -> Job:
            job = super().inspect_job(job_id)
            return replace(
                job,
                state=state,
                progress=(
                    Progress("succeeded"),
                    Progress(step_state, reason),
                ),
            )

    async def run() -> None:
        planner = RecordedFailure()
        app = LauncherApp(planner, operations=planner)
        async with app.run_test(size=(80, 24)) as pilot:
            await pilot.press("down", "p", "tab", "enter")
            await app.workers.wait_for_complete()
            await pilot.pause()

            assert reason in rendered(app)
            assert await click_action(pilot, "#review-job")
            await app.workers.wait_for_complete()
            await pilot.pause()
            assert app.screen.id == "job"
            assert reason in rendered(app)

    asyncio.run(run())


def test_prepare_refuses_approval_when_decision_facts_do_not_fit() -> None:
    async def run() -> None:
        planner = Planner()
        warning = "Review the effect on the shared device and every task that uses it. "
        planner.plan = replace(planner.plan, warnings=(warning * 35,))
        app = LauncherApp(planner, operations=planner)
        async with app.run_test(size=(80, 24)) as pilot:
            await pilot.press("down", "p")
            await app.workers.wait_for_complete()
            await pilot.pause()

            assert "Resize to show the full decision before approval" in rendered(app)
            approval = app.screen.query_one("#review-prepare")
            assert approval.disabled or not approval.display
            assert app.focused is app.screen.query_one("#review-back")
            assert not planner.approvals
            await pilot.resize_terminal(160, 45)
            await pilot.pause()
            assert approval.display
            assert not approval.disabled
            assert app.focused is app.screen.query_one("#review-back")

    asyncio.run(run())


def test_approve_requires_new_decision_when_revalidation_changes_material() -> None:
    async def run() -> None:
        planner = Planner()
        app = LauncherApp(planner, operations=planner)
        async with app.run_test() as pilot:
            await pilot.press("down", "p")
            facts = tuple(
                (key, 256 if key == "transfer_bytes" else value)
                for key, value in planner.plan.facts
            )
            planner.plan = replace(planner.plan, steps=(Step("build", "revision-b"),), facts=facts)
            button = app.screen.query_one("#review-prepare")
            x, y = button.region.offset
            app.post_message(MouseDown(None, x, y, 0, 0, 1, False, False, False))
            release = MouseUp(None, x, y, 0, 0, 1, False, False, False)
            app.post_message(release)
            await pilot.pause()
            await app.workers.wait_for_complete()
            await pilot.pause()

            screen = rendered(app)
            assert "Review changed" in screen
            assert "Approve preparation" not in screen
            assert "Download size: 512 B → 256 B" in screen
            changes = app.screen.query_one("#review-changes")
            assert app.get_widget_at(x, y)[0] is changes

            app.post_message(MouseDown(None, x, y, 0, 0, 1, False, False, False))
            repeat_release = MouseUp(None, x, y, 0, 0, 1, False, False, False)
            repeat_release.time = release.time + 0.1
            app.post_message(repeat_release)
            await pilot.pause()

            assert "Approve preparation" not in rendered(app)
            assert len(planner.approvals) == 1
            assert not planner.receipt
            await pilot.click("#review-changes")
            screen = rendered(app)
            assert "Technical details" in screen
            assert "Approve preparation" not in screen
            evidence = str(app.screen.query_one("#review-details", Static).content)
            assert "revision-b" in evidence
            assert "projector" in evidence
            await pilot.press("s")
            assert app.focused is app.screen.query_one("#review-back")
            assert "Approve preparation" in rendered(app)
            await pilot.press("question_mark")
            choices = app.screen.query_one(OptionList)
            assert choices.get_option_index("review.prepare") >= 0
            await pilot.press("escape")
            await pilot.click("#review-prepare")
            assert len(planner.approvals) == 2
            assert planner.receipt
            assert planner.receipt.digest == planner.plan.digest

    asyncio.run(run())


@pytest.mark.parametrize("size", PRINCIPAL)
def test_prepare_refuses_approval_when_the_review_supplies_an_insufficient_space_blocker(
    size: tuple[int, int],
) -> None:
    planner = Planner()
    target = "profile-vision-projector-conversion-workstation-0123456789"
    first_blocker = "Insufficient disk space: need 8 GiB; 2 GiB available"
    other_blocker = "Fixture: destination requires inspection"
    first, candidate = planner.current.rows
    selected = replace(candidate, key=target)
    planner.current = replace(planner.current, rows=(first, selected))
    planner.plan = replace(planner.plan, target=target, blockers=(first_blocker, other_blocker))
    app = LauncherApp(planner, operations=planner)

    async def run() -> None:
        async with app.run_test(size=size) as pilot:
            await pilot.press("down", "p")
            await app.workers.wait_for_complete()
            await pilot.pause()

            decision = " ".join(rendered(app).split())
            assert f"Prepare {target} / r2" in decision
            assert decision.index(first_blocker) < decision.index(other_blocker)
            assert "Approve preparation" not in decision
            assert app.focused is app.screen.query_one("#review-back")
            await pilot.press("enter")
            assert app.table.selected == selected
            assert len(app.screen_stack) == 1

    asyncio.run(run())
    assert planner.previews == [(Request("prepare", target), planner.current)]
    assert not planner.approvals
    assert not planner.receipt


@pytest.mark.parametrize("state", ["empty", "blocked", "offline", "store", "target", "intent"])
def test_prepare_refuses_approval_when_scope_or_prerequisites_fail(state: str) -> None:
    async def run() -> None:
        planner = Planner()
        if state == "empty":
            planner.plan = replace(planner.plan, steps=())
        elif state == "blocked":
            planner.plan = replace(planner.plan, blockers=("Access denied",))
        elif state == "offline":
            planner.current = replace(planner.current, offline=True)
        elif state == "store":
            planner.plan = replace(planner.plan, store="other")
        elif state == "target":
            planner.plan = replace(planner.plan, target="p1")
        else:
            planner.plan = replace(planner.plan, operation="start")
        app = LauncherApp(planner, operations=planner)
        async with app.run_test() as pilot:
            await pilot.press("down", "p")

            screen = rendered(app)
            assert "Approve preparation" not in screen
            if state == "empty":
                assert "No preparation needed" in screen
                assert "Blocked" not in screen
            elif state == "blocked":
                assert "Access denied" in screen
            elif state == "offline":
                assert "Offline" in screen
            else:
                assert "changed" in screen
            assert not planner.approvals

    asyncio.run(run())


@pytest.mark.parametrize("size", PRINCIPAL)
@pytest.mark.parametrize("pointer", [False, True], ids=("keyboard", "pointer"))
def test_retry_failed_approves_exact_subset_from_job_detail(
    size: tuple[int, int], pointer: bool
) -> None:
    async def run() -> None:
        planner = Planner()
        planner.job = replace(
            planner.job,
            state=JobState.FAILED,
            actions=("retry_failed",),
            review=replace(
                planner.job.review, steps=(Step("build", "tag1"), Step("build", "tag2"))
            ),
            progress=(Progress("succeeded"), Progress("failed")),
        )
        planner.plan = replace(planner.job.review, steps=(Step("build", "tag2"),))
        app = LauncherApp(planner, operations=planner)
        async with app.run_test(size=size) as pilot:
            await select_workspace(pilot, app, Workspace.JOBS)
            await pilot.press("enter")
            original = app.screen
            await activate(pilot, pointer, "#job-retry_failed", "f")
            assert "tag2" in rendered(app)
            assert "tag1" not in rendered(app)
            assert not planner.approvals
            await activate(pilot, pointer, "#review-retry", "tab", "enter")

            assert planner.approvals[0][0] == planner.plan
            progress = app.screen
            await activate(pilot, pointer, "#review-job", "j")
            assert "exact-job" in rendered(app)
            await activate(pilot, pointer, "#job-back", "escape")
            assert app.screen is progress
            await activate(pilot, pointer, "#review-back", "escape")
            assert app.screen is original
            assert "job1" in rendered(app)
            assert ("job", "job.retry_failed", "review") in edges()
            assert ("profiles", "shell.prepare", "review") in edges()
            assert ("review", "review.job", "job") in edges()

    asyncio.run(run())
