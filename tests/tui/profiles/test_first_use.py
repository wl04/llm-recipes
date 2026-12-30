import asyncio
import os
import shlex
import shutil
from dataclasses import replace
from pathlib import Path
from tempfile import gettempdir
from threading import Event
from types import SimpleNamespace

import pytest
from textual.pilot import Pilot
from textual.widgets import Input, OptionList, Static, Tabs

from llm_recipes.adapters import strata
from llm_recipes.application.catalog import Kind
from llm_recipes.application.contracts import GPU, Job, JobState, Request, Snapshot, Workspace
from llm_recipes.application.jobs.recovery import Attempt, Intent
from llm_recipes.application.runtimes.workspace import Release, RuntimeWorkspace
from llm_recipes.application.verification import Verifier
from llm_recipes.bootstrap import Launcher, launcher
from llm_recipes.domain.contracts import Reason, Review
from llm_recipes.infrastructure.database.submissions import AttemptJournal
from llm_recipes.tui.app import LauncherApp
from llm_recipes.tui.reviews.view import ReviewScreen
from llm_recipes.tui.workspaces.models.import_model import ImportModel
from tests.adapters.strata.fixture import gguf
from tests.instances.external import DEVICE, IMAGE, External, Hardware
from tests.instances.test_lifecycle import ready
from tests.instances.test_prepare import selected
from tests.instances.test_runtime import install, preview
from tests.runtimes.test_workspace import RUNTIMES
from tests.tui.instances.test_lifecycle import SIZES
from tests.tui.instances.test_managed import activate, settle
from tests.tui.navigation import activate_action
from tests.tui.profiles.test_editor import ui
from tests.tui.profiles.test_editor_frames import capture_frame, mounted_editor
from tests.tui.reviews.test_proposal_c import caption_cell
from tests.tui.shell.test_shell import PRINCIPAL, check_bar, click_action, rendered
from tests.tui.waits import wait_for_profile, wait_until


@pytest.mark.layout
@pytest.mark.parametrize("size", PRINCIPAL)
@pytest.mark.parametrize("leave_early", [False, True], ids=["wait", "back"])
def test_first_use_import_keeps_the_path_frame_while_checking_submissions(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, size: tuple[int, int], leave_early: bool
) -> None:
    started, release = Event(), Event()
    find = AttemptJournal.find

    def hold_read(journal: AttemptJournal, intent: Intent) -> Attempt | None:
        started.set()
        assert release.wait(10)
        return find(journal, intent)

    monkeypatch.setattr(AttemptJournal, "find", hold_read)
    external = External()
    backend = launcher(
        None, False, authority=tmp_path / "authority", host=Hardware(tmp_path), run=external
    )
    backend.store.initialize()
    app = LauncherApp(
        backend,
        operations=backend.operations(spawn=lambda *_: None),
        profiles=backend.editor(),
        runtimes=backend.runtimes(),
        recovery=backend.job_recovery(),
    )

    async def exercise() -> None:
        async with app.run_test(size=size) as pilot:
            await wait_until(pilot, lambda: app.focused is app.first_use, "first use")
            try:
                assert await pilot.click(app.first_use, offset=(3, 2))
                await wait_until(pilot, started.is_set, "submission read started")
                await wait_until(pilot, lambda: "Checking submissions" in rendered(app), "check")

                screen = app.screen
                assert isinstance(screen, ImportModel)
                assert screen.path.disabled
                loading = check_bar(app)
                assert "Local files" in loading
                assert "Local paths" in loading
                assert "Get started" not in loading
                assert "Enter Inspect" not in loading
                if leave_early:
                    await pilot.press("escape")
                    await wait_until(pilot, lambda: app.focused is app.first_use, "menu focus")
            finally:
                release.set()
            if not leave_early:
                await wait_until(pilot, lambda: not screen.path.disabled, "path entry available")
                assert app.focused is screen.path
                assert "Local files" in check_bar(app)
                await pilot.press("escape")
            await wait_until(pilot, lambda: app.focused is app.first_use, "restored menu focus")
            assert not backend.jobs.recent()
            assert not external.effects

    asyncio.run(exercise())


@pytest.mark.layout
@pytest.mark.parametrize("size", PRINCIPAL)
@pytest.mark.parametrize("leave_early", [False, True], ids=["wait", "back"])
def test_first_use_build_retains_loading_state_when_filter_changes_during_release_read(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, size: tuple[int, int], leave_early: bool
) -> None:
    started, release = Event(), Event()
    releases = RuntimeWorkspace.releases

    def hold_read(workspace: RuntimeWorkspace, family: str | None = None) -> tuple[Release, ...]:
        started.set()
        assert release.wait(10)
        return releases(workspace, family)

    monkeypatch.setattr(RuntimeWorkspace, "releases", hold_read)
    external = External()
    backend = launcher(
        None, False, authority=tmp_path / "authority", host=Hardware(tmp_path), run=external
    )
    backend.store.initialize()
    app = ui(backend)

    async def exercise() -> None:
        async with app.run_test(size=size) as pilot:
            await wait_until(pilot, lambda: app.focused is app.first_use, "first use")
            try:
                await pilot.press("down", "down", "enter")
                await wait_until(pilot, started.is_set, "release read started")
                screen = app.screen
                assert isinstance(screen, ReviewScreen)
                await wait_until(
                    pilot, lambda: "Reading runtime releases" in rendered(app), "release read"
                )
                field = screen.query_one("#build-filter", Input)
                assert "Get started" not in rendered(app)
                assert screen.submission is None
                assert "Build v" not in rendered(app)

                assert not field.display
                await pilot.press("/")
                assert field.has_focus
                await pilot.press("r", "a", "d")
                assert "Reading runtime releases" in rendered(app)
                assert "No matching releases" not in rendered(app)
                assert screen.submission is None
                assert "Build v" not in rendered(app)
                if leave_early:
                    assert await pilot.click("#profiles")
                    await wait_until(pilot, lambda: app.focused is app.first_use, "menu focus")
            finally:
                release.set()
            if not leave_early:
                await wait_until(pilot, lambda: "Radiance" in rendered(app), "release results")
                assert field.value == "rad"
                assert await pilot.click("#profiles")
            await wait_until(pilot, lambda: app.focused is app.first_use, "restored menu focus")
            assert not backend.jobs.recent()
            assert not external.effects

    asyncio.run(exercise())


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
        async with app.run_test(size=(160, 45)) as pilot:
            await wait_until(pilot, lambda: app.focused is app.first_use, "first use")
            text = rendered(app)
            assert "8 GPUs" in text
            assert "0000:01:00.0" in text
            assert "0000:02:00.0" in text
            region = app.frames[Workspace.PROFILES].summary.region
            svg = app.export_screenshot()
            assert caption_cell(svg, "This device", region) == (region.x + 2, region.y + 1)
            assert caption_cell(svg, "Memory", region) == (region.x + 2, region.y + 3)
            assert caption_cell(svg, "0000:01:00.0", region) == (region.x + 2, region.y + 5)
            assert caption_cell(svg, "0000:02:00.0", region) == (region.x + 2, region.y + 7)
            assert "0000:08:00.0" in text
            assert "96.00 GiB" in text
            assert "Memory" in text
            assert "Storage" in text

            await pilot.resize_terminal(120, 30)
            region = app.frames[Workspace.PROFILES].summary.region
            svg = app.export_screenshot()
            assert caption_cell(svg, "Memory", region) == (region.x + 2, region.y + 1)
            assert caption_cell(svg, "0000:08:00.0", region) == (region.x + 2, region.y + 9)
            await pilot.resize_terminal(80, 24)
            pane = app.frames[Workspace.PROFILES].summary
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
            for width, height in ((80, 24), (120, 24), (120, 30)):
                await pilot.resize_terminal(width, height)
                lines = rendered(app).splitlines()
                gpu = next(line for line in lines if "GPU" in line)
                region = app.frames[Workspace.PROFILES].summary.region
                svg = app.export_screenshot()
                inset, gap = (1, 1) if height >= 30 else (0, 0)
                title_y = region.y + inset
                assert caption_cell(svg, "This device", region) == (region.x + 2, title_y)
                assert caption_cell(svg, "GPU", region) == (region.x + 2, title_y + 1 + gap)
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
    job = finish_queued(backend, review)
    assert job.id == screen.receipt.job_id
    return job


def finish_queued(backend: Launcher, review: Review) -> Job:
    (queued,) = [job for job in backend.jobs.recent() if job.review.operation == review.operation]
    assert queued.review == review
    assert queued.state == JobState.QUEUED
    finished = backend.run_worker(queued.id, queued.revision)
    assert finished.state == JobState.SUCCEEDED, finished.progress
    return finished


async def register_model(
    backend: Launcher, app: LauncherApp, pilot: Pilot[None], pointer: bool, source: Path
) -> str:
    source.write_bytes(gguf())
    origin = app.screen
    await pilot.press("alt+i")
    await settle(pilot)
    dialog = app.screen
    assert dialog.id == "import_gguf"
    dialog.query_one(Input).value = shlex.quote(str(source))
    await pilot.press("enter")
    await wait_until(
        pilot,
        lambda: app.focused is not None and app.focused.id == "import_gguf-approve_copy",
        "Copy model focus after inspection",
    )
    assert source.name in rendered(app)
    assert not backend.jobs.recent()

    if pointer:
        assert await click_action(pilot, "#import_gguf-symlink")
    else:
        await pilot.press("down")
    await wait_until(pilot, lambda: "Enter Symlink model" in rendered(app), "symlink preview")
    assert not backend.jobs.recent()
    await activate(pilot, pointer, "#import_gguf-approve_symlink", "enter")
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
    await wait_until(pilot, lambda: "Imported tiny" in rendered(app), "completed import")
    assert source.exists()
    if origin.id == "editor":
        assert "Use this model" in rendered(app)
        if pointer:
            assert await click_action(pilot, "#import_gguf-use_model")
        else:
            await activate_action(pilot, app, "import_gguf.use_model")
    else:
        await pilot.press("escape")
    await wait_until(pilot, lambda: app.screen is origin, "return from model import")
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


def check_resource_menu(app: LauncherApp) -> None:
    screen, _, footer = check_bar(app).rstrip().rpartition("\n")
    assert "Enter Create a profile" in footer
    assert "Get started" in screen
    assert "Empty library" not in screen
    assert screen.count("No saved profiles") == 1
    for fact in ("This device", "gfx1201", "16.00 GiB", "Memory", "64.00 GiB", "Storage", " free"):
        assert fact in screen
    assert "Next step" not in screen
    assert screen.count("Choose a model and runtime") == 1
    for label in ("Create a profile", "Import a model", "Build a runtime", "Import a profile"):
        assert screen.count(label) == 1
    assert app.focused is app.first_use
    assert app.first_use.highlighted_option is not None
    assert app.first_use.highlighted_option.id == "shell.new"


@pytest.mark.parametrize("size", PRINCIPAL)
def test_profiles_offer_creation_without_saving_after_local_import(
    tmp_path: Path, size: tuple[int, int]
) -> None:
    external = External()
    backend = launcher(
        None, False, authority=tmp_path / "authority", host=Hardware(tmp_path), run=external
    )
    backend.store.initialize()
    app = ui(backend)

    async def exercise() -> None:
        async with app.run_test(size=size) as pilot:
            await wait_until(pilot, lambda: "Get started" in rendered(app), "first use")
            assert await pilot.click(app.tabs.get_tab(Workspace.MODELS))
            await settle(pilot)
            await register_model(backend, app, pilot, size == (80, 24), tmp_path / "tiny.gguf")
            assert app.tabs.active == Workspace.MODELS
            jobs = backend.jobs.recent()

            assert await pilot.click(app.tabs.get_tab(Workspace.PROFILES))
            await settle(pilot)
            check_resource_menu(app)
            (tmp_path / f"after-import-{size[0]}x{size[1]}.svg").write_text(
                app.export_screenshot(), encoding="utf-8"
            )

            await pilot.press("ctrl+o")
            assert app.screen.id == "more"
            overflow = app.screen.query_one(OptionList).options
            assert all(choice.id != "shell.new" for choice in overflow)
            await pilot.press("escape", "?")
            assert app.screen.id == "help"
            choices = app.screen.query_one(OptionList).options
            (create,) = [choice for choice in choices if choice.id == "shell.new"]
            assert "Create a profile" in str(create.prompt)
            await pilot.press("escape")
            await settle(pilot)
            for pointer in (False, True):
                if pointer:
                    assert await pilot.click("#first-use", offset=(3, 0))
                else:
                    await pilot.press("enter")
                await settle(pilot)
                assert app.screen.id == "editor"
                assert app.screen.query_one("#profile-name", Input).value == ""
                assert "Model F2: Choose" in rendered(app)
                assert "Runtime F3: Choose" in rendered(app)
                await pilot.press("escape")
                await settle(pilot)
                check_resource_menu(app)
                assert app.tabs.active == Workspace.PROFILES
                assert not backend.profiles().catalog.list(Kind.PROFILE)
                assert backend.jobs.recent() == jobs
                assert not external.effects

    asyncio.run(exercise())


@pytest.mark.parametrize("mode", ["dark", "light", "mono"])
@pytest.mark.layout
def test_profiles_keep_creation_visible_when_runtime_only_library_reflows(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, mode: str
) -> None:
    backend = launcher(
        None, False, authority=tmp_path / "authority", host=Hardware(tmp_path), run=External()
    )
    store = backend.store.initialize()
    install(backend, tmp_path / "source")
    assert not backend.materials(store).models.catalog.list(Kind.VARIANT)
    app = mounted_editor(backend, monkeypatch, mode)

    async def exercise() -> None:
        async with app.run_test(size=(80, 24)) as pilot:
            await settle(pilot)
            assert app.no_color == (mode == "mono")
            for width, height in ((80, 24), (120, 29), (120, 30), (160, 24), (160, 45), (80, 24)):
                await pilot.resize_terminal(width, height)
                await settle(pilot)
                check_resource_menu(app)
                if (width, height) in (*PRINCIPAL, (160, 45)):
                    directory = tmp_path / f"{width}x{height}-{mode}"
                    directory.mkdir(exist_ok=True)
                    capture_frame(app, directory, mode, "B00", "Create a profile", "This device")
                    assert await pilot.click(app.first_use, offset=(3, 0))
                    await settle(pilot)
                    assert app.screen.id == "editor"
                    await pilot.press("escape")
                    await settle(pilot)
                    check_resource_menu(app)

            await pilot.resize_terminal(79, 24)
            await wait_until(pilot, lambda: len(app.screen_stack) == 2, "resize guard")
            await pilot.press("n", "enter")
            assert not await pilot.click(app.first_use, offset=(3, 0))
            await pilot.resize_terminal(80, 24)
            await settle(pilot)
            check_resource_menu(app)
            assert len(app.screen_stack) == 1
            assert not backend.profiles().catalog.list(Kind.PROFILE)
            assert [job.review.operation for job in backend.jobs.recent()] == ["runtimes.install"]

    asyncio.run(exercise())


def test_profiles_withhold_creation_guidance_when_runtime_store_does_not_match(
    tmp_path: Path,
) -> None:
    backend = launcher(
        None, False, authority=tmp_path / "authority", host=Hardware(tmp_path), run=External()
    )
    backend.store.initialize()
    install(backend, tmp_path / "source")
    runtimes = backend.runtimes()
    other_models = replace(runtimes.materials.models, store="other-store")
    app = LauncherApp(
        backend,
        operations=backend.operations(spawn=lambda *_: None),
        profiles=backend.editor(),
        runtimes=replace(runtimes, materials=replace(runtimes.materials, models=other_models)),
    )

    async def exercise() -> None:
        async with app.run_test(size=(80, 24)) as pilot:
            await settle(pilot)
            text = rendered(app)
            assert "Inspection unavailable" in text
            assert "Get started" not in text
            assert "Create a profile" not in text

    asyncio.run(exercise())


def test_profiles_show_saved_row_when_another_client_saves_during_empty_read(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    backend, original = selected(tmp_path, External())
    backend.profiles().remove(original.id, original.revision)
    app = ui(backend)
    observe = Launcher.observe
    started, release = Event(), Event()

    def delayed(launcher: Launcher, scope: Workspace, subject: str = "") -> Snapshot:
        snapshot = observe(launcher, scope, subject)
        if scope == Workspace.PROFILES and not started.is_set():
            started.set()
            assert release.wait(timeout=5)
        return snapshot

    monkeypatch.setattr(Launcher, "observe", delayed)

    async def exercise() -> None:
        async with app.run_test(size=(80, 24)) as pilot:
            try:
                assert await asyncio.to_thread(started.wait, 2)
                assert "Get started" not in rendered(app)
                saved = backend.profiles().create(original.draft)
            finally:
                release.set()
            await wait_for_profile(pilot, app, saved.id, saved.revision)

            assert "Get started" not in rendered(app)
            assert "Saved profiles" in rendered(app)
            assert app.focused is app.table

    asyncio.run(exercise())


def test_refresh_preserves_tab_focus_when_quick_start_read_is_delayed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    backend, profile = selected(tmp_path, External())
    backend.profiles().remove(profile.id, profile.revision)
    app = ui(backend)
    observe = Launcher.observe
    started, release = Event(), Event()

    def delayed(launcher: Launcher, scope: Workspace, subject: str = "") -> Snapshot:
        started.set()
        assert release.wait(timeout=5)
        return observe(launcher, scope, subject)

    async def exercise() -> None:
        async with app.run_test(size=(80, 24)) as pilot:
            await settle(pilot)
            check_resource_menu(app)
            monkeypatch.setattr(Launcher, "observe", delayed)
            tabs = app.tabs.query_one(Tabs)

            try:
                await pilot.press("r")
                assert await asyncio.to_thread(started.wait, 2)
                assert "Get started" not in rendered(app)
                tabs.focus()
                await pilot.pause()
                assert app.focused is tabs
            finally:
                release.set()
            await settle(pilot)

            assert "Get started" in rendered(app)
            assert app.focused is tabs

    asyncio.run(exercise())


def test_filter_restores_highlight_when_returning_to_same_quick_start(tmp_path: Path) -> None:
    backend, profile = selected(tmp_path, External())
    backend.profiles().remove(profile.id, profile.revision)
    app = ui(backend)

    async def exercise() -> None:
        async with app.run_test(size=(80, 24)) as pilot:
            await settle(pilot)
            check_resource_menu(app)
            await pilot.press("down", "/", "x", "enter")
            await settle(pilot)
            assert "No matches" in rendered(app)

            await pilot.press("/", "ctrl+a", "ctrl+k", "enter")
            await settle(pilot)

            assert app.focused is app.first_use
            assert app.first_use.highlighted_option is not None
            assert app.first_use.highlighted_option.id == "shell.import_gguf"

    asyncio.run(exercise())


def test_profiles_require_a_current_unfiltered_read_for_creation_guidance(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    backend = launcher(
        None, False, authority=tmp_path / "authority", host=Hardware(tmp_path), run=External()
    )
    backend.store.initialize()
    install(backend, tmp_path / "source")
    app = ui(backend)
    original = Launcher.observe
    started, release, finished = Event(), Event(), Event()
    delay = False
    status = "fresh"

    def observe(launcher: Launcher, scope: Workspace, subject: str = "") -> Snapshot:
        snapshot = original(launcher, scope, subject)
        if scope != Workspace.PROFILES:
            return snapshot
        if delay and not started.is_set():
            started.set()
            assert release.wait(timeout=5)
            finished.set()
            return snapshot
        if status == "failed":
            return replace(snapshot, fresh=False, problem=Reason.UNAVAILABLE)
        return replace(snapshot, fresh=status == "fresh")

    monkeypatch.setattr(Launcher, "observe", observe)

    async def exercise() -> None:
        nonlocal delay, status
        async with app.run_test(size=(80, 24)) as pilot:
            await settle(pilot)
            assert "No saved profiles" in rendered(app)
            await pilot.press("/", *"absent", "enter")
            await settle(pilot)
            assert "No matches" in rendered(app)
            assert "Get started" not in rendered(app)

            delay = True
            try:
                await pilot.press("/", "ctrl+a", "ctrl+k", "enter")
                assert await asyncio.to_thread(started.wait, 2)
                assert "Refreshing" in rendered(app)
                assert "Get started" not in rendered(app)
                await pilot.press("n")
                assert len(app.screen_stack) == 1
                status = "stale"
                await pilot.press("r")
                await settle(pilot)
                assert "Stale inspection" in rendered(app)
            finally:
                release.set()
            assert await asyncio.to_thread(finished.wait, 2)
            await pilot.pause()
            assert "Get started" not in rendered(app)

            status = "failed"
            await pilot.press("r")
            await settle(pilot)
            assert "Inspection unavailable" in rendered(app)
            assert "Create a profile" not in rendered(app)

            status = "fresh"
            await pilot.press("r")
            await settle(pilot)
            check_resource_menu(app)

    asyncio.run(exercise())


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
            assert "Enter Create a profile" in welcome
            assert "gfx1201" in welcome
            assert "128.00 GiB free" in welcome
            assert not backend.jobs.recent()
            await capture(app, pilot, samples, "welcome")
            if pointer:
                assert await pilot.click("#first-use", offset=(3, 0))
            else:
                await pilot.press("enter")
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
            await pilot.press("f3")
            await settle(pilot)
            assert app.focused is app.screen.query_one("#build-releases")
            await pilot.press("/", *"strata", "enter")
            await wait_until(
                pilot, lambda: "Enter Use this runtime" in rendered(app), "registered Strata"
            )
            await activate(pilot, pointer, "#review-use_runtime", "enter")
            assert app.screen.id == "editor"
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

            await wait_until(
                pilot, lambda: "Enter Prepare local" in rendered(app), "prepare decision"
            )
            assert app.table.has_focus
            assert "No service will start" in check_bar(app)
            preparation = preview(backend, Request("prepare", profile.id))
            assert not preparation.blockers
            assert preparation.target == profile.id
            assert [step.kind for step in preparation.steps] == [
                "pull-base",
                "build-image",
                "convert",
            ]
            assert backend.jobs.recent() == jobs
            assert not run.effects
            await activate(pilot, pointer, "#shell-prepare", "enter")
            finish_queued(backend, preparation)
            assert not backend.observe(Workspace.INSTANCES).rows
            assert len(backend.jobs.recent()) == 3
            effects = list(run.effects)

            await wait_until(pilot, lambda: "Enter Start local" in rendered(app), "start decision")
            start = preview(backend, Request("instances.start", profile.id))
            assert not start.blockers
            assert "127.0.0.1:5190" in check_bar(app)
            if pointer:
                assert await click_action(pilot, "#shell-profile_details")
            else:
                await pilot.press("i")
            await settle(pilot)
            assert IMAGE in str(app.screen.query_one("#profile-facts", Static).content)
            await pilot.press("escape")
            action = "Start local" if pointer else "Enter Start local"
            await wait_until(pilot, lambda: action in rendered(app), "return to Start")
            assert app.focused is (app.query_one("#shell-more") if pointer else app.table)
            assert len(backend.jobs.recent()) == 3
            assert run.effects == effects
            await activate(pilot, pointer, "#shell-start", "enter")
            job = finish_queued(backend, start)
            (instance,) = backend.observe(Workspace.INSTANCES).rows
            container = str(dict(instance.details)["container"])
            assert dict(job.progress[0].outputs)["container"] == container
            await wait_until(pilot, lambda: "View job" in rendered(app), "View job action")
            assert "View job" in check_bar(app)
            await activate(pilot, pointer, "#shell-preparation", "j")
            await wait_until(
                pilot,
                lambda: app.screen.id == "job" and "View instance" in rendered(app),
                "start job with instance action",
            )
            detail = str(app.screen.query_one("VerticalScroll Static", Static).content)
            assert job.id in detail
            assert container in detail
            await activate(pilot, pointer, "#job-instance", "v")
            assert app.screen.id == "instance"
            assert "127.0.0.1:5190" in rendered(app)
            await activate(pilot, pointer, "#instance-logs", "l")
            assert app.screen.id == "logs"
            logs = rendered(app)
            assert f"Launch: {profile.id} r{profile.revision}" in logs
            assert "127.0.0.1:5190" in logs
            assert "loading" in logs
            assert "ready" in logs
            await pilot.press("escape")
            await settle(pilot)
            assert app.screen.id == "instance"
            await pilot.press("escape")
            await settle(pilot)
            assert app.screen.id == "job"
            await pilot.press("escape")
            await wait_until(pilot, lambda: "Enter Connect" in rendered(app), "ready profile")
            await activate(pilot, pointer, "#shell-profile_connect", "enter")
            assert app.screen.id == "connect"
            assert "http://127.0.0.1:5190/v1" in check_bar(app)
            assert profile.draft.served_id in rendered(app)
            await pilot.press("escape")
            await settle(pilot)
            assert len(app.screen_stack) == 1
            assert app.tabs.active == Workspace.PROFILES
            assert app.table.target
            assert app.table.target.key == profile.id
            assert backend.profiles().get(profile.id) == profile

    asyncio.run(exercise())
