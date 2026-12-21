import asyncio
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager, nullcontext
from dataclasses import replace
from pathlib import Path
from threading import Event

import pytest
from textual.events import MouseDown, MouseUp
from textual.pilot import Pilot
from textual.widgets import Input, OptionList

from llm_recipes import bootstrap
from llm_recipes.application.contracts import (
    Job,
    JobState,
    Operations,
    Request,
    Snapshot,
    Workspace,
)
from llm_recipes.application.runtimes.workspace import Family, Release, RuntimeWorkspace, Selection
from llm_recipes.bootstrap import Launcher, launcher
from llm_recipes.domain.contracts import Problem, Reason, Review
from llm_recipes.infrastructure.processes import Result, Runner
from llm_recipes.tui.app import LauncherApp
from llm_recipes.tui.reviews.view import ReviewScreen
from llm_recipes.tui.workspaces.profiles.editor import Editor
from llm_recipes.tui.workspaces.runtimes import Versions
from llm_recipes.tui.workspaces.runtimes.picker import ReleasePicker, build_picker
from tests.instances.external import External, Hardware
from tests.instances.test_prepare import selected
from tests.instances.test_runtime import approve, install
from tests.runtimes.test_workspace import release_row, workspace
from tests.tui.navigation import select_workspace
from tests.tui.profiles.test_editor import ui
from tests.tui.shell.test_shell import (
    BREAKPOINTS,
    PRINCIPAL,
    check_bar,
    check_review_recommendation,
    click_action,
    rendered,
)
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


@pytest.mark.parametrize("size", PRINCIPAL)
@pytest.mark.parametrize("entry", ["keyboard", "pointer"])
def test_versions_opens_the_selected_family_and_restores_the_origin_on_back(
    tmp_path: Path, size: tuple[int, int], entry: str
) -> None:
    run = External(base=False)
    backend = launcher(
        None, False, authority=tmp_path / "authority", host=Hardware(tmp_path), run=run
    )
    backend.store.initialize()
    app = ui(backend)

    async def exercise() -> None:
        async with asyncio.timeout(15), app.run_test(size=size) as pilot:
            await select_workspace(pilot, app, Workspace.RUNTIMES)
            assert len(workspace(backend).releases()) >= 2
            await pilot.press("down")
            family = app.table.selected
            assert family is not None
            assert family.label == "strata"
            (release,) = workspace(backend).releases(family.key)
            origin = app.table if entry == "keyboard" else app.query_one("#shell-versions")
            if entry == "pointer":
                assert await pilot.click(origin)
            else:
                await pilot.press("v")

            assert isinstance(app.screen, ReleasePicker)
            picker = app.screen
            await wait_until(pilot, lambda: "1 match" in rendered(app), "scoped releases")
            assert f"Strata  {release.runtime.release}" in rendered(app)
            assert "Radiance" not in rendered(app)
            assert "TabbyAPI" not in rendered(app)
            await pilot.press("enter")
            await wait_until(pilot, lambda: "Approve build" in rendered(app), "exact review")
            assert isinstance(app.screen, ReviewScreen)
            assert app.screen.submission is not None
            assert app.screen.submission.review.target == release.id
            assert app.focused is app.screen.query_one("#review-back")
            assert not backend.jobs.recent()
            assert not run.effects

            await pilot.press("escape")
            assert app.screen is picker
            await pilot.press("escape")
            await wait_until(pilot, lambda: not app.table.loading, "origin inventory refresh")
            assert app.tabs.active == Workspace.RUNTIMES
            assert app.table.selected is not None
            assert app.table.selected.key == family.key
            assert app.focused is origin

    asyncio.run(exercise())


def test_versions_stays_in_runtimes_when_the_filter_leaves_no_family(tmp_path: Path) -> None:
    run = External()
    backend = launcher(
        None, False, authority=tmp_path / "authority", host=Hardware(tmp_path), run=run
    )
    backend.store.initialize()
    app = ui(backend)

    async def exercise() -> None:
        async with app.run_test(size=(80, 24)) as pilot:
            await select_workspace(pilot, app, Workspace.RUNTIMES)
            await pilot.press("slash", "z", "enter")
            await wait_until(
                pilot,
                lambda: app.context.owner == "shell" and app.table.selected is None,
                "no matching families",
            )

            await pilot.press("v")

            assert len(app.screen_stack) == 1
            assert app.tabs.active == Workspace.RUNTIMES
            assert "Versions" not in check_bar(app)
            assert not backend.jobs.recent()
            assert not run.effects

    asyncio.run(exercise())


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
    assert "Approve build" in text
    assert bundle not in text
    assert "Download the missing pinned base" in text
    assert "Build and install the image" in text
    assert "Download Size unknown · network required" in " ".join(text.split())

    await pilot.press("s")
    assert bundle in rendered(app)
    assert "Approve build" not in rendered(app)
    await pilot.press("s")
    assert app.focused is app.screen.query_one("#review-back")


def picker_text(app: LauncherApp) -> str:
    return "\n".join(" ".join(line.split()) for line in rendered(app).splitlines())


@pytest.mark.parametrize("size", PRINCIPAL)
@pytest.mark.parametrize("pointer", [False, True])
def test_first_use_opens_exact_release_selection_without_building(
    tmp_path: Path, size: tuple[int, int], pointer: bool
) -> None:
    run = External(base=True)
    backend = launcher(
        None, False, authority=tmp_path / "authority", host=Hardware(tmp_path), run=run
    )
    backend.store.initialize()
    app = ui(backend)

    async def exercise() -> None:
        async with asyncio.timeout(15), app.run_test(size=size) as pilot:
            await wait_until(pilot, lambda: app.first_use.display, "first-use choices")
            if pointer:
                assert await pilot.click("#first-use", offset=(3, 0))
            else:
                await pilot.press("enter")
            await wait_until(pilot, lambda: "v2.10.1 Available" in picker_text(app), "release list")
            assert "Review build" in rendered(app)
            await pilot.press("escape")
            assert app.focused is app.first_use

    asyncio.run(exercise())
    assert not run.effects
    assert not backend.jobs.recent()


@pytest.mark.parametrize("size", PRINCIPAL)
def test_release_picker_highlights_the_only_match_after_filtering(
    tmp_path: Path, size: tuple[int, int]
) -> None:
    backend = launcher(None, False, authority=tmp_path / "authority", run=External(base=True))
    backend.store.initialize()
    app = ui(backend)

    async def exercise() -> None:
        async with app.run_test(size=size) as pilot:
            await wait_until(pilot, lambda: app.focused is app.first_use, "first-use choices")
            await pilot.press("enter")
            await wait_until(pilot, lambda: "Radiance v2.10.1" in picker_text(app), "release list")
            await pilot.press("shift+tab", *"strata", "tab", "enter")
            await wait_until(pilot, lambda: "Approve build" in rendered(app), "Strata review")
            assert "Build Strata  v0.2.33" in rendered(app)

    asyncio.run(exercise())
    assert not backend.jobs.recent()


@pytest.mark.parametrize("size", PRINCIPAL)
def test_release_picker_shows_the_offline_blocker_before_review(
    tmp_path: Path, size: tuple[int, int]
) -> None:
    run = External(base=False)
    backend = launcher(None, True, authority=tmp_path / "authority", run=run)
    backend.store.initialize()
    app = ui(backend)

    async def exercise() -> None:
        async with app.run_test(size=size) as pilot:
            await wait_until(pilot, lambda: app.focused is app.first_use, "first-use choices")
            await pilot.press("enter")
            await wait_until(
                pilot, lambda: "Blocked: Offline: pinned base" in rendered(app), "offline blocker"
            )
            text = rendered(app)
            assert "Docker daemon-a" in picker_text(app)
            assert "Build locally" in text
            assert "Transfer:" not in text
            assert "Peak disk:" not in text
            assert app.screen.id == "picker"
            await pilot.press("enter")
            await wait_until(
                pilot,
                lambda: app.screen.id == "review" and "pinned base" in rendered(app).lower(),
                "blocked build review",
            )
            decision = rendered(app)
            assert "offline" in decision.lower()
            assert "Approve build" not in decision
            assert app.focused is app.screen.query_one("#review-back")
            app.save_screenshot("R01.svg", path=str(tmp_path))
            await pilot.press("s")
            assert "Pinned base SHA-256" in rendered(app)
            assert "Approve build" not in rendered(app)
            await pilot.press("escape", "escape")
            assert app.screen.id == "picker"

    asyncio.run(exercise())
    assert not backend.jobs.recent()
    assert not run.effects


@pytest.mark.parametrize("source", ["row", "confirmation"])
def test_release_picker_ignores_a_queued_selection_after_filtering(
    tmp_path: Path, source: str
) -> None:
    run = External(base=True)
    backend = launcher(None, False, authority=tmp_path / "authority", run=run)
    backend.store.initialize()
    app = ui(backend)

    async def exercise() -> None:
        async with app.run_test(size=(80, 24)) as pilot:
            await wait_until(pilot, lambda: app.first_use.display, "first-use choices")
            await pilot.press("enter")
            await wait_until(pilot, lambda: "Radiance v2.10.1" in picker_text(app), "release list")
            picker = app.screen
            assert isinstance(picker, ReleasePicker)
            if source == "row":
                picker.choices.action_select()
            else:
                picker.confirm.press()
            picker.field.value = "strata"
            picker.refresh_choices(filtering=True)
            await pilot.pause()
            assert app.screen is picker

    asyncio.run(exercise())
    assert not backend.jobs.recent()


@pytest.mark.parametrize(
    ("control", "during_reload"),
    [
        ("release row", False),
        ("review button", False),
        ("release row", True),
        ("review button", True),
    ],
)
def test_release_picker_rejects_pointer_release_after_resize_guard(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, control: str, during_reload: bool
) -> None:
    backend = launcher(None, False, authority=tmp_path / "authority", run=External(base=True))
    backend.store.initialize()
    app = ui(backend)
    started, finish = Event(), Event()
    releases = RuntimeWorkspace.releases

    def read(service: RuntimeWorkspace, family_id: str | None = None) -> tuple[Release, ...]:
        started.set()
        assert finish.wait(10)
        return releases(service, family_id)

    async def exercise() -> None:
        async with app.run_test(size=(80, 24)) as pilot:
            await wait_until(pilot, lambda: app.first_use.display, "first-use choices")
            await pilot.press("enter")
            await wait_until(pilot, lambda: "Radiance v2.10.1" in picker_text(app), "release list")
            picker = app.screen
            assert isinstance(picker, ReleasePicker)
            widget = picker.choices if control == "release row" else picker.confirm
            x, y = widget.region.offset
            app.post_message(MouseDown(None, x + 3, y, 0, 0, 1, False, False, False))
            await pilot.pause()
            await pilot.resize_terminal(79, 24)
            if during_reload:
                monkeypatch.setattr(RuntimeWorkspace, "releases", read)
            await pilot.resize_terminal(80, 24)
            try:
                if during_reload:
                    assert await asyncio.to_thread(started.wait, 4)
                else:
                    await wait_until(pilot, lambda: not picker.confirm.disabled, "restored action")
                released = MouseUp(None, x + 3, y, 0, 0, 1, False, False, False)
                app.post_message(released)
                await pilot.pause()
                assert app.screen.id == "picker"
            finally:
                finish.set()
            await wait_until(pilot, lambda: not picker.confirm.disabled, "loaded options")
            app.post_message(MouseDown(None, x + 3, y, 0, 0, 1, False, False, False))
            fresh = MouseUp(None, x + 3, y, 0, 0, 1, False, False, False)
            fresh.time = released.time + 0.1
            app.post_message(fresh)
            await wait_until(pilot, lambda: "Approve build" in rendered(app), "fresh review")

    asyncio.run(exercise())
    assert not backend.jobs.recent()


@pytest.mark.parametrize("edit_filter", [False, True], ids=["resize", "edit-filter"])
def test_release_picker_restores_confirmation_after_reload_interaction(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, edit_filter: bool
) -> None:
    backend = launcher(None, False, authority=tmp_path / "authority", run=External(base=True))
    backend.store.initialize()
    app = ui(backend)
    held, started, release_read = Event(), Event(), Event()
    releases = RuntimeWorkspace.releases

    def read(service: RuntimeWorkspace, family_id: str | None = None) -> tuple[Release, ...]:
        if held.is_set():
            held.clear()
            started.set()
            assert release_read.wait(10)
        return releases(service, family_id)

    monkeypatch.setattr(RuntimeWorkspace, "releases", read)

    async def exercise() -> None:
        async with app.run_test(size=(80, 24)) as pilot:
            await wait_until(pilot, lambda: app.first_use.display, "first-use choices")
            await pilot.press("enter")
            await wait_until(pilot, lambda: "Radiance v2.10.1" in picker_text(app), "release list")
            picker = app.screen
            assert isinstance(picker, ReleasePicker)
            picker.field.value = "radiance"
            picker.confirm.focus()
            await pilot.press("enter")
            await wait_until(pilot, lambda: "Approve build" in rendered(app), "review")
            held.set()
            try:
                await pilot.press("escape")
                assert await asyncio.to_thread(started.wait, 4)
                if edit_filter:
                    picker.field.value = "strata"
                    release_read.set()
                else:
                    await pilot.resize_terminal(79, 24)
                    await pilot.press("enter")
                    await pilot.resize_terminal(80, 24)
                await wait_until(pilot, lambda: not picker.confirm.disabled, "restored action")
                assert picker.field.value == ("strata" if edit_filter else "radiance")
                assert app.focused is picker.confirm
                assert ("Strata" if edit_filter else "Radiance v2.10.1") in picker_text(app)
                assert picker is app.screen
            finally:
                release_read.set()

    asyncio.run(exercise())
    assert not backend.jobs.recent()


def test_release_picker_avoids_scrolling_when_three_identities_wrap(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    backend = launcher(None, False, authority=tmp_path / "authority", run=External(base=True))
    backend.store.initialize()
    bundles = tuple(
        replace(r, runtime=replace(r.runtime, release="v" + "1" * 52))
        for r in backend.runtimes().releases()
    )
    monkeypatch.setattr(RuntimeWorkspace, "releases", lambda _service, _family=None: bundles)
    app = ui(backend)

    async def exercise() -> None:
        async with app.run_test(size=(120, 30)) as pilot:
            await wait_until(pilot, lambda: app.first_use.display, "first-use choices")
            await pilot.press("enter")
            await wait_until(pilot, lambda: "3 matches" in rendered(app), "release choices")

            assert isinstance(app.screen, ReleasePicker)
            assert app.screen.choices.max_scroll_y == 0
            assert "TabbyAPI" in rendered(app)

    asyncio.run(exercise())


def test_release_picker_distinguishes_registered_bundles_with_the_same_version(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    backend = launcher(None, False, authority=tmp_path / "authority", run=External(base=True))
    backend.store.initialize()
    release = next(r for r in backend.runtimes().releases() if r.runtime.family == "radiance")
    original_digest = release.runtime.bundle
    other_digest = original_digest[:24] + "1" * 16 + original_digest[40:]
    bundles = (
        replace(release, registered=True),
        replace(
            release,
            id="alternate",
            runtime=replace(release.runtime, bundle=other_digest),
            registered=True,
        ),
    )
    monkeypatch.setattr(RuntimeWorkspace, "releases", lambda _service, _family=None: bundles)
    app = ui(backend)

    async def exercise() -> None:
        async with app.run_test(size=(80, 24)) as pilot:
            await wait_until(pilot, lambda: app.first_use.display, "first-use choices")
            await pilot.press("enter")
            await wait_until(pilot, lambda: other_digest in rendered(app), "second bundle digest")
            initial = rendered(app)
            assert original_digest in initial
            assert "2 matches" in initial
            assert "Images recorded:" not in initial
            picker = app.screen
            assert isinstance(picker, ReleasePicker)
            picker.field.value = other_digest[24:40]
            await wait_until(pilot, lambda: original_digest not in rendered(app), "digest filter")
            assert other_digest in rendered(app)
            assert picker.selected == picker.target(bundles[1])

    asyncio.run(exercise())
    assert not backend.jobs.recent()


def test_profile_release_selection_preserves_draft_when_leaving_without_a_choice(
    tmp_path: Path,
) -> None:
    run = External(base=True)
    backend = launcher(
        None, False, authority=tmp_path / "authority", host=Hardware(tmp_path), run=run
    )
    backend.store.initialize()
    app = ui(backend)

    async def exercise() -> None:
        async with asyncio.timeout(15), app.run_test(size=(80, 24)) as pilot:
            await wait_until(pilot, lambda: app.first_use.display, "first-use choices")
            await pilot.press("down", "down", "enter")
            await wait_until(pilot, lambda: app.screen.id == "editor", "draft")
            field = app.screen.query_one("#profile-name", Input)
            field.focus()
            await pilot.press("d", "e", "s", "k", "f3")
            await wait_until(pilot, lambda: "v2.10.1 Available" in picker_text(app), "release list")
            assert "Review build" in rendered(app)
            await pilot.press("escape")
            assert app.focused is field
            assert field.value == "desk"

    asyncio.run(exercise())
    assert not run.effects


@pytest.mark.layout
@pytest.mark.parametrize("daemon", ["12345678-1234-1234-1234-123456789abc", "a" * 128])
def test_picker_keeps_network_visible_when_daemon_wraps(tmp_path: Path, daemon: str) -> None:
    class LongIdentity(External):
        def __call__(self, argv: tuple[str, ...], *, foreground: bool = False) -> Result:
            if argv[5:6] == ("info",):
                return Result(0, f"{daemon} 28.1.0")
            return super().__call__(argv, foreground=foreground)

    backend = launcher(None, False, authority=tmp_path / "authority", run=LongIdentity(base=False))
    backend.store.initialize()
    app = ui(backend)

    async def exercise() -> None:
        async with app.run_test(size=(120, 30)) as pilot:
            await wait_until(pilot, lambda: app.focused is app.first_use, "first-use choices")
            await pilot.press("enter")
            await pilot.press("shift+tab", *"rad", "tab")
            await wait_until(pilot, lambda: "Verified package" in rendered(app), "inputs")

            for width in (120, 80, 160):
                await pilot.resize_terminal(width, 30)
                text = rendered(app)
                assert daemon in "".join(text.split())
                assert "Verified package" in text
                assert "Pinned base required" in text

    asyncio.run(exercise())
    assert not backend.jobs.recent()


def test_release_picker_hides_previous_facts_when_selection_changes_during_lookup(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    backend = runtime_without_models(tmp_path, External(base=True))
    app = ui(backend)
    started, finish = Event(), Event()
    lookup = RuntimeWorkspace.release

    def held_lookup(service: RuntimeWorkspace, key: str) -> Release:
        started.set()
        assert finish.wait(10)
        return lookup(service, key)

    async def exercise() -> None:
        async with app.run_test(size=(80, 24)) as pilot:
            await wait_until(pilot, lambda: app.focused is not None, "shell")
            assert app.commands
            picker = build_picker(
                app.reads,
                app.commands,
                backend.runtimes(),
                backend.observe(Workspace.RUNTIMES),
                for_profile=True,
            )
            await app.push_screen(picker)
            await wait_until(pilot, lambda: "daemon-a" in rendered(app), "registered release")
            assert "Use release" in rendered(app)
            assert "Radiance" in rendered(app)
            original = picker.highlighted_release
            assert original is not None
            assert original.runtime.family == "strata"
            monkeypatch.setattr(RuntimeWorkspace, "release", held_lookup)
            try:
                await pilot.press("enter")
                assert await asyncio.to_thread(started.wait, 4)
                await pilot.press("shift+tab", *"rad")

                text = rendered(app)
                assert "Radiance" in text
                assert "Strata" not in text
                assert "Checking runtime releases…" in text
                assert "Inputs" not in text
                assert "daemon-a" not in text
            finally:
                finish.set()
            await wait_until(pilot, lambda: "daemon-a" in rendered(app), "new release preview")
            assert app.screen is picker

    asyncio.run(exercise())


def test_release_picker_restarts_readiness_when_use_release_refuses_the_selection(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    backend = runtime_without_models(tmp_path, External(base=True))
    original_jobs = backend.jobs.recent()
    app = ui(backend)
    runtime_workspace = backend.runtimes()
    started, finish = Event(), Event()
    preview = RuntimeWorkspace.preview

    def held_preview(
        service: RuntimeWorkspace, selection: Selection, operations: Operations, snapshot: Snapshot
    ) -> Review:
        if not started.is_set():
            started.set()
            assert finish.wait(10)
        return preview(service, selection, operations, snapshot)

    def refuse(_service: RuntimeWorkspace, _key: str) -> Release:
        raise Problem(Reason.CHANGED, "Selected release changed")

    monkeypatch.setattr(RuntimeWorkspace, "preview", held_preview)
    monkeypatch.setattr(RuntimeWorkspace, "release", refuse)

    async def exercise() -> None:
        async with app.run_test(size=(80, 24)) as pilot:
            await wait_until(pilot, lambda: app.focused is not None, "shell")
            assert app.commands
            picker = build_picker(
                app.reads,
                app.commands,
                runtime_workspace,
                backend.observe(Workspace.RUNTIMES),
                for_profile=True,
            )
            try:
                await app.push_screen(picker)
                await wait_until(
                    pilot, lambda: "Use release" in rendered(app), "registered release"
                )
                assert await asyncio.to_thread(started.wait, 4)
                assert await pilot.click("#picker-choose")
                await wait_until(
                    pilot, lambda: "Selected release changed" in rendered(app), "refusal"
                )
            finally:
                finish.set()
            await wait_until(
                pilot, lambda: "Docker daemon-a" in picker_text(app), "readiness restored"
            )
            assert "Selected release changed" in rendered(app)
            assert "Profiles: 0" in rendered(app)
            assert app.screen is picker
            focus = app.focused
            selected = picker.selected
            await pilot.resize_terminal(120, 30)
            assert "Selected release changed" in rendered(app)
            assert picker.selected == selected
            assert app.focused is focus

    asyncio.run(exercise())
    assert backend.jobs.recent() == original_jobs


def test_profile_build_changes_draft_only_after_explicit_use_release(tmp_path: Path) -> None:
    run = External(base=True)
    backend = launcher(None, False, authority=tmp_path / "authority", run=run)
    backend.store.initialize()
    app = ui(backend)

    async def exercise() -> None:
        async with asyncio.timeout(20), app.run_test(size=(80, 24)) as pilot:
            await wait_until(pilot, lambda: app.first_use.display, "first-use choices")
            await pilot.press("down", "down", "enter")
            await wait_until(pilot, lambda: app.screen.id == "editor", "profile draft")
            draft = app.screen
            assert isinstance(draft, Editor)
            await pilot.press("d", "e", "s", "k", "f3")
            await wait_until(pilot, lambda: "Review build" in rendered(app), "release list")
            await pilot.press("enter")
            await wait_until(pilot, lambda: "Approve build" in rendered(app), "review")
            assert await click_action(pilot, "#review-build")
            await wait_until(pilot, lambda: "View job" in rendered(app), "receipt")
            (job,) = backend.jobs.recent()
            done = await asyncio.to_thread(backend.run_worker, job.id, job.revision)
            assert done.state == JobState.SUCCEEDED
            await wait_until(pilot, lambda: "Succeeded" in rendered(app), "completed build")
            assert await click_action(pilot, "#review-installation")
            await wait_until(
                pilot, lambda: "Verified installation" in rendered(app), "installation"
            )
            await pilot.press("escape", "escape")
            await wait_until(pilot, lambda: "Use release" in rendered(app), "registered release")
            assert "release" not in draft.selected
            await pilot.press("enter")
            await wait_until(pilot, lambda: app.screen is draft, "return to draft")
            assert draft.name_input.value == "desk"
            assert draft.selected["release"] == job.review.target

    asyncio.run(exercise())
    assert run.effects == ["build"]


@pytest.mark.parametrize("size", PRINCIPAL)
@pytest.mark.parametrize(
    ("change", "delta"),
    [
        ("base", "Removed: Download the missing pinned base"),
        ("access", "Docker access: direct → cached"),
    ],
)
def test_build_review_keeps_the_delta_visible_after_inspecting_revised_work(
    tmp_path: Path, size: tuple[int, int], change: str, delta: str
) -> None:
    run = External(base=change == "access")
    cached = False

    def docker(argv: tuple[str, ...], *, foreground: bool = False) -> Result:
        assert not foreground
        if argv == ("/usr/bin/sudo", "-V"):
            return Result(0, "Sudo version 1.9.17p2")
        if argv[0] == "/usr/bin/docker" and cached:
            return Result(1, err="permission denied")
        if argv[:4] == ("/usr/bin/sudo", "-n", "-N", "--"):
            assert cached
            return run(argv[4:])
        return run(argv)

    backend = launcher(
        None, False, authority=tmp_path / "authority", host=Hardware(tmp_path), run=docker
    )
    backend.store.initialize()
    app = ui(backend)

    async def exercise() -> None:
        nonlocal cached
        async with app.run_test(size=size) as pilot:
            await select_workspace(pilot, app, Workspace.RUNTIMES)
            await pilot.press("b", "enter")
            await wait_until(pilot, lambda: "Approve build" in rendered(app), "first review")
            if change == "base":
                run.base = True
            else:
                cached = True

            await pilot.press("r")
            await wait_until(pilot, lambda: "View changes" in rendered(app), "changed review")
            assert not backend.jobs.recent()
            await pilot.press("v")
            assert delta in rendered(app)
            assert "Approve build" not in rendered(app)
            await pilot.press("escape")
            assert delta in rendered(app)
            app.save_screenshot("build-delta.svg", path=str(tmp_path))
            if cached:
                assert "Docker Allowed now · can expire" in " ".join(rendered(app).split())
                assert "Cached · rechecked at execution" in rendered(app)
            else:
                await pilot.press("s")
                assert "Disk peak: ~160 GiB → ~128 GiB" in rendered(app)
                assert "Download size: unknown → 0 B" in rendered(app)
                assert "Approve build" not in rendered(app)
                app.save_screenshot("build-delta-details.svg", path=str(tmp_path))
                await pilot.press("escape")
            assert not backend.jobs.recent()
            assert await click_action(pilot, "#review-build")
            await wait_until(pilot, lambda: "View job" in rendered(app), "changed review receipt")
            (job,) = backend.jobs.recent()
            assert [step.kind for step in job.review.steps] == [
                "register-packaged-bundle",
                "build-image",
            ]

    asyncio.run(exercise())
    assert not run.effects


@pytest.mark.layout
@pytest.mark.parametrize("size", [*PRINCIPAL, *BREAKPOINTS])
@pytest.mark.parametrize("stale", [False, True], ids=["matching-image", "changed-image"])
def test_build_inspects_only_the_installation_from_its_completed_receipt(
    tmp_path: Path, size: tuple[int, int], stale: bool
) -> None:
    run = External(base=True)
    backend = launcher(
        None, False, authority=tmp_path / "authority", host=Hardware(tmp_path), run=run
    )
    backend.store.initialize()
    app = ui(backend)

    async def exercise() -> None:
        async with asyncio.timeout(20), app.run_test(size=size) as pilot:
            await select_workspace(pilot, app, Workspace.RUNTIMES)
            await pilot.press("b", "enter")
            await wait_until(pilot, lambda: "Approve build" in rendered(app), "review")
            review = app.screen
            assert await click_action(pilot, "#review-build")
            await wait_until(pilot, lambda: "View job" in rendered(app), "receipt")
            (job,) = backend.jobs.recent()
            completed = await asyncio.to_thread(backend.run_worker, job.id, job.revision)
            assert completed.state == JobState.SUCCEEDED
            await wait_until(pilot, lambda: "Succeeded" in rendered(app), "completed build")
            assert app.screen is review
            assert "Build completed on daemon-a" in rendered(app)
            assert "No model was started or tested." in rendered(app)
            assert app.focused is review.query_one("#review-back")
            assert "View installation" in check_bar(app)
            app.save_screenshot("B08.svg", path=str(tmp_path))
            await pilot.press("s")
            assert "Hide details" in check_bar(app)
            assert job.id in rendered(app)
            await pilot.press("escape")
            assert app.screen is review
            assert "2 of 2 steps complete" in rendered(app)
            await pilot.press("c")
            assert app.screen is review
            if stale:
                run.bundle = "0" * 64
            expected = "Installation unavailable" if stale else "Verified installation"
            assert await click_action(pilot, "#review-installation")
            await wait_until(pilot, lambda: expected in rendered(app), "installation")
            if stale:
                assert "Verified installation" not in rendered(app)
            else:
                assert "daemon-a" in rendered(app)
            await pilot.press("escape")
            assert app.screen is review

    asyncio.run(exercise())
    assert run.effects == ["build"]


def test_view_installation_retries_the_same_receipt_after_authentication(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    run = External(base=True)
    backend = launcher(None, False, authority=tmp_path / "authority", run=run)
    backend.store.initialize()
    app = ui(backend)
    authenticated = Event()
    attempted_jobs: list[str] = []
    resolve = RuntimeWorkspace.completed_installation

    def inspect(service: RuntimeWorkspace, job: Job) -> object:
        attempted_jobs.append(job.id)
        if not authenticated.is_set():
            raise Problem(Reason.INTERACTIVE, "Docker requires foreground access")
        return resolve(service, job)

    monkeypatch.setattr(RuntimeWorkspace, "completed_installation", inspect)
    monkeypatch.setattr(app, "suspend", nullcontext)
    app.reads.authenticate = authenticated.set

    async def exercise() -> None:
        async with app.run_test(size=(120, 30)) as pilot:
            await select_workspace(pilot, app, Workspace.RUNTIMES)
            await pilot.press("b", "enter")
            await wait_until(pilot, lambda: "Approve build" in rendered(app), "review")
            assert await click_action(pilot, "#review-build")
            await wait_until(pilot, lambda: "View job" in rendered(app), "receipt")
            (job,) = backend.jobs.recent()
            await asyncio.to_thread(backend.run_worker, job.id, job.revision)
            await wait_until(pilot, lambda: "View installation" in rendered(app), "succeeded build")

            assert await click_action(pilot, "#review-installation")
            await wait_until(
                pilot, lambda: "Authenticate and inspect" in rendered(app), "access action"
            )
            assert not authenticated.is_set()
            assert await click_action(pilot, "#details-authenticate")
            await wait_until(pilot, lambda: "Verified installation" in rendered(app), "same result")

            assert attempted_jobs == [job.id, job.id]
            assert backend.jobs.recent()[0].id == job.id

    asyncio.run(exercise())
    assert run.effects == ["build"]


@pytest.mark.parametrize("mono", [False, True])
def test_build_offers_inspection_instead_of_approval_for_verified_reuse(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, mono: bool
) -> None:
    if mono:
        monkeypatch.setenv("NO_COLOR", "1")
    else:
        monkeypatch.delenv("NO_COLOR", raising=False)
    run = External(base=True)
    backend = launcher(
        None, False, authority=tmp_path / "authority", host=Hardware(tmp_path), run=run
    )
    backend.store.initialize()
    release = next(r for r in backend.runtimes().releases() if r.runtime.family == "radiance")
    review = backend.operations().preview(
        Request("runtimes.build", release.id), backend.observe(Workspace.RUNTIMES)
    )
    completed = backend.run_worker(approve(backend, review, "original-build"), 1)
    assert completed.state == JobState.SUCCEEDED
    app = ui(backend)

    async def exercise() -> None:
        async with asyncio.timeout(15), app.run_test(size=(120, 30)) as pilot:
            await select_workspace(pilot, app, Workspace.RUNTIMES)
            await pilot.press("b", "enter")
            await wait_until(pilot, lambda: "No build required" in rendered(app), "reuse review")
            assert "Approve build" not in rendered(app)
            assert app.no_color == mono
            check_review_recommendation(app, "#review-installation")
            assert await click_action(pilot, "#review-installation")
            await wait_until(
                pilot, lambda: "Verified installation" in rendered(app), "reuse detail"
            )

    asyncio.run(exercise())
    assert run.effects == ["build"]
    assert backend.jobs.recent() == (completed,)


def test_packaged_build_keeps_the_original_job_when_the_pinned_pull_is_interrupted(
    tmp_path: Path,
) -> None:
    pulls: list[str] = []

    class InterruptedPull(External):
        def __call__(self, argv: tuple[str, ...], *, foreground: bool = False) -> Result:
            if argv[5:7] == ("image", "pull"):
                pulls.append(argv[-1])
                return Result(130, err="interrupted")
            return super().__call__(argv, foreground=foreground)

    run = InterruptedPull(base=False)
    backend = launcher(None, False, authority=tmp_path / "authority", run=run)
    backend.store.initialize()
    app = ui(backend)
    release = next(
        item for item in backend.runtimes().releases() if item.runtime.family == "radiance"
    )

    async def exercise() -> None:
        async with app.run_test(size=(120, 30)) as pilot:
            await wait_until(pilot, lambda: app.focused is app.first_use, "first-use choices")
            await pilot.press("enter")
            await wait_until(pilot, lambda: "Pinned base required" in rendered(app), "readiness")
            await pilot.press("enter")
            await wait_until(pilot, lambda: "Approve build" in rendered(app), "review")
            review = app.screen
            assert isinstance(review, ReviewScreen)
            assert review.submission is not None
            approved = review.submission.review
            (pull,) = [step for step in approved.steps if step.kind == "pull-base"]
            assert approved.target == release.id
            assert not any(step.kind in {"start", "verify"} for step in approved.steps)

            assert await click_action(pilot, "#review-build")
            await wait_until(pilot, lambda: review.receipt is not None, "admission receipt")
            assert review.receipt is not None
            (job,) = backend.jobs.recent()
            observed = await asyncio.to_thread(backend.run_worker, job.id, job.revision)
            assert observed.state == JobState.UNCERTAIN
            await wait_until(
                pilot, lambda: "uncertain" in rendered(app).casefold(), "uncertain Job"
            )
            assert await click_action(pilot, "#review-job")
            await wait_until(pilot, lambda: app.screen.id == "job", "original Job details")

            assert job.id in rendered(app)
            await pilot.press("f")
            assert app.screen.id == "job"
            assert "Review failed…" not in rendered(app)
            receipt = backend.operations().inspect_submission(review.receipt.submission_id)
            assert receipt is not None
            assert receipt.job_id == job.id
            assert receipt.digest == approved.digest
            assert pulls == [pull.target]
            assert [item.id for item in backend.jobs.recent()] == [job.id]

    asyncio.run(exercise())
    assert not run.effects
    assert not backend.runtimes().release(release.id).installations


@pytest.mark.parametrize("size", PRINCIPAL)
@pytest.mark.parametrize("pointer", [False, True])
def test_build_reviews_exact_bundle_without_models(
    tmp_path: Path, size: tuple[int, int], pointer: bool
) -> None:
    run = External()
    backend = runtime_without_models(tmp_path, run)
    release = release_row(workspace(backend))
    theme = "textual-light" if pointer else "textual-dark"
    app = ui(backend)
    app.theme = theme

    async def run_ui() -> None:
        async with asyncio.timeout(15), app.run_test(size=size) as pilot:
            await select_workspace(pilot, app, Workspace.RUNTIMES)
            assert "Advanced runtime actions…" not in check_bar(app)
            assert await click_action(pilot, "#shell-runtime_advanced")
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
            assert "Approve build" in rendered(app)
            text = rendered(app)
            assert "Wrap the pinned Radiance base image" in text
            assert "Register the verified package" in text
            assert "Build and install the image" in text
            assert "Download the missing pinned base" not in text
            assert "docker.io/stilldeadcode/radiance@sha256:" not in text
            await pilot.press("s")
            assert "Pinned base SHA-256:" in rendered(app)

    asyncio.run(run_ui())
    assert not run.effects
    assert not backend.store.roots.data.joinpath("bundles").exists()


# Both sudo implementations report the same refusal. Cover every pair of size, input and sudo.
@pytest.mark.parametrize(
    ("size", "pointer", "sudo_rs"),
    [
        pytest.param((120, 30), False, False, id="sudo-keyboard-120x30"),
        pytest.param((120, 30), True, True, id="sudo-rs-pointer-120x30"),
        pytest.param((80, 24), False, True, id="sudo-rs-keyboard-80x24"),
        pytest.param((80, 24), True, False, id="sudo-pointer-80x24"),
    ],
)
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
        runtimes=backend.runtimes(),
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
            assert "Approve build" in rendered(ui)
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
        runtimes=backend.runtimes(),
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
            await wait_until(pilot, lambda: "Approve build" in rendered(ui), "build review")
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
            assert "Approve build" not in rendered(app)

            if pointer:
                assert await pilot.click("#review-authenticate")
            else:
                await pilot.press("a")
            await app.workers.wait_for_complete()

            assert run.challenges == 1
            assert "Approve build" in rendered(app)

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
            assert "Approve build" not in rendered(app)
            await pilot.press("escape", "b")
            assert "Offline" in rendered(app)
            assert "Blocked:" in rendered(app)
            assert "Approve build" not in rendered(app)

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
