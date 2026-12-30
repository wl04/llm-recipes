import asyncio
from dataclasses import replace
from pathlib import Path

import pytest
from textual.widgets import OptionList

from llm_recipes.application.contracts import Job, JobState, Receipt, Workspace
from llm_recipes.application.jobs.operations import Controls
from llm_recipes.application.runtimes.workspace import RuntimeWorkspace
from llm_recipes.bootstrap import launcher
from llm_recipes.domain.contracts import Review
from llm_recipes.tui.app import LauncherApp
from llm_recipes.tui.workspaces.runtimes.build import RuntimeBuild
from tests.instances.external import External, Hardware
from tests.tui.navigation import select_workspace
from tests.tui.runtimes.test_build_admission import build, commands
from tests.tui.shell.test_shell import rendered
from tests.tui.waits import wait_until


def test_build_refreshes_storage_without_changing_approval_at_minimum_size(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from llm_recipes.application.runtimes.capacity import Capacity
    from llm_recipes.infrastructure.docker import Docker, Engine

    run = External()
    backend = launcher(
        None, False, authority=tmp_path / "authority", host=Hardware(tmp_path), run=run
    )
    backend.store.initialize()
    measured = Capacity(594 << 30, layout="shared")

    def capacity(_docker: Docker, engine: Engine) -> Capacity:
        assert engine.daemon == "daemon-a"
        return measured

    monkeypatch.setattr(Docker, "capacity", capacity)
    app = LauncherApp(backend, operations=backend.operations(), runtimes=backend.runtimes())

    async def exercise() -> None:
        nonlocal measured
        async with app.run_test(size=(80, 24)) as pilot:
            await select_workspace(pilot, app, Workspace.RUNTIMES)
            await wait_until(pilot, lambda: "Enter Build v2.10.1" in rendered(app), "build action")
            text = " ".join(rendered(app).split())
            assert "Base up to 438.71 MiB" in text
            assert "~160 GiB peak allowance" in text
            assert "594 GiB free (shared)" in text
            screen = app.screen
            assert isinstance(screen, RuntimeBuild)
            assert screen.submission
            digest = screen.submission.review.digest
            await pilot.press("s")
            details = " ".join(rendered(app).split())
            assert "594 GiB free (shared)" in details
            assert "Base up to 438.71 MiB" in details
            await pilot.press("s")

            measured = Capacity(8 << 30, layout="shared")
            await pilot.press("r")
            await wait_until(pilot, lambda: "Below allowance" in rendered(app), "low capacity")
            assert "594 GiB" not in rendered(app)
            assert "8 GiB free" in rendered(app)
            assert screen.submission
            assert screen.submission.review.digest == digest
            assert "Enter Build v2.10.1" in rendered(app)

            measured = Capacity(110 << 30, 431 << 30, "separate")
            await pilot.press("r")
            await wait_until(pilot, lambda: "431 GiB" in rendered(app), "separate image storage")
            assert "Docker 110 GiB" in rendered(app)
            assert "Enter Build v2.10.1" in rendered(app)
            assert not run.effects

    asyncio.run(exercise())


def test_build_keeps_a_delayed_worker_queued_without_prompting_for_session_access(
    tmp_path: Path,
) -> None:
    run = External(base=True)
    backend = launcher(
        None, False, authority=tmp_path / "authority", host=Hardware(tmp_path), run=run
    )
    backend.store.initialize()
    spawned: list[str] = []
    app = LauncherApp(
        backend,
        operations=backend.operations(spawn=lambda key, _: spawned.append(key)),
        runtimes=backend.runtimes(),
        check_access=backend.check_docker_job_access,
        run_here=backend.run_docker_job_here,
    )

    async def exercise() -> None:
        async with app.run_test(size=(80, 24)) as pilot:
            await select_workspace(pilot, app, Workspace.RUNTIMES)
            await wait_until(pilot, lambda: "Enter Build v2.10.1" in rendered(app), "build action")
            pane = app.screen
            assert not spawned

            await pilot.press("enter", "enter")
            await wait_until(pilot, lambda: "Queued" in rendered(app), "queued build")
            await pilot.press("r")
            await app.workers.wait_for_complete()

            assert app.screen is pane
            assert "Queued" in rendered(app)
            assert "Check session access" not in rendered(app)
            assert "Run in this session" not in rendered(app)
            assert "Authenticate" not in rendered(app)
            await pilot.press("s", "tab")
            focus = app.focused
            assert focus is not None
            assert focus.id == "review-back"
            await pilot.press("r")
            await app.workers.wait_for_complete()
            assert app.focused is focus
            await pilot.press("escape")
            assert pane.query_one("#build-releases").display
            await pilot.press("right")
            assert app.tabs.active == Workspace.INSTANCES
            await pilot.press("left")
            await wait_until(pilot, lambda: "Queued" in rendered(app), "same queued receipt")
            assert app.tabs.active == Workspace.RUNTIMES
            (job,) = backend.jobs.recent()
            assert spawned == [job.id]
            assert job.state == JobState.QUEUED
            assert not job.cancel_requested
            assert not run.effects

    asyncio.run(exercise())


def test_check_unlocks_release_navigation_when_saved_submission_was_admitted(
    tmp_path: Path,
) -> None:
    backend, intent, attempt = build(tmp_path)
    receipt = commands(backend).submit(intent, attempt, session_build=True)
    assert isinstance(receipt, Receipt)
    app = LauncherApp(
        backend,
        operations=backend.operations(spawn=lambda *_: None),
        recovery=backend.job_recovery(),
        runtimes=backend.runtimes(),
    )

    async def exercise() -> None:
        async with app.run_test(size=(80, 24)) as pilot:
            await wait_until(pilot, lambda: not app.first_read, "initial inventory")
            assert await pilot.click(app.tabs.get_tab(Workspace.RUNTIMES))
            await wait_until(pilot, lambda: "Check submission" in rendered(app), "saved attempt")
            assert app.screen.query_one(OptionList).disabled

            await pilot.press("k")
            await wait_until(pilot, lambda: "Queued" in rendered(app), "recovered receipt")

            assert not app.screen.query_one(OptionList).disabled
            await pilot.press("/", "z")
            await wait_until(pilot, lambda: "No matching releases" in rendered(app), "empty filter")
            await pilot.press("escape")
            await wait_until(pilot, lambda: "Queued" in rendered(app), "restored release")
            await pilot.press("down")
            await wait_until(pilot, lambda: "Enter Build v0.2.33" in rendered(app), "Strata")
            (job,) = backend.jobs.recent()
            assert job.id == receipt.job_id
            assert job.state == JobState.QUEUED

    asyncio.run(exercise())


@pytest.mark.parametrize(("admitted", "pointer"), [(True, False), (False, False), (False, True)])
def test_build_checks_only_the_original_attempt_when_the_admission_response_is_lost(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, admitted: bool, pointer: bool
) -> None:
    backend = launcher(None, False, authority=tmp_path / "authority", run=External(base=True))
    backend.store.initialize()
    calls: list[str] = []
    admit = Controls.approve

    def lose_response(controls: Controls, review: Review, submission_id: str) -> Receipt | Review:
        calls.append(submission_id)
        if admitted or len(calls) > 1:
            result = admit(controls, review, submission_id)
            if len(calls) > 1:
                return result
        raise OSError("Lost response")

    monkeypatch.setattr(Controls, "approve", lose_response)
    app = LauncherApp(
        backend,
        operations=backend.operations(spawn=lambda *_: None),
        recovery=backend.job_recovery(),
        runtimes=backend.runtimes(),
    )

    async def exercise() -> None:
        async with app.run_test(size=(80, 24)) as pilot:
            await select_workspace(pilot, app, Workspace.RUNTIMES)
            await wait_until(pilot, lambda: "Enter Build" in rendered(app), "build decision")
            pane = app.screen
            await pilot.press("enter")
            await wait_until(pilot, lambda: "Check submission" in rendered(app), "lost response")

            await pilot.press("enter", "r", "down", "enter")
            assert "Check submission" in rendered(app)
            assert "Build v" not in rendered(app)
            if pointer:
                assert await pilot.click("#review-check")
            else:
                await pilot.press("k")
            if not admitted:
                await wait_until(pilot, lambda: "Enter Build" in rendered(app), "retry decision")
                assert not backend.jobs.recent()
                assert len(calls) == 1
                await pilot.press("enter")
            await wait_until(pilot, lambda: "Queued" in rendered(app), "original receipt")

            assert app.screen is pane
            (job,) = backend.jobs.recent()
            (submission_id,) = set(calls)
            assert len(calls) == (1 if admitted else 2)
            receipt = backend.jobs.inspect_submission(submission_id)
            assert receipt is not None
            assert receipt.job_id == job.id
            assert not job.cancel_requested

    asyncio.run(exercise())


def test_build_explains_release_enter_without_submitting_when_help_opens(tmp_path: Path) -> None:
    backend = launcher(None, False, authority=tmp_path / "authority", run=External(base=True))
    backend.store.initialize()
    app = LauncherApp(
        backend,
        operations=backend.operations(spawn=lambda *_: None),
        runtimes=backend.runtimes(),
        profiles=backend.editor(),
    )

    async def exercise() -> None:
        async with app.run_test(size=(80, 24)) as pilot:
            await select_workspace(pilot, app, Workspace.RUNTIMES)
            await wait_until(pilot, lambda: "Enter Build" in rendered(app), "build decision")
            pane = app.screen
            await pilot.press("?")

            assert "Enter builds the highlighted release" in rendered(app)
            assert "Build v2.10.1" in rendered(app)
            assert "Approve" not in rendered(app)
            await pilot.press("escape")
            assert app.screen is pane
            assert app.focused is pane.query_one("#build-releases")
            assert not backend.jobs.recent()

    asyncio.run(exercise())


@pytest.mark.parametrize("mismatch", ["store", "job", "digest"])
def test_progress_refuses_session_recovery_when_receipt_returns_an_unrelated_job(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, mismatch: str
) -> None:
    backend = launcher(None, False, authority=tmp_path / "authority", run=External(base=True))
    backend.store.initialize()

    def wrong_job(job: Job) -> Job:
        if mismatch == "job":
            return replace(job, id="unrelated")
        if mismatch == "store":
            return replace(job, review=replace(job.review, store="elsewhere"))
        changed = replace(job.review, target="different release")
        assert changed.digest != job.review.digest
        return replace(job, review=changed)

    app = LauncherApp(
        backend,
        operations=backend.operations(spawn=lambda *_: None),
        runtimes=backend.runtimes(),
        run_here=lambda _: pytest.fail("Unrelated job must not run"),
        authenticate=lambda: pytest.fail("Unrelated job must not authenticate"),
    )

    async def exercise() -> None:
        async with app.run_test(size=(80, 24)) as pilot:
            await select_workspace(pilot, app, Workspace.RUNTIMES)
            await wait_until(pilot, lambda: "Enter Build" in rendered(app), "build decision")
            await pilot.press("enter")
            await wait_until(pilot, lambda: "Queued" in rendered(app), "queued build")
            (job,) = backend.jobs.recent()

            monkeypatch.setattr(Controls, "inspect_job", lambda *_: wrong_job(job))
            await pilot.press("r")
            await wait_until(pilot, lambda: "job details unavailable" in rendered(app), "refusal")
            assert "Run in this session" not in rendered(app)
            assert "Authenticate Docker" not in rendered(app)
            await pilot.press("g", "x")
            assert backend.jobs.recent() == (job,)

    asyncio.run(exercise())


def test_build_shows_the_recorded_blocker_when_the_first_step_cannot_start(tmp_path: Path) -> None:
    backend = launcher(None, False, authority=tmp_path / "authority", run=External(base=True))
    backend.store.initialize()
    app = LauncherApp(
        backend, operations=backend.operations(spawn=lambda *_: None), runtimes=backend.runtimes()
    )

    async def exercise() -> None:
        async with app.run_test(size=(80, 24)) as pilot:
            await select_workspace(pilot, app, Workspace.RUNTIMES)
            await wait_until(pilot, lambda: "Enter Build" in rendered(app), "build decision")
            await pilot.press("enter")
            await wait_until(pilot, lambda: "Queued" in rendered(app), "queued build")
            (job,) = backend.jobs.recent()
            assert backend.jobs.claim(job.id, job.revision, "worker", job.review.digest)
            backend.jobs.block(job.id, "worker", 0, "Installation directory unavailable")

            await pilot.press("r")
            await wait_until(pilot, lambda: "Blocked" in rendered(app), "blocked build")

            assert "Installation directory unavailable" in rendered(app)
            assert "Build v" not in rendered(app)

    asyncio.run(exercise())


def test_build_keeps_the_exact_target_visible_when_the_release_list_scrolls(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    backend = launcher(None, False, authority=tmp_path / "authority", run=External(base=True))
    backend.store.initialize()
    first = next(r for r in backend.runtimes().releases() if r.runtime.family == "radiance")
    others = tuple(
        replace(first, id=str(i), runtime=replace(first.runtime, bundle=str(i) * 64))
        for i in range(1, 5)
    )
    monkeypatch.setattr(RuntimeWorkspace, "releases", lambda *_: (first, *others))
    app = LauncherApp(
        backend, operations=backend.operations(spawn=lambda *_: None), runtimes=backend.runtimes()
    )

    async def exercise() -> None:
        async with app.run_test(size=(80, 24)) as pilot:
            await select_workspace(pilot, app, Workspace.RUNTIMES)
            await wait_until(pilot, lambda: "Enter Build" in rendered(app), "build decision")
            choices = app.screen.query_one("#build-releases", OptionList)
            choices.scroll_end(animate=False)
            await pilot.pause()

            assert choices.highlighted == 0
            assert choices.scroll_y > 0
            assert first.runtime.bundle[:8] in rendered(app)
            assert "Enter Build v2.10.1" in rendered(app)
            assert not backend.jobs.recent()

    asyncio.run(exercise())


@pytest.mark.layout
def test_build_restores_approval_only_after_the_decision_fits_without_scrolling(
    tmp_path: Path,
) -> None:
    backend = launcher(None, False, authority=tmp_path / "authority", run=External(base=False))
    backend.store.initialize()
    app = LauncherApp(
        backend, operations=backend.operations(spawn=lambda *_: None), runtimes=backend.runtimes()
    )

    async def exercise() -> None:
        async with app.run_test(size=(80, 24)) as pilot:
            await select_workspace(pilot, app, Workspace.RUNTIMES)
            await wait_until(pilot, lambda: "Enter Build" in rendered(app), "build decision")
            pane = app.screen
            summary = pane.query_one("#review-summary")

            # Details and the short decision share a viewport. Its extent can settle late.
            summary.styles.min_height = 30
            await wait_until(pilot, lambda: "Enlarge" in rendered(app), "clipped decision")
            assert "Enter Build" not in rendered(app)
            await pilot.press("enter")
            assert not backend.jobs.recent()

            summary.styles.min_height = None
            await wait_until(pilot, lambda: "Enter Build" in rendered(app), "restored decision")
            assert app.focused is pane.query_one("#build-releases")
            assert not backend.jobs.recent()

    asyncio.run(exercise())
