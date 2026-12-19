import asyncio
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager, nullcontext
from dataclasses import replace
from pathlib import Path

import pytest
from textual.pilot import Pilot
from textual.widgets import OptionList

from llm_recipes import bootstrap
from llm_recipes.application.contracts import Job, JobState, Workspace
from llm_recipes.application.runtimes.workspace import Family, RuntimeWorkspace
from llm_recipes.bootstrap import Launcher, launcher
from llm_recipes.domain.contracts import Problem, Reason
from llm_recipes.infrastructure.processes import Result, Runner
from llm_recipes.tui.app import LauncherApp
from llm_recipes.tui.reviews.view import ReviewScreen
from llm_recipes.tui.workspaces.runtimes import Versions
from tests.instances.external import External, Hardware
from tests.instances.test_prepare import selected
from tests.instances.test_runtime import install
from tests.runtimes.test_workspace import release_row, workspace
from tests.tui.navigation import select_workspace
from tests.tui.shell.test_shell import BREAKPOINTS, PRINCIPAL, check_bar, click_action, rendered
from tests.tui.waits import wait_until


@asynccontextmanager
async def versions(
    backend: Launcher, size: tuple[int, int] = (80, 24), theme: str = "textual-dark"
) -> AsyncIterator[tuple[LauncherApp, Pilot[None]]]:
    app = LauncherApp(
        backend,
        authenticate=backend.authenticate,
        operations=backend.operations(spawn=lambda *_: None),
    )
    app.theme = theme
    snapshot = backend.observe(Workspace.RUNTIMES)
    assert app.commands
    async with asyncio.timeout(15), app.run_test(size=size) as pilot:
        await pilot.pause()
        await app.push_screen(
            Versions(app.reads, app.commands, workspace(backend), snapshot, snapshot.rows[0])
        )
        await pilot.pause()
        yield app, pilot


def runtime_without_models(tmp_path: Path, run: External) -> Launcher:
    backend = launcher(
        None, False, authority=tmp_path / "authority", host=Hardware(tmp_path), run=run
    )
    backend.store.initialize()
    install(backend, tmp_path / "source")
    return backend


def check_selected_version(app: LauncherApp, bundle: str) -> None:
    text = check_bar(app)
    assert bundle in text
    assert "No profiles" in text


async def check_build_review(app: LauncherApp, pilot: Pilot[None], bundle: str) -> None:
    assert app.focused is app.screen.query_one("#review-back")
    text = check_bar(app)
    assert "Approve build only" in text
    assert bundle in text
    await pilot.press("shift+tab", "end")
    effects = rendered(app)
    assert "pull-base" in effects
    assert "build-image" in effects
    assert "Transfer: unknown" in effects


@pytest.mark.parametrize("size", PRINCIPAL)
@pytest.mark.parametrize("pointer", [False, True])
def test_build_reviews_exact_bundle_without_models(
    tmp_path: Path, size: tuple[int, int], pointer: bool
) -> None:
    run = External()
    backend = runtime_without_models(tmp_path, run)
    release = release_row(workspace(backend))
    theme = "textual-light" if pointer else "textual-dark"

    async def run_ui() -> None:
        async with versions(backend, size, theme) as (app, pilot):
            check_bar(app)
            await pilot.press("i", "b", "g", "y")
            assert app.screen.id == "versions"
            assert "Choose version" in rendered(app)
            if pointer:
                assert await pilot.click("#versions-select")
                assert await pilot.click("#picker-back")
            else:
                await pilot.press("v", "escape")
            assert "Build only…" not in rendered(app)
            if pointer:
                assert await pilot.click("#versions-select")
                assert await pilot.click("#picker-choose")
            else:
                await pilot.press("v", "enter")
            await pilot.press("r")
            check_selected_version(app, release.runtime.bundle)
            if pointer:
                assert await click_action(pilot, "#versions-build")
            else:
                await pilot.press("b")
            await pilot.pause()
            await check_build_review(app, pilot, release.runtime.bundle)
            await pilot.press("escape", "?", "escape")
            assert release.runtime.bundle in rendered(app)
            if pointer:
                assert await pilot.click("#versions-back")
            else:
                await pilot.press("escape")
            assert len(app.screen_stack) == 1

    asyncio.run(run_ui())
    assert not run.effects


@pytest.mark.parametrize("size", PRINCIPAL)
@pytest.mark.parametrize("pointer", [False, True])
def test_build_reviews_packaged_release_from_a_fresh_runtime_list(
    tmp_path: Path, size: tuple[int, int], pointer: bool
) -> None:
    run = External(base=True)
    backend = launcher(None, False, authority=tmp_path / "authority", run=run)
    backend.store.initialize()

    async def run_ui() -> None:
        async with versions(backend, size) as (app, pilot):
            assert "v2.10.1 / Available" in rendered(app)
            if pointer:
                assert await pilot.click("#versions-select")
                assert await pilot.click("#picker-choose")
            else:
                await pilot.press("v", "enter")
            await app.workers.wait_for_complete()
            assert "No profiles" in rendered(app)
            if pointer:
                assert await click_action(pilot, "#versions-build")
            else:
                await pilot.press("b")
            await app.workers.wait_for_complete()
            assert "Approve build only" in rendered(app)
            text = rendered(app)
            assert "Wrap the pinned Radiance base image" in text
            assert "docker.io/stilldeadcode/radiance@sha256:" in text
            await pilot.press("shift+tab", "end")
            assert "register-packaged-bundle" in rendered(app)
            assert "build-image" in rendered(app)

    asyncio.run(run_ui())
    assert not run.effects
    assert not backend.store.roots.data.joinpath("bundles").exists()


@pytest.mark.parametrize("size", PRINCIPAL)
@pytest.mark.parametrize("pointer", [False, True])
@pytest.mark.parametrize("sudo_rs", [False, True], ids=["sudo", "sudo-rs"])
def test_build_resumes_same_packaged_job_when_detached_access_fails(
    tmp_path: Path,
    size: tuple[int, int],
    pointer: bool,
    sudo_rs: bool,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    run = External(base=True)
    prefix = ("/usr/bin/sudo", "-n", "--") if sudo_rs else ("/usr/bin/sudo", "-n", "-N", "--")
    version = "sudo-rs 0.2.14" if sudo_rs else "Sudo version 1.9.17p2"
    prompt = "interactive authentication is required" if sudo_rs else "a password is required"

    def docker(granted: bool) -> Runner:
        def invoke(argv: tuple[str, ...], *, foreground: bool = False) -> Result:
            assert not foreground
            if argv[0] == "/usr/bin/docker":
                return Result(1, err="permission denied")
            if argv == ("/usr/bin/sudo", "-V"):
                return Result(0, version)
            assert argv[: len(prefix)] == prefix
            if not granted:
                return Result(1, err=f"sudo: {prompt}")
            return run(argv[len(prefix) :])

        return invoke

    backend = launcher(None, False, authority=tmp_path / "authority", run=docker(True))
    backend.store.initialize()
    denied = docker(False)
    detached = replace(backend, docker=replace(backend.docker, run=denied, long_run=denied))
    refusals: list[str] = []

    def spawn(key: str, revision: int) -> None:
        with pytest.raises(Problem) as refused:
            detached.run_worker(key, revision)
        assert refused.value.reason == Reason.INTERACTIVE
        refusals.append(key)

    monkeypatch.setattr(bootstrap, "require_foreground_terminal", lambda: None)
    ui = LauncherApp(
        backend,
        operations=backend.operations(spawn=spawn),
        run_here=backend.run_docker_job_here,
        check_access=backend.check_docker_job_access,
    )
    ui.theme = "textual-light" if pointer else "textual-dark"

    async def exercise() -> None:
        async with asyncio.timeout(15), ui.run_test(size=size) as pilot:
            await ui.workers.wait_for_complete()
            await select_workspace(pilot, ui, Workspace.RUNTIMES)
            await ui.workers.wait_for_complete()
            await pilot.press("b", "enter")
            await ui.workers.wait_for_complete()
            assert "Approve build only" in rendered(ui)
            screen = ui.screen
            assert isinstance(screen, ReviewScreen)
            assert screen.submission is not None
            submission_id = screen.submission.id
            assert await pilot.click("#review-build")
            await wait_until(pilot, lambda: "View job" in check_bar(ui), "admitted build job")
            assert await pilot.click("#review-job")
            await ui.workers.wait_for_complete()
            (queued,) = backend.jobs.recent()
            assert (queued.state, queued.revision) == (JobState.QUEUED, 1)
            assert refusals == [queued.id]
            assert not run.effects
            assert not backend.store.roots.data.joinpath("bundles").exists()

            if pointer:
                assert await pilot.click("#job-check_access")
            else:
                await pilot.press("k", "k")
            await ui.workers.wait_for_complete()
            assert backend.jobs.inspect_job(queued.id) == queued
            assert not run.effects
            assert "Run in this session" in check_bar(ui)
            assert "--foreground" not in rendered(ui)
            if pointer:
                assert await pilot.click("#job-run_here", times=2)
            else:
                await pilot.press("x", "x")
            await ui.workers.wait_for_complete()

            (finished,) = backend.jobs.recent()
            assert (finished.id, finished.review.digest) == (queued.id, queued.review.digest)
            assert finished.state == JobState.SUCCEEDED
            while "Succeeded" not in rendered(ui):
                await pilot.pause(0.05)
            assert refusals == [queued.id]
            assert run.effects == ["build"]
            receipt = backend.jobs.inspect_submission(submission_id)
            assert receipt is not None
            assert (receipt.job_id, receipt.disposition) == (queued.id, "succeeded")
            assert receipt.digest == queued.review.digest

    asyncio.run(exercise())


@pytest.mark.parametrize(("size", "pointer"), [(PRINCIPAL[0], False), (PRINCIPAL[1], True)])
def test_run_here_observes_the_normal_workers_claim_when_the_action_is_stale(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, size: tuple[int, int], pointer: bool
) -> None:
    external = External(base=True)
    backend = launcher(None, False, authority=tmp_path / "authority", run=external)
    backend.store.initialize()
    attempted: list[Job] = []

    def run_here(job: Job) -> Job:
        attempted.append(job)
        return backend.run_docker_job_here(job)

    monkeypatch.setattr(bootstrap, "require_foreground_terminal", lambda: None)
    ui = LauncherApp(
        backend,
        operations=backend.operations(spawn=lambda *_: None),
        check_access=backend.check_docker_job_access,
        run_here=run_here,
        authenticate=lambda: pytest.fail("The stale Run action must not authenticate"),
    )
    # Keep the pre-claim Job in the view until the operator invokes Run.
    monkeypatch.setattr(ui, "poll", lambda: None)

    async def run() -> None:
        async with asyncio.timeout(15), ui.run_test(size=size) as pilot:
            await select_workspace(pilot, ui, Workspace.RUNTIMES)
            await pilot.press("b", "enter")
            await wait_until(pilot, lambda: "Approve build only" in rendered(ui), "build review")
            screen = ui.screen
            assert isinstance(screen, ReviewScreen)
            assert screen.submission is not None
            submission_id = screen.submission.id
            assert await pilot.click("#review-build")
            await wait_until(pilot, lambda: "View job" in rendered(ui), "admission")
            await pilot.press("j", "k")
            await wait_until(pilot, lambda: "Run in this session" in check_bar(ui), "access check")
            (queued,) = backend.jobs.recent()
            original = backend.jobs.inspect_submission(submission_id)
            assert original is not None
            assert original.job_id == queued.id
            assert not external.effects

            won = await asyncio.to_thread(backend.run_worker, queued.id, queued.revision)
            assert won.state == JobState.SUCCEEDED
            assert "Run in this session" in check_bar(ui)
            if pointer:
                assert await pilot.click("#job-run_here")
            else:
                await pilot.press("x")
            await wait_until(pilot, lambda: "Succeeded" in rendered(ui), "normal worker result")

            assert attempted == [queued]
            assert backend.jobs.recent() == (won,)
            assert external.effects == ["build"]
            assert backend.jobs.inspect_submission(submission_id) == replace(
                original, disposition="succeeded"
            )

    asyncio.run(run())


@pytest.mark.parametrize("size", PRINCIPAL)
@pytest.mark.parametrize("pointer", [False, True])
def test_build_review_requires_explicit_authentication_when_sudo_rs_needs_a_grant(
    tmp_path: Path, size: tuple[int, int], pointer: bool, monkeypatch: pytest.MonkeyPatch
) -> None:
    class SudoRs(External):
        challenges = 0

        def __call__(self, argv: tuple[str, ...], *, foreground: bool = False) -> Result:
            if argv[0] == "/usr/bin/docker":
                return Result(1, err="permission denied")
            if argv == ("/usr/bin/sudo", "-V"):
                assert not foreground
                return Result(0, "sudo-rs 0.2.14-1ubuntu4.2\n")
            if argv == ("/usr/bin/sudo", "-v"):
                assert foreground
                self.challenges += 1
                return Result(0)
            if argv[:4] == ("/usr/bin/sudo", "-n", "-N", "--"):
                return Result(1, err="invalid option provided\nusage: sudo -h | -K | -k | -V\n")
            assert not foreground
            assert argv[:3] == ("/usr/bin/sudo", "-n", "--")
            if not self.challenges:
                return Result(1, err="sudo: interactive authentication is required\n")
            return super().__call__(argv[3:])

    run = SudoRs(base=True)
    backend = launcher(None, False, authority=tmp_path / "authority", run=run)
    backend.store.initialize()

    async def run_ui() -> None:
        async with versions(backend, size) as (app, pilot):
            monkeypatch.setattr(app, "suspend", nullcontext)
            await pilot.press("v", "enter")
            await app.workers.wait_for_complete()
            await pilot.press("b")
            await app.workers.wait_for_complete()

            assert "Authenticate and inspect" in rendered(app)
            assert run.challenges == 0
            assert "Approve build only" not in rendered(app)

            if pointer:
                assert await pilot.click("#review-authenticate")
            else:
                await pilot.press("a")
            await app.workers.wait_for_complete()

            assert run.challenges == 1
            assert "Approve build only" in rendered(app)

    asyncio.run(run_ui())
    assert not backend.jobs.recent()
    assert not run.effects


@pytest.mark.layout
@pytest.mark.parametrize("size", BREAKPOINTS)
def test_versions_show_exact_bundle_and_scrollable_build_effects_at_breakpoints(
    tmp_path: Path, size: tuple[int, int]
) -> None:
    run = External()
    backend = runtime_without_models(tmp_path, run)
    release = release_row(workspace(backend))

    async def run_ui() -> None:
        async with versions(backend, size, "textual-light") as (app, pilot):
            check_bar(app)
            assert "Choose version" in rendered(app)
            await pilot.press("v")
            assert app.focused is app.screen.query_one(OptionList)
            assert release.runtime.release in rendered(app)
            await pilot.press("enter")
            check_selected_version(app, release.runtime.bundle)
            await pilot.press("b")
            await check_build_review(app, pilot, release.runtime.bundle)

    asyncio.run(run_ui())
    assert not run.effects


def test_install_shows_prebuilt_limit_and_offline_blocker_without_fallback(tmp_path: Path) -> None:
    backend, _ = selected(tmp_path, External())

    async def run_ui() -> None:
        async with versions(replace(backend, offline=True)) as (app, pilot):
            await pilot.press("v", "enter")
            assert await pilot.click("#install-strategy #label")
            options = app.screen.query_one("#install-strategy OptionList", OptionList)
            assert "Build locally" in rendered(app)
            assert await pilot.click(options, offset=(1, 1))
            await pilot.press("i")
            assert "No trusted published" in rendered(app)
            assert "Approve build only" not in rendered(app)
            await pilot.press("escape", "b")
            assert "Offline" in rendered(app)
            assert "Blocked:" in rendered(app)
            assert "Approve build only" not in rendered(app)

    asyncio.run(run_ui())


def test_refresh_marks_replaced_bundle_unavailable_without_switching(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    backend, _ = selected(tmp_path, External())
    service = workspace(backend)
    family = service.family(backend.observe(Workspace.RUNTIMES).rows[0].key)
    (release,) = family.releases

    def read_family(_workspace: RuntimeWorkspace, key: str) -> Family:
        assert key == family.id
        return family

    monkeypatch.setattr(RuntimeWorkspace, "family", read_family)

    async def run_ui() -> None:
        nonlocal family
        async with versions(backend) as (app, pilot):
            await pilot.press("v", "enter")
            other = replace(release, runtime=replace(release.runtime, bundle="a" * 64))
            family = replace(family, releases=(other,))
            await pilot.press("r", "i", "b", "g")
            assert app.screen.id == "versions"
            assert "Selection unavailable" in rendered(app)
            assert release.runtime.bundle in rendered(app)
            await pilot.press("v", "enter")
            assert app.screen.id == "picker"
            await pilot.press("down", "enter")
            assert other.runtime.bundle in rendered(app)

    asyncio.run(run_ui())


@pytest.mark.parametrize("missing", [True, False])
def test_compare_reports_evidence_without_switching_profiles(tmp_path: Path, missing: bool) -> None:
    backend, profile = selected(tmp_path, External())
    if missing:
        (tmp_path / "model.gguf").unlink()

    async def run_ui() -> None:
        async with versions(backend) as (app, pilot):
            await pilot.press("v", "enter", "c")
            text = rendered(app)
            assert "If switched" in text
            assert "Local" in text
            if missing:
                assert "Cannot compare" in text
            else:
                for label in ("Reuse", "Conversion", "Relaunch", "Verification"):
                    assert label in text
            await pilot.press("r")
            assert "If switched" not in rendered(app)

    asyncio.run(run_ui())
    assert backend.profiles().get(profile.id) == profile
