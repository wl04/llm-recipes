import asyncio
import os
import shlex
import shutil
from dataclasses import replace
from pathlib import Path
from tempfile import gettempdir
from types import SimpleNamespace

import pytest
from textual.pilot import Pilot
from textual.widgets import Input, Static

from llm_recipes.adapters import strata
from llm_recipes.application.catalog import Kind
from llm_recipes.application.contracts import GPU, Job, JobState, Request, Workspace
from llm_recipes.application.verification import Verifier
from llm_recipes.bootstrap import Launcher, launcher
from llm_recipes.domain.contracts import Review
from llm_recipes.tui.app import LauncherApp
from llm_recipes.tui.reviews.view import ReviewScreen
from tests.adapters.strata.fixture import gguf
from tests.instances.external import DEVICE, IMAGE, External, Hardware
from tests.instances.test_lifecycle import ready
from tests.instances.test_runtime import preview
from tests.runtimes.test_workspace import RUNTIMES
from tests.tui.instances.test_lifecycle import SIZES
from tests.tui.instances.test_managed import activate, settle
from tests.tui.navigation import activate_action
from tests.tui.profiles.test_editor import select, ui
from tests.tui.shell.test_shell import PRINCIPAL, check_bar, click_action, rendered
from tests.tui.waits import wait_for_profile, wait_until


@pytest.mark.layout
def test_first_use_lists_each_gpu_with_its_own_vram_after_resize(tmp_path: Path) -> None:
    class MultiGPU(Hardware):
        def gpus(self) -> tuple[GPU, ...]:
            return tuple(
                replace(DEVICE, pci=f"0000:0{i}:00.0", unique_id=i, vram_bytes=gib << 30)
                for i, gib in enumerate((16, 16, 24, 32, 48, 64, 80, 96), start=1)
            )

    backend = launcher(
        None, False, authority=tmp_path / "authority", host=MultiGPU(tmp_path), run=External()
    )
    backend.store.initialize()
    app = ui(backend)

    async def exercise() -> None:
        async with app.run_test(size=(120, 30)) as pilot:
            await wait_until(pilot, lambda: app.focused is app.first_use, "first use")
            text = rendered(app)
            assert "8 GPUs" in text
            assert "0000:01:00.0" in text
            assert "0000:02:00.0" in text
            assert "0000:08:00.0" in text
            assert "96.00 GiB" in text
            assert "Memory" in text
            assert "Storage" in text

            await pilot.resize_terminal(80, 24)
            pane = app.summary_panes[Workspace.PROFILES]
            assert "8 GPUs" in rendered(app)
            assert "0000:01:00.0" in rendered(app)
            await pilot.press("tab")
            assert app.focused is pane
            await pilot.press("end")
            await wait_until(pilot, lambda: "0000:08:00.0" in rendered(app), "last GPU")
            assert "96.00 GiB" in rendered(app)
            assert "8 GPUs" in rendered(app)

    asyncio.run(exercise())


@pytest.mark.layout
def test_first_use_reflows_device_facts_when_crossing_wide_breakpoint(tmp_path: Path) -> None:
    backend = launcher(
        None, False, authority=tmp_path / "authority", host=Hardware(tmp_path), run=External()
    )
    backend.store.initialize()
    app = ui(backend)

    async def exercise() -> None:
        async with app.run_test(size=(120, 30)) as pilot:
            await wait_until(pilot, lambda: app.focused is app.first_use, "first use")
            for width, height in ((80, 24), (120, 30)):
                await pilot.resize_terminal(width, height)
                lines = rendered(app).splitlines()
                gpu = next(line for line in lines if "GPU" in line)
                assert ("Storage" in gpu) == (width == 120)
                assert "GiB free" in rendered(app)
                assert app.focused is app.first_use

    asyncio.run(exercise())


async def capture(app: LauncherApp, pilot: Pilot[None], directory: Path | None, stage: str) -> None:
    if directory is None:
        return
    assert directory.is_relative_to(Path(gettempdir()).resolve())
    assert not directory.is_relative_to(Path(__file__).resolve().parents[3])
    directory.mkdir(exist_ok=True)
    original = app.size
    theme = app.theme
    for mode in ("dark", "light"):
        app.theme = f"textual-{mode}"
        for width, height in SIZES:
            await pilot.resize_terminal(width, height)
            await settle(pilot)
            check_bar(app)
            path = directory / f"{stage}-{mode}-{width}x{height}.svg"
            path.write_text(app.export_screenshot(), encoding="utf-8")
    app.theme = theme
    await pilot.resize_terminal(*original)
    await settle(pilot)


def reviewed(app: LauncherApp, operation: str) -> Review:
    assert isinstance(app.screen, ReviewScreen)
    assert app.screen.submission
    review = app.screen.submission.review
    assert review.operation == operation
    assert not review.blockers
    assert app.focused is app.screen.query_one("#review-back")
    check_bar(app)
    return review


async def approve_and_finish(
    backend: Launcher, pilot: Pilot[None], pointer: bool, action: str, review: Review
) -> Job:
    screen = pilot.app.screen
    assert isinstance(screen, ReviewScreen)
    assert not any(job.review.operation == review.operation for job in backend.jobs.recent())
    await activate(pilot, pointer, f"#review-{action}", "tab", "enter")
    assert screen.receipt
    (queued,) = [job for job in backend.jobs.recent() if job.review.operation == review.operation]
    assert queued.id == screen.receipt.job_id
    assert queued.review == review
    assert queued.state == JobState.QUEUED
    finished = backend.run_worker(queued.id, queued.revision)
    assert finished.state == JobState.SUCCEEDED, finished.progress
    return finished


async def register_model(
    backend: Launcher, app: LauncherApp, pilot: Pilot[None], pointer: bool, source: Path
) -> str:
    source.write_bytes(gguf())
    await pilot.press("alt+i")
    await settle(pilot)
    dialog = app.screen
    assert dialog.id == "import_gguf"
    dialog.query_one(Input).value = shlex.quote(str(source))
    await pilot.press("enter")
    await wait_until(
        pilot, lambda: "Choose a transfer mode" in rendered(app), "model import review"
    )
    assert source.name in rendered(app)
    assert not backend.jobs.recent()

    button = dialog.query_one("#import_gguf-symlink")
    if pointer:
        assert await click_action(pilot, "#import_gguf-symlink")
    else:
        button.focus()
        await pilot.press("enter")
    await wait_until(pilot, lambda: "Transfer: Symlink" in rendered(app), "symlink preview")
    assert not backend.jobs.recent()
    if pointer:
        assert await click_action(pilot, "#import_gguf-review_symlink")
        assert await click_action(pilot, "#import_gguf-approve_symlink")
    else:
        await activate_action(pilot, app, "import_gguf.review_symlink")
        await activate_action(pilot, app, "import_gguf.approve_symlink")
    await wait_until(pilot, lambda: "Queued" in rendered(app), "queued import")
    (job,) = backend.jobs.recent()
    assert job.review.operation == "models.import"
    assert dict(job.review.facts)["mode"] == "symlink"
    await activate(pilot, pointer, "#import_gguf-job", "j")
    await wait_until(pilot, lambda: job.id in rendered(app), "exact import job detail")
    assert app.screen.id == "job"
    await pilot.press("escape")
    assert app.screen is dialog
    assert backend.jobs.recent()[0].state == JobState.QUEUED
    finished = await asyncio.to_thread(backend.run_worker, job.id, job.revision)
    assert finished.state == JobState.SUCCEEDED, finished.progress
    await wait_until(pilot, lambda: "Succeeded" in rendered(app), "completed import")
    assert source.exists()
    await pilot.press("escape")
    await settle(pilot)
    models = backend.materials(backend.store.identity()).models
    (registered,) = models.catalog.list(Kind.VARIANT)
    return registered.id


async def register_runtime(
    backend: Launcher, app: LauncherApp, pilot: Pilot[None], pointer: bool, source: Path
) -> str:
    source.mkdir()
    bundle = strata.stage(RUNTIMES / "strata", source)
    await pilot.press("ctrl+t")
    await settle(pilot)
    assert app.screen.id == "bundle"
    app.screen.query_one("#bundle-path", Input).value = str(source)
    await pilot.press("enter")
    digest = app.screen.query_one("#bundle-sha256", Input)
    assert digest.has_focus
    digest.value = bundle.sha256
    await settle(pilot)
    await activate(pilot, pointer, "#bundle-register", "ctrl+s")
    review = reviewed(app, "runtimes.install")
    assert bundle.sha256 in rendered(app)
    assert review.target == bundle.sha256
    assert [step.kind for step in review.steps] == ["materialize-bundle"]
    job = await approve_and_finish(backend, pilot, pointer, "register_bundle", review)
    await pilot.press("escape")
    await settle(pilot)
    assert app.screen.id == "bundle"
    await pilot.press("escape")
    assert await pilot.click("#bundle-discard")
    await settle(pilot)
    return str(dict(job.progress[0].outputs)["release"])


@pytest.mark.parametrize("size", PRINCIPAL)
def test_first_use_launches_saved_profile_after_registering_missing_resources_in_editor(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, size: tuple[int, int]
) -> None:
    def disk_usage(root: Path) -> SimpleNamespace:
        assert root.is_relative_to(tmp_path)
        return SimpleNamespace(free=128 << 30)

    monkeypatch.setattr(shutil, "disk_usage", disk_usage)
    run = External()
    backend = launcher(
        None, False, authority=tmp_path / "authority", host=Hardware(tmp_path), run=run
    )
    backend = replace(backend, verifier=Verifier(ready))
    backend.store.initialize()
    app = ui(backend)
    pointer = size == (80, 24)
    app.theme = "textual-light" if pointer else "textual-dark"
    samples = None
    if not pointer and os.environ.get("LLM_RECIPES_CAPTURE_FIRST_USE") == "1":
        samples = tmp_path / "first-use"

    async def exercise() -> None:
        async with asyncio.timeout(60), app.run_test(size=size) as pilot:
            await settle(pilot)
            welcome = rendered(app)
            assert "Create a profile" in welcome
            assert "gfx1201" in welcome
            assert "128.00 GiB free" in welcome
            assert not backend.jobs.recent()
            await capture(app, pilot, samples, "welcome")
            if pointer:
                assert await pilot.click("#first-use", offset=(3, 4))
            else:
                await pilot.press("n")
            await settle(pilot)
            assert app.screen.id == "editor"
            name = app.screen.query_one("#profile-name", Input)
            assert name.has_focus
            await pilot.press(*"local")
            assert name.value == "local"
            await capture(app, pilot, samples, "editor")

            model = await register_model(backend, app, pilot, pointer, tmp_path / "tiny.gguf")
            assert app.screen.id == "editor"
            assert app.screen.query_one("#profile-name", Input).value == "local"
            release = await register_runtime(backend, app, pilot, pointer, tmp_path / "source")
            assert app.screen.id == "editor"
            assert app.screen.query_one("#profile-name", Input).value == "local"
            for key in ("f2", "f3", "f4"):
                await select(pilot, key)
            estimate = rendered(app)
            assert "GPU" in estimate
            assert "Host" in estimate
            assert "context 8192" in estimate
            assert "Eligible" in estimate
            await capture(app, pilot, samples, "projection")

            jobs = backend.jobs.recent()
            assert len(jobs) == 2
            assert not backend.profiles().catalog.list(Kind.PROFILE)
            await activate(pilot, pointer, "#editor-save", "ctrl+s")
            (record,) = backend.profiles().catalog.list(Kind.PROFILE)
            profile = backend.profiles().get(record.id)
            await wait_for_profile(pilot, app, profile.id, profile.revision)
            assert app.table.selected
            assert app.table.selected.label == "local"
            assert profile.draft.model == model
            assert profile.draft.release == release
            assert profile.draft.device == DEVICE.claim
            assert backend.jobs.recent() == jobs
            assert not run.effects

            await activate(pilot, pointer, "#shell-prepare", "p")
            preparation = reviewed(app, "prepare")
            assert preparation.target == profile.id
            assert [step.kind for step in preparation.steps] == [
                "pull-base",
                "build-image",
                "convert",
            ]
            await approve_and_finish(backend, pilot, pointer, "prepare", preparation)
            await pilot.press("escape")
            await settle(pilot)
            assert not backend.observe(Workspace.INSTANCES).rows
            assert len(backend.jobs.recent()) == 3
            effects = list(run.effects)

            await activate(pilot, pointer, "#shell-start", "g")
            start = reviewed(app, "instances.start")
            assert start == preview(backend, Request("instances.start", profile.id))
            assert IMAGE in str(app.screen.query_one("#review-summary", Static).content)
            assert "127.0.0.1:5190" in rendered(app)
            assert run.effects == effects
            job = await approve_and_finish(backend, pilot, pointer, "start", start)
            (instance,) = backend.observe(Workspace.INSTANCES).rows
            container = str(dict(instance.details)["container"])
            assert dict(job.progress[0].outputs)["container"] == container
            await wait_until(pilot, lambda: "View job" in rendered(app), "View job action")
            assert "View job" in check_bar(app)
            await activate(pilot, pointer, "#review-job", "j")
            assert app.screen.id == "job"
            detail = str(app.screen.query_one("VerticalScroll Static", Static).content)
            assert job.id in detail
            assert container in detail
            assert "View instance" in rendered(app)
            await activate(pilot, pointer, "#job-instance", "v")
            assert app.screen.id == "logs"
            logs = rendered(app)
            assert f"Launch: {profile.id} r{profile.revision}" in logs
            assert "127.0.0.1:5190" in logs
            assert "loading" in logs
            assert "ready" in logs
            await pilot.press("escape")
            await settle(pilot)
            assert app.screen.id == "job"
            await pilot.press("escape", "escape")
            await settle(pilot)
            assert len(app.screen_stack) == 1
            assert app.tabs.active == Workspace.PROFILES
            assert app.table.target
            assert app.table.target.key == profile.id
            assert backend.profiles().get(profile.id) == profile

    asyncio.run(exercise())
