import asyncio
import os
import shutil
from dataclasses import replace
from pathlib import Path
from tempfile import gettempdir
from types import SimpleNamespace

import pytest
from textual.pilot import Pilot
from textual.widgets import Input, SelectionList, Static

from llm_recipes.adapters import strata
from llm_recipes.application.catalog import Kind
from llm_recipes.application.contracts import Job, JobState, Request, Workspace
from llm_recipes.application.models.registration import selection_key
from llm_recipes.application.verification import Verifier
from llm_recipes.bootstrap import Launcher, launcher
from llm_recipes.domain.contracts import Review, canonical
from llm_recipes.tui.app import LauncherApp
from llm_recipes.tui.reviews.view import ReviewScreen
from tests.adapters.strata.fixture import gguf
from tests.instances.external import DEVICE, IMAGE, External, Hardware
from tests.instances.test_lifecycle import ready
from tests.instances.test_runtime import preview
from tests.runtimes.test_workspace import RUNTIMES
from tests.tui.instances.test_lifecycle import SIZES
from tests.tui.instances.test_managed import activate, settle
from tests.tui.profiles.test_editor import select, ui
from tests.tui.shell.test_shell import PRINCIPAL, check_bar, rendered
from tests.tui.waits import wait_for_profile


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
    models = backend.materials(backend.store.identity()).models
    (variant,) = models.inspect(source).variants
    await pilot.press("ctrl+l")
    await settle(pilot)
    assert app.screen.id == "discover"
    app.screen.query_one(Input).value = str(source)
    await settle(pilot)
    await activate(pilot, pointer, "#discover-scan", "enter")
    choices = app.screen.query_one(SelectionList)
    assert choices.has_focus
    assert not choices.selected
    await pilot.press("space")
    assert choices.selected == [selection_key(variant)]
    await activate(pilot, pointer, "#discover-reference", "ctrl+e")
    review = reviewed(app, "models.add")
    assert source.name in rendered(app)
    assert dict(review.facts)["ownership"] == "external"
    assert dict(review.steps[-1].inputs)["variants"] == canonical(choices.selected)
    await approve_and_finish(backend, pilot, pointer, "reference", review)
    (model,) = backend.observe(Workspace.MODELS).rows
    assert dict(model.details)["ownership"] == "external"
    await pilot.press("escape")
    await settle(pilot)
    assert app.screen.id == "discover"
    await pilot.press("escape")
    await settle(pilot)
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
            assert "New profile" in welcome
            assert "gfx1201" in welcome
            assert "128.00 GiB free" in welcome
            assert not backend.jobs.recent()
            await capture(app, pilot, samples, "welcome")
            await activate(pilot, pointer, "#shell-new", "n")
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
            assert "View job" in rendered(app)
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
            await pilot.press("escape")
            await settle(pilot)
            assert len(app.screen_stack) == 1
            assert app.tabs.active == Workspace.PROFILES
            assert app.table.target
            assert app.table.target.key == profile.id
            assert backend.profiles().get(profile.id) == profile

    asyncio.run(exercise())
