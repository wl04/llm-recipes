import asyncio
from contextlib import nullcontext
from dataclasses import replace
from pathlib import Path
from threading import Event

import pytest

from llm_recipes import bootstrap
from llm_recipes.application.contracts import Job, JobState, Receipt, Workspace
from llm_recipes.bootstrap import launcher
from llm_recipes.domain.contracts import Problem, Reason
from llm_recipes.infrastructure.processes import Result
from llm_recipes.tui.app import LauncherApp
from llm_recipes.tui.workspaces.jobs.commands import JobCommands
from tests.instances.external import External, Hardware
from tests.tui.navigation import select_workspace
from tests.tui.runtimes.test_build_admission import build
from tests.tui.shell.test_shell import rendered
from tests.tui.waits import wait_until


@pytest.mark.parametrize("access", ["locked", "cached", "expires", "cancelled"])
def test_build_requests_only_required_sudo_and_runs_the_approved_job_in_session(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, access: str
) -> None:
    external = External(base=True)
    prompts = 0
    granted = access in {"cached", "expires"}

    def docker(argv: tuple[str, ...], *, foreground: bool = False) -> Result:
        nonlocal prompts, granted
        if argv[0] == "/usr/bin/docker":
            return Result(1, err="permission denied")
        if argv == ("/usr/bin/sudo", "-V"):
            return Result(0, "Sudo version 1.9.17p2")
        if foreground:
            assert argv == ("/usr/bin/sudo", "-v")
            prompts += 1
            if access == "cancelled":
                raise KeyboardInterrupt
            granted = True
            return Result(0)
        assert argv[:4] == ("/usr/bin/sudo", "-n", "-N", "--")
        if not granted:
            return Result(1, err="sudo: a password is required")
        return external(argv[4:])

    backend = launcher(
        None, False, authority=tmp_path / "authority", host=Hardware(tmp_path), run=docker
    )
    backend.store.initialize()
    ui = LauncherApp(
        backend,
        operations=backend.operations(spawn=lambda *_: pytest.fail("Detached sudo build")),
        runtimes=backend.runtimes(),
        recovery=backend.job_recovery(),
        admit_session_build=backend.admit_session_build,
        run_here=backend.run_docker_job_here,
        authenticate=backend.authenticate,
    )
    monkeypatch.setattr(bootstrap, "require_foreground_terminal", lambda: None)
    monkeypatch.setattr(ui, "suspend", nullcontext)

    async def exercise() -> None:
        nonlocal granted
        async with ui.run_test(size=(80, 24)) as pilot:
            await select_workspace(pilot, ui, Workspace.RUNTIMES)
            pane = ui.screen
            if not granted:
                await wait_until(pilot, lambda: "Enter Review build" in rendered(ui), "locked plan")
                await pilot.press("r")
                await ui.workers.wait_for_complete()
                assert prompts == 0
                await pilot.press("enter")
                if access == "cancelled":
                    assert "Authentication cancelled" in rendered(ui)
                    assert not backend.jobs.recent()
                    assert prompts == 1
                    return
            await wait_until(pilot, lambda: "Enter Build v2.10.1" in rendered(ui), "visible plan")
            assert not backend.jobs.recent()
            assert prompts == int(access == "locked")
            if access == "expires":
                granted = False

            await pilot.press("enter")
            await wait_until(pilot, lambda: "built locally" in rendered(ui), "session build")

            assert ui.screen is pane
            assert prompts == int(access != "cached")
            (job,) = backend.jobs.recent()
            assert job.state == JobState.SUCCEEDED
            assert "Enter Build" not in rendered(ui)
            assert "Done" not in rendered(ui).splitlines()[-1]
            assert "Check session access" not in rendered(ui)
            assert "Run in this session" not in rendered(ui)

    asyncio.run(exercise())


@pytest.mark.parametrize("failure", ["after admission", "before prompt", "changed selection"])
def test_build_preserves_receipt_without_prompting_when_session_identity_is_unconfirmed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, failure: str
) -> None:
    backend, _, _ = build(tmp_path)
    queued = Event()
    checking = Event()
    finish = Event()
    runs: list[Job] = []
    inspect = JobCommands.receipt_job

    def read(commands: JobCommands, receipt: Receipt) -> Job | Receipt:
        if failure == "after admission" or (queued.is_set() and failure == "before prompt"):
            raise Problem(Reason.CHANGED, "Job identity changed")
        if queued.is_set() and failure == "changed selection":
            checking.set()
            assert finish.wait(10)
        return inspect(commands, receipt)

    def run(job: Job) -> Job:
        runs.append(job)
        queued.set()
        raise Problem(Reason.INTERACTIVE, "Foreground grant expired")

    monkeypatch.setattr(JobCommands, "receipt_job", read)
    app = LauncherApp(
        backend,
        operations=backend.operations(spawn=lambda *_: pytest.fail("Detached sudo build")),
        runtimes=backend.runtimes(),
        recovery=backend.job_recovery(),
        admit_session_build=backend.admit_session_build,
        run_here=run,
        authenticate=lambda: pytest.fail("Prompt without a matching selection"),
    )
    monkeypatch.setattr(app, "suspend", nullcontext)

    async def exercise() -> None:
        async with app.run_test(size=(80, 24)) as pilot:
            await select_workspace(pilot, app, Workspace.RUNTIMES)
            await wait_until(pilot, lambda: "Enter Build" in rendered(app), "visible decision")
            try:
                await pilot.press("enter")
                if failure == "changed selection":
                    await wait_until(pilot, checking.is_set, "pending job identity check")
                    await pilot.press("down")
                    await wait_until(
                        pilot, lambda: "Enter Build v0.2.33" in rendered(app), "Strata"
                    )
                else:
                    await wait_until(
                        pilot, lambda: "job details unavailable" in rendered(app), "job"
                    )
            finally:
                finish.set()
            await app.workers.wait_for_complete()

            (job,) = backend.jobs.recent()
            assert job.state == JobState.QUEUED
            assert runs == ([] if failure == "after admission" else [job])
            assert "Not admitted" not in rendered(app)
            assert {r.job_id for r in app.build_state.receipts.values()} == {job.id}

    asyncio.run(exercise())


def test_refresh_reviews_new_inputs_when_previous_job_history_was_cleared(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    external = External(base=True)
    backend = launcher(None, False, authority=tmp_path / "authority", run=external)
    backend.store.initialize()
    app = LauncherApp(
        backend, operations=backend.operations(spawn=lambda *_: None), runtimes=backend.runtimes()
    )

    async def exercise() -> None:
        async with app.run_test(size=(80, 24)) as pilot:
            await select_workspace(pilot, app, Workspace.RUNTIMES)
            await wait_until(pilot, lambda: "Enter Build" in rendered(app), "initial plan")
            await pilot.press("enter")
            await wait_until(
                pilot,
                lambda: "Radiance v2.10.1 Queued" in " ".join(rendered(app).split()),
                "queued row",
            )
            monkeypatch.setattr(
                JobCommands,
                "receipt_job",
                lambda _, receipt: replace(receipt, history_cleared=True),
            )
            await pilot.press("r")
            await wait_until(pilot, lambda: "History cleared" in rendered(app), "cleared receipt")
            assert "Radiance v2.10.1 Available" in " ".join(rendered(app).split())
            await pilot.press("right", "left", "r")
            await wait_until(pilot, lambda: "History cleared" in rendered(app), "same digest")
            assert "Enter Build" not in rendered(app)

            external.base = False
            await pilot.press("r")

            await wait_until(pilot, lambda: "Enter Build" in rendered(app), "new decision")
            assert "download the base" in rendered(app)
            assert len(backend.jobs.recent()) == 1

    asyncio.run(exercise())
