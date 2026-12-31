import asyncio
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager, nullcontext
from dataclasses import replace
from pathlib import Path
from threading import Event

import pytest
from textual.events import MouseDown, MouseUp
from textual.pilot import Pilot
from textual.widgets import Input, OptionList, Tabs

from llm_recipes import bootstrap
from llm_recipes.application.contracts import (
    Job,
    JobState,
    Request,
    Workspace,
)
from llm_recipes.application.jobs import worker_access_refused
from llm_recipes.application.runtimes.workspace import Family, Release, RuntimeWorkspace
from llm_recipes.bootstrap import Launcher, launcher
from llm_recipes.domain.contracts import Problem, Reason
from llm_recipes.infrastructure.processes import Result, Runner
from llm_recipes.tui.app import LauncherApp
from llm_recipes.tui.components.bar import ActionButton
from llm_recipes.tui.components.inventory import Target
from llm_recipes.tui.navigation.dialogs import Result as DialogResult
from llm_recipes.tui.workspaces.profiles.editor import Editor
from llm_recipes.tui.workspaces.runtimes import Versions
from llm_recipes.tui.workspaces.runtimes.build import RuntimeBuild, RuntimeChoice
from tests.instances.external import External, Hardware
from tests.instances.test_prepare import selected
from tests.instances.test_runtime import approve, install
from tests.runtimes.test_workspace import release_row, workspace
from tests.tui.navigation import select_workspace
from tests.tui.profiles.test_editor import ui
from tests.tui.shell.test_shell import BREAKPOINTS, PRINCIPAL, check_bar, click_action, rendered
from tests.tui.waits import wait_until


def runtime_backend(tmp_path: Path, run: Runner, *, offline: bool = False) -> Launcher:
    backend = launcher(
        None, offline, authority=tmp_path / "authority", host=Hardware(tmp_path), run=run
    )
    backend.store.initialize()
    return backend


def runtime_without_models(tmp_path: Path, run: External) -> Launcher:
    backend = runtime_backend(tmp_path, run)
    install(backend, tmp_path / "source")
    return backend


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


async def wait_for_decision(
    app: LauncherApp, pilot: Pilot[None], version: str = "v2.10.1"
) -> RuntimeBuild:
    action = f"Enter Build {version}"
    await wait_until(pilot, lambda: action in rendered(app), action)
    screen = app.screen
    assert isinstance(screen, RuntimeBuild)
    assert screen.id == "review"
    assert screen.query_one(Tabs).active == Workspace.RUNTIMES
    assert app.focused is screen.query_one("#build-releases", OptionList)
    assert screen.submission is not None
    text = check_bar(app)
    assert "Approve" not in text
    assert "Review build" not in text
    assert "Build requirements" in text
    assert "Docker" in text
    assert "Download" in text
    assert "Disk space" in text
    assert "s Details" in text
    assert "daemon-a" not in text
    assert screen.submission.id not in text
    return screen


async def open_build(app: LauncherApp, pilot: Pilot[None]) -> RuntimeBuild:
    await select_workspace(pilot, app, Workspace.RUNTIMES)
    return await wait_for_decision(app, pilot)


def check_progress(app: LauncherApp, job: Job) -> None:
    text = check_bar(app)
    assert job.id not in text
    assert job.review.store not in text
    assert job.review.target not in text
    assert "daemon-a" not in text
    assert "Enter Build" not in text
    assert "Esc Back" not in text
    assert "Check session access" not in text
    assert "Run in this session" not in text
    assert "Authenticate Docker" not in text
    assert "--foreground" not in text
    assert "s Details" in text


@pytest.mark.parametrize("size", PRINCIPAL)
@pytest.mark.parametrize("pointer", [False, True])
@pytest.mark.parametrize("first_use", [False, True], ids=["workspace", "first-use"])
def test_runtimes_previews_all_releases_and_restores_selection_after_switching_tabs(
    tmp_path: Path, size: tuple[int, int], pointer: bool, first_use: bool
) -> None:
    run = External(base=True)
    backend = runtime_backend(tmp_path, run)
    app = ui(backend)
    releases = backend.runtimes().releases()
    strata = next(item for item in releases if item.runtime.family == "strata")

    async def exercise() -> None:
        async with asyncio.timeout(15), app.run_test(size=size) as pilot:
            await wait_until(pilot, lambda: app.focused is app.first_use, "first-use choices")
            if first_use:
                if pointer:
                    assert await pilot.click("#first-use", offset=(3, 4))
                else:
                    await pilot.press("down", "down", "enter")
            elif pointer:
                assert await pilot.click(app.tabs.get_tab(Workspace.RUNTIMES))
            else:
                await select_workspace(pilot, app, Workspace.RUNTIMES)

            screen = await wait_for_decision(app, pilot)
            assert screen.query_one("#build-releases", OptionList).option_count == len(releases)
            text = rendered(app)
            assert "Radiance" in text
            assert "Strata" in text
            assert "TabbyAPI" in text
            assert "Available" in text
            assert "Esc Back" not in text
            await pilot.press("b", "v", "escape")
            assert app.screen is screen
            if pointer:
                assert await pilot.click("#build-releases", offset=(3, 1))
            else:
                await pilot.press("down")
            assert await wait_for_decision(app, pilot, strata.runtime.release) is screen
            assert screen.submission is not None
            assert screen.submission.review.target == strata.id

            destination = Workspace.MODELS if first_use else Workspace.INSTANCES
            if pointer:
                assert await pilot.click(screen.query_one(f"#{destination}"))
            else:
                await pilot.press("left" if first_use else "right")
            await wait_until(pilot, lambda: app.tabs.active == destination, "adjacent tab")
            assert len(app.screen_stack) == 1
            await select_workspace(pilot, app, Workspace.RUNTIMES)
            restored = await wait_for_decision(app, pilot, strata.runtime.release)
            assert restored.submission is not None
            assert restored.submission.review.target == strata.id

    asyncio.run(exercise())
    assert not run.effects
    assert not backend.jobs.recent()


def test_build_withholds_the_previous_target_when_no_releases_match(tmp_path: Path) -> None:
    run = External()
    backend = runtime_backend(tmp_path, run)
    app = ui(backend)

    async def exercise() -> None:
        async with app.run_test(size=(80, 24)) as pilot:
            screen = await open_build(app, pilot)
            await pilot.press("slash", "z", "enter", "enter")
            await wait_until(pilot, lambda: "No matching releases" in rendered(app), "empty filter")

            assert app.screen is screen
            assert screen.submission is None
            assert screen.query_one("#build-releases", OptionList).highlighted is None
            text = check_bar(app)
            assert "Enter Build" not in text
            assert "Radiance" not in text
            await pilot.press("escape")
            assert await wait_for_decision(app, pilot) is screen

    asyncio.run(exercise())
    assert not backend.jobs.recent()
    assert not run.effects


@pytest.mark.parametrize("size", PRINCIPAL)
def test_build_highlights_the_only_match_without_approving_from_the_filter(
    tmp_path: Path, size: tuple[int, int]
) -> None:
    backend = runtime_backend(tmp_path, External(base=True))
    app = ui(backend)

    async def exercise() -> None:
        async with app.run_test(size=size) as pilot:
            screen = await open_build(app, pilot)
            await pilot.press("slash", *"strata", "left", "right")
            assert app.focused is screen.query_one("#build-filter", Input)
            await pilot.press("enter")

            assert await wait_for_decision(app, pilot, "v0.2.33") is screen
            assert screen.query_one("#build-releases", OptionList).option_count == 1
            assert "Radiance" not in rendered(app)

    asyncio.run(exercise())
    assert not backend.jobs.recent()


def test_build_distinguishes_cached_bases_from_build_downloads_offline(tmp_path: Path) -> None:
    run = External(base=True)
    backend = runtime_backend(tmp_path, run, offline=True)
    app = ui(backend)

    async def exercise() -> None:
        async with app.run_test(size=(80, 24)) as pilot:
            await open_build(app, pilot)
            assert "No network transfer planned" in rendered(app)
            assert "~128 GiB peak allowance" in rendered(app)

            await pilot.press("down")
            await wait_until(pilot, lambda: "No base pull" in rendered(app), "cached Strata base")
            assert "build downloads unknown" in rendered(app)
            assert "Enter Build" not in rendered(app)
            assert "No network transfer planned" not in rendered(app)

    asyncio.run(exercise())
    assert not run.effects
    assert not backend.jobs.recent()


@pytest.mark.parametrize("size", PRINCIPAL)
def test_build_refuses_approval_when_the_pinned_base_is_unavailable_offline(
    tmp_path: Path, size: tuple[int, int]
) -> None:
    run = External(base=False)
    backend = runtime_backend(tmp_path, run, offline=True)
    app = ui(backend)

    async def exercise() -> None:
        async with app.run_test(size=size) as pilot:
            await wait_until(pilot, lambda: app.focused is app.first_use, "first-use choices")
            await pilot.press("down", "down", "enter")
            await wait_until(pilot, lambda: "pinned base" in rendered(app), "offline blocker")
            screen = app.screen
            assert isinstance(screen, RuntimeBuild)
            decision = check_bar(app)
            assert "Offline" in decision
            assert "Base up to 438.71 MiB" in decision
            assert "Docker" in decision
            assert "Build v2.10.1" not in decision
            assert "Approve" not in decision
            await pilot.press("enter", "s")
            assert "Pinned base SHA-256" in rendered(app)
            assert "Build v2.10.1" not in rendered(app)
            await pilot.press("escape", "escape")
            assert app.screen is screen
            assert app.focused is screen.query_one("#build-releases")

    asyncio.run(exercise())
    assert not backend.jobs.recent()
    assert not run.effects


@pytest.mark.parametrize("source", ["row", "confirmation"])
def test_build_ignores_a_queued_selection_after_filtering(tmp_path: Path, source: str) -> None:
    backend = runtime_backend(tmp_path, External(base=True))
    app = ui(backend)

    async def exercise() -> None:
        async with app.run_test(size=(80, 24)) as pilot:
            screen = await open_build(app, pilot)
            await pilot.press("slash")
            field = screen.query_one("#build-filter", Input)
            assert app.focused is field
            if source == "row":
                screen.query_one("#build-releases", OptionList).action_select()
            else:
                screen.query_one("#review-build", ActionButton).press()
            field.value = "strata"
            await pilot.press("enter")

            assert await wait_for_decision(app, pilot, "v0.2.33") is screen

    asyncio.run(exercise())
    assert not backend.jobs.recent()


@pytest.mark.parametrize("selector", ["#build-releases", "#review-build"])
@pytest.mark.parametrize("during_reload", [False, True])
def test_build_rejects_pointer_release_after_resize_guard(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, selector: str, during_reload: bool
) -> None:
    backend = runtime_backend(tmp_path, External(base=True))
    app = ui(backend)
    started, finish = Event(), Event()
    releases = RuntimeWorkspace.releases

    def read(service: RuntimeWorkspace, family_id: str | None = None) -> tuple[Release, ...]:
        started.set()
        assert finish.wait(10)
        return releases(service, family_id)

    async def exercise() -> None:
        async with app.run_test(size=(80, 24)) as pilot:
            screen = await open_build(app, pilot)
            x, y = screen.query_one(selector).region.offset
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
                    await wait_for_decision(app, pilot)
                app.post_message(MouseUp(None, x + 3, y, 0, 0, 1, False, False, False))
                await pilot.pause()
                assert app.screen is screen
            finally:
                finish.set()
            await wait_for_decision(app, pilot)
            assert not backend.jobs.recent()
            assert await pilot.click(selector, offset=(3, 0))
            if selector == "#build-releases":
                await wait_for_decision(app, pilot)
                assert not backend.jobs.recent()
            else:
                await wait_until(pilot, lambda: "Queued" in rendered(app), "fresh approval")
                assert len(backend.jobs.recent()) == 1

    asyncio.run(exercise())


@pytest.mark.parametrize("missing", [False, True], ids=["changed-bundle", "missing-release"])
def test_build_withholds_approval_when_the_exact_release_disappears_on_reload(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, missing: bool
) -> None:
    backend = runtime_backend(tmp_path, External(base=True))
    app = ui(backend)
    chosen, *others = backend.runtimes().releases()
    changed = replace(chosen, runtime=replace(chosen.runtime, bundle="a" * 64))
    refreshed = tuple(others) if missing else (changed, *others)

    async def exercise() -> None:
        async with app.run_test(size=(80, 24)) as pilot:
            screen = await open_build(app, pilot)
            await pilot.resize_terminal(79, 24)
            monkeypatch.setattr(
                RuntimeWorkspace, "releases", lambda _service, _family=None: refreshed
            )
            await pilot.resize_terminal(80, 24)
            await wait_until(
                pilot, lambda: "Selection unavailable" in rendered(app), "release refusal"
            )
            await pilot.press("enter")
            assert app.screen is screen
            assert "Enter Build" not in rendered(app)
            assert screen.submission is None

    asyncio.run(exercise())
    assert not backend.jobs.recent()


def test_build_distinguishes_registered_bundles_with_the_same_version(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    backend = runtime_backend(tmp_path, External(base=True))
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
            await select_workspace(pilot, app, Workspace.RUNTIMES)
            await wait_until(pilot, lambda: "1111" in rendered(app), "distinct bundle labels")
            choices = app.screen.query_one("#build-releases", OptionList)
            assert choices.option_count == 2
            assert original_digest not in rendered(app)
            assert other_digest not in rendered(app)
            await pilot.press("slash", *other_digest[24:40], "enter")
            await wait_until(pilot, lambda: choices.option_count == 1, "digest filter")
            assert choices.highlighted == 0
            assert "1111" in rendered(app)

    asyncio.run(exercise())
    assert not backend.jobs.recent()


def picker_text(app: LauncherApp) -> str:
    return "\n".join(" ".join(line.split()) for line in rendered(app).splitlines())


@pytest.mark.parametrize("edit_filter", [False, True], ids=["resize", "edit-filter"])
def test_release_picker_restores_decision_after_reload_interaction(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, edit_filter: bool
) -> None:
    backend = runtime_backend(tmp_path, External(base=True))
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
            await pilot.press("enter", "f3")
            await wait_until(pilot, lambda: "Radiance v2.10.1" in picker_text(app), "release list")
            picker = app.screen
            assert isinstance(picker, RuntimeBuild)
            await pilot.press("slash", *"radiance", "enter")
            await wait_until(pilot, lambda: "Enter Build" in rendered(app), "review")
            held.set()
            try:
                await pilot.press("r")
                assert await asyncio.to_thread(started.wait, 4)
                if edit_filter:
                    picker.field.value = "strata"
                    release_read.set()
                else:
                    await pilot.resize_terminal(79, 24)
                    await pilot.press("enter")
                    await pilot.resize_terminal(80, 24)
                await wait_until(pilot, lambda: "Enter Build" in rendered(app), "restored action")
                assert picker.field.value == ("strata" if edit_filter else "radiance")
                assert app.focused is picker.choices
                assert ("Strata" if edit_filter else "Radiance v2.10.1") in picker_text(app)
                assert picker is app.screen
            finally:
                release_read.set()

    asyncio.run(exercise())
    assert not backend.jobs.recent()


def test_release_picker_avoids_scrolling_when_three_identities_wrap(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    backend = runtime_backend(tmp_path, External(base=True))
    bundles = tuple(
        replace(r, runtime=replace(r.runtime, release="v" + "1" * 52))
        for r in backend.runtimes().releases()
    )
    monkeypatch.setattr(RuntimeWorkspace, "releases", lambda _service, _family=None: bundles)
    app = ui(backend)

    async def exercise() -> None:
        async with app.run_test(size=(120, 30)) as pilot:
            await wait_until(pilot, lambda: app.first_use.display, "first-use choices")
            await pilot.press("enter", "f3")
            await wait_until(pilot, lambda: "3 releases" in rendered(app), "release choices")

            assert isinstance(app.screen, RuntimeBuild)
            assert app.screen.choices.max_scroll_y == 0
            assert "TabbyAPI" in rendered(app)

    asyncio.run(exercise())


def test_profile_release_selection_preserves_draft_when_leaving_without_a_choice(
    tmp_path: Path,
) -> None:
    run = External(base=True)
    backend = runtime_backend(tmp_path, run)
    app = ui(backend)

    async def exercise() -> None:
        async with asyncio.timeout(15), app.run_test(size=(80, 24)) as pilot:
            await wait_until(pilot, lambda: app.first_use.display, "first-use choices")
            await pilot.press("enter")
            await wait_until(pilot, lambda: app.screen.id == "editor", "draft")
            field = app.screen.query_one("#profile-name", Input)
            field.focus()
            await pilot.press("d", "e", "s", "k", "f3")
            await wait_until(pilot, lambda: "v2.10.1 Available" in picker_text(app), "release list")
            assert "Esc Back" in rendered(app)
            assert isinstance(app.screen, RuntimeBuild)
            assert app.screen.choices.has_focus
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

    backend = runtime_backend(tmp_path, LongIdentity(base=False))
    app = ui(backend)

    async def exercise() -> None:
        async with app.run_test(size=(120, 30)) as pilot:
            await wait_until(pilot, lambda: app.focused is app.first_use, "first-use choices")
            await pilot.press("enter", "f3")
            await pilot.press("slash", *"rad", "enter")
            await wait_until(pilot, lambda: "Enter Build v2.10.1" in rendered(app), "inputs")

            for width in (120, 80, 160):
                await pilot.resize_terminal(width, 30)
                text = rendered(app)
                assert "Download" in text
                assert "download the base" in text
                assert "Enter Build v2.10.1" in text
                await pilot.press("s")
                assert daemon in "".join(rendered(app).split())
                await pilot.press("escape")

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
            assert app.resources
            picker = app.resources.release_picker(backend.observe(Workspace.PROFILES), "")
            await app.push_screen(picker)
            await wait_until(pilot, lambda: "Enter Use this runtime" in rendered(app), "registered")
            assert "Radiance" in rendered(app)
            original = picker.highlighted_release
            assert original is not None
            assert original.runtime.family == "strata"
            monkeypatch.setattr(RuntimeWorkspace, "release", held_lookup)
            try:
                await pilot.press("enter")
                assert await asyncio.to_thread(started.wait, 4)
                await pilot.press("slash", *"rad", "enter")
                await wait_until(
                    pilot, lambda: "Enter Build v2.10.1" in rendered(app), "new preview"
                )

                text = rendered(app)
                assert "Radiance" in text
                assert "Strata" not in text
                assert "Use this runtime" not in text
            finally:
                finish.set()
            assert app.screen is picker

    asyncio.run(exercise())


@pytest.mark.parametrize("change", ["bundle", "registration"])
def test_release_picker_refuses_changed_release_on_explicit_use(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, change: str
) -> None:
    backend = runtime_without_models(tmp_path, External(base=True))
    original_jobs = backend.jobs.recent()
    app = ui(backend)
    original = backend.runtimes().releases()[0]
    changed = (
        replace(original, runtime=replace(original.runtime, bundle="0" * 64))
        if change == "bundle"
        else replace(original, registered=False)
    )

    async def exercise() -> None:
        async with app.run_test(size=(80, 24)) as pilot:
            await wait_until(pilot, lambda: app.focused is not None, "shell")
            assert app.resources
            picker = app.resources.release_picker(backend.observe(Workspace.PROFILES), original.id)
            await app.push_screen(picker)
            await wait_until(pilot, lambda: "Enter Use this runtime" in rendered(app), "registered")
            monkeypatch.setattr(RuntimeWorkspace, "release", lambda _service, _key: changed)

            assert await pilot.click("#review-use_runtime")
            await wait_until(pilot, lambda: "no longer available" in rendered(app), "refusal")
            assert app.screen is picker
            focus = app.focused
            selected = picker.selected
            await pilot.resize_terminal(120, 30)
            assert "no longer available" in rendered(app)
            assert picker.selected == selected
            assert app.focused is focus

    asyncio.run(exercise())
    assert backend.jobs.recent() == original_jobs


@pytest.mark.parametrize("size", PRINCIPAL)
def test_release_picker_returns_exact_registered_target_without_build_preview(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, size: tuple[int, int]
) -> None:
    backend = runtime_without_models(tmp_path, External(base=True))
    original_jobs = backend.jobs.recent()
    app = ui(backend)
    original = backend.runtimes().releases()[0]
    results: list[DialogResult | None] = []

    def unexpected_preview(*_args: object) -> None:
        pytest.fail("A registered runtime must not require Docker or a build review")

    monkeypatch.setattr(RuntimeWorkspace, "build_preview", unexpected_preview)

    async def exercise() -> None:
        async with app.run_test(size=size) as pilot:
            await wait_until(pilot, lambda: app.focused is not None, "shell")
            assert app.resources
            snapshot = backend.observe(Workspace.PROFILES)
            picker = app.resources.release_picker(snapshot, original.id)
            await app.push_screen(picker, results.append)
            await wait_until(pilot, lambda: "Enter Use this runtime" in rendered(app), "registered")
            assert "Esc Back" in rendered(app)
            assert "Docker" not in rendered(app)
            await pilot.press("left", "right")
            assert app.screen is picker
            await pilot.press("t")
            await wait_until(pilot, lambda: app.screen.id == "bundle", "bundle registration")
            await pilot.press("escape")
            await wait_until(pilot, lambda: "Enter Use this runtime" in rendered(app), "registered")
            assert not results

            await pilot.press("enter")
            await wait_until(pilot, lambda: bool(results), "runtime selection")
            (choice,) = results
            assert isinstance(choice, RuntimeChoice)
            assert choice.target == Target(snapshot.store, original.id, original.runtime.bundle)

    asyncio.run(exercise())
    assert backend.jobs.recent() == original_jobs


@pytest.mark.parametrize(
    ("size", "action"), [((80, 24), "enter"), ((120, 30), "click"), ((80, 24), "escape")]
)
def test_profile_build_changes_draft_only_after_explicit_use_release(
    tmp_path: Path, size: tuple[int, int], action: str
) -> None:
    run = External(base=True)
    backend = runtime_backend(tmp_path, run)
    app = ui(backend)

    async def exercise() -> None:
        async with asyncio.timeout(20), app.run_test(size=size) as pilot:
            await wait_until(pilot, lambda: app.first_use.display, "first-use choices")
            await pilot.press("enter")
            await wait_until(pilot, lambda: app.screen.id == "editor", "profile draft")
            draft = app.screen
            assert isinstance(draft, Editor)
            await pilot.press("d", "e", "s", "k", "f3")
            await wait_until(pilot, lambda: "Enter Build v2.10.1" in rendered(app), "decision")
            setup = app.screen
            assert isinstance(setup, RuntimeBuild)
            assert "Esc Back" in rendered(app)
            assert "Use this runtime" not in rendered(app)
            assert await click_action(pilot, "#review-build")
            await wait_until(pilot, lambda: "View job" in rendered(app), "receipt")
            assert app.screen is setup
            assert "Use this runtime" not in rendered(app)
            (job,) = backend.jobs.recent()
            done = await asyncio.to_thread(backend.run_worker, job.id, job.revision)
            assert done.state == JobState.SUCCEEDED
            await wait_until(pilot, lambda: "Enter Use this runtime" in rendered(app), "built")
            assert app.screen is setup
            assert "Built" in rendered(app)
            assert "release" not in draft.selected
            await pilot.press("i")
            await wait_until(
                pilot, lambda: "Verified installation" in rendered(app), "installation"
            )
            await pilot.press("escape")
            await wait_until(pilot, lambda: "Enter Use this runtime" in rendered(app), "built")
            assert "release" not in draft.selected

            if action == "click":
                assert await pilot.click("#review-use_runtime")
            else:
                await pilot.press(action)
            await wait_until(pilot, lambda: app.screen is draft, "return to draft")
            assert draft.name_input.value == "desk"
            if action == "escape":
                assert "release" not in draft.selected
            else:
                await wait_until(pilot, lambda: "release" in draft.selected, "draft selection")
                assert draft.selected["release"] == job.review.target

    asyncio.run(exercise())
    assert run.effects == ["build"]


@pytest.mark.parametrize("size", PRINCIPAL)
@pytest.mark.parametrize(
    ("change", "delta"),
    [
        ("base", "Removed: Download the missing pinned base"),
        ("access", "Docker access: direct → cached"),
        ("access-pull", "Docker access: direct → cached"),
    ],
)
def test_build_review_keeps_the_delta_visible_after_inspecting_revised_work(
    tmp_path: Path, size: tuple[int, int], change: str, delta: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    from llm_recipes.application.runtimes.capacity import Capacity
    from llm_recipes.infrastructure.docker import Docker, Engine

    def capacity(_docker: Docker, engine: Engine) -> Capacity:
        return Capacity((350 if engine.route == "direct" else 400) << 30, layout="shared")

    monkeypatch.setattr(Docker, "capacity", capacity)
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

    backend = runtime_backend(tmp_path, docker)
    scheduled: list[str] = []
    monkeypatch.setattr(bootstrap, "require_foreground_terminal", lambda: None)
    app = LauncherApp(
        backend,
        operations=backend.operations(spawn=lambda key, _: scheduled.append(key)),
        runtimes=backend.runtimes(),
        admit_session_build=backend.admit_session_build,
        run_here=backend.run_docker_job_here,
        authenticate=lambda: pytest.fail("A cached grant needs no prompt"),
    )

    async def exercise() -> None:
        nonlocal cached
        async with app.run_test(size=size) as pilot:
            screen = await open_build(app, pilot)
            if change == "base":
                run.base = True
                await pilot.press("r")
            else:
                cached = True
                await pilot.press("enter", "enter")
            await wait_until(pilot, lambda: "View changes" in rendered(app), "changed review")
            assert not backend.jobs.recent()
            await pilot.press("v")
            assert delta in rendered(app)
            assert "Build v2.10.1" not in rendered(app)
            await pilot.press("escape")
            assert delta in rendered(app)
            if cached:
                assert "Docker Ready · Rechecked at build time" in " ".join(rendered(app).split())
                assert "400 GiB free" in rendered(app)
                if change == "access-pull":
                    assert "Base up to 438.71 MiB" in rendered(app)
                else:
                    assert "No network transfer planned" in rendered(app)
            else:
                await pilot.press("s")
                assert "Disk peak: ~160 GiB → ~128 GiB" in rendered(app)
                assert "Download size: unknown → 0 B" in rendered(app)
                assert "Build v2.10.1" not in rendered(app)
                await pilot.press("escape")
            assert not backend.jobs.recent()
            assert screen.submission is not None
            revised = screen.submission.review
            assert await click_action(pilot, "#review-build")
            expected = "Succeeded" if cached else "Queued"
            await wait_until(pilot, lambda: expected in rendered(app), "changed review receipt")
            assert app.screen is screen
            (job,) = backend.jobs.recent()
            assert job.review.digest == revised.digest
            assert [step.kind for step in job.review.steps] == [
                "register-packaged-bundle",
                *(["pull-base"] if change == "access-pull" else []),
                "build-image",
            ]
            assert scheduled == ([] if cached else [job.id])

    asyncio.run(exercise())
    expected = {"access-pull": ["pull", "build"], "access": ["build"], "base": []}
    assert run.effects == expected[change]


async def complete_build(app: LauncherApp, pilot: Pilot[None], backend: Launcher) -> Job:
    assert await click_action(pilot, "#review-build")
    await wait_until(pilot, lambda: "Queued" in rendered(app), "receipt")
    (job,) = backend.jobs.recent()
    completed = await asyncio.to_thread(backend.run_worker, job.id, job.revision)
    assert completed.state == JobState.SUCCEEDED
    await wait_until(pilot, lambda: "Succeeded" in rendered(app), "completed build")
    return completed


@pytest.mark.layout
@pytest.mark.parametrize("size", [*PRINCIPAL, *BREAKPOINTS])
@pytest.mark.parametrize("stale", [False, True], ids=["matching-image", "changed-image"])
def test_build_inspects_only_the_installation_from_its_completed_receipt(
    tmp_path: Path, size: tuple[int, int], stale: bool
) -> None:
    run = External(base=True)
    backend = runtime_backend(tmp_path, run)
    app = ui(backend)

    async def exercise() -> None:
        async with asyncio.timeout(20), app.run_test(size=size) as pilot:
            review = await open_build(app, pilot)
            job = await complete_build(app, pilot, backend)
            assert app.screen is review
            check_progress(app, job)
            assert "built locally" in rendered(app)
            await pilot.press("s")
            assert "Hide details" in check_bar(app)
            assert job.id in rendered(app)
            assert "daemon-a" in rendered(app)
            assert "No model was started or tested." in rendered(app)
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
    backend = runtime_backend(tmp_path, run)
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
            await open_build(app, pilot)
            job = await complete_build(app, pilot, backend)

            assert await click_action(pilot, "#review-installation")
            await wait_until(
                pilot, lambda: "Authenticate and inspect" in rendered(app), "access action"
            )
            assert not authenticated.is_set()
            assert await click_action(pilot, "#details-authenticate")
            await wait_until(pilot, lambda: "Verified installation" in rendered(app), "same result")

            assert attempted_jobs == [job.id, job.id]
            assert backend.jobs.recent() == (job,)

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
    backend = runtime_backend(tmp_path, run)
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
            await wait_until(pilot, lambda: "No build required" in rendered(app), "reuse review")
            assert "Build v2.10.1" not in rendered(app)
            assert "Approve" not in rendered(app)
            assert app.no_color == mono
            assert app.focused is app.screen.query_one("#build-releases")
            assert "Reuse the verified image" in check_bar(app)
            await pilot.press("enter")
            assert await click_action(pilot, "#review-installation")
            await wait_until(
                pilot, lambda: "Verified installation" in rendered(app), "reuse detail"
            )

    asyncio.run(exercise())
    assert run.effects == ["build"]
    assert backend.jobs.recent() == (completed,)


def test_build_shows_failed_step_without_reconciliation_when_strata_vision_exits(
    tmp_path: Path,
) -> None:
    class VisionFailure(External):
        def __call__(self, argv: tuple[str, ...], *, foreground: bool = False) -> Result:
            if argv[5:6] == ("build",):
                self.effects.append("build")
                return Result(
                    1,
                    err='ERROR: failed to solve: process "/bin/sh -c cmake -S /private/source '
                    '&& cmake --build . --target strata-vision --parallel 4" '
                    "did not complete successfully: exit code: 1",
                )
            return super().__call__(argv, foreground=foreground)

    run = VisionFailure(base=True)
    backend = runtime_backend(tmp_path, run)
    app = ui(backend)

    async def exercise() -> None:
        async with app.run_test(size=(80, 24)) as pilot:
            await open_build(app, pilot)
            await pilot.press("slash", *"strata", "enter")
            screen = await wait_for_decision(app, pilot, "v0.2.33")
            await pilot.press("enter")
            await wait_until(pilot, lambda: "Queued" in rendered(app), "admitted build")
            (job,) = backend.jobs.recent()

            result = await asyncio.to_thread(backend.run_worker, job.id, job.revision)

            assert result.state == JobState.FAILED
            assert result.actions == ("retry_failed",)
            await wait_until(
                pilot,
                lambda: (
                    "Strata vision CMake step failed (exit 1)" in " ".join(rendered(app).split())
                ),
                "failed vision command",
            )
            assert app.screen is screen
            assert "reconcile" not in rendered(app).lower()
            assert "/private" not in rendered(app)

    asyncio.run(exercise())
    assert run.effects == ["build"]


@pytest.mark.parametrize("build_error", [False, True], ids=["interrupted-pull", "buildx-error"])
def test_packaged_build_keeps_the_original_job_when_a_docker_step_is_uncertain(
    tmp_path: Path,
    build_error: bool,
) -> None:
    pulls: list[str] = []

    class InterruptedDocker(External):
        def __call__(self, argv: tuple[str, ...], *, foreground: bool = False) -> Result:
            if argv[5:7] == ("image", "pull"):
                pulls.append(argv[-1])
                if not build_error:
                    return Result(130, err="interrupted")
            if argv[5] == "build" and build_error:
                self.effects.append("build")
                return Result(1, err="ERROR: mkdir /proc/self/buildx: permission denied\ntoken=xyz")
            return super().__call__(argv, foreground=foreground)

    run = InterruptedDocker(base=False)
    backend = runtime_backend(tmp_path, run)
    app = LauncherApp(
        backend,
        operations=backend.operations(spawn=lambda *_: None),
        recovery=backend.job_recovery(),
        profiles=backend.editor(),
        runtimes=backend.runtimes(),
    )
    release = next(
        item for item in backend.runtimes().releases() if item.runtime.family == "radiance"
    )

    async def exercise() -> None:
        async with app.run_test(size=(80, 24) if build_error else (120, 30)) as pilot:
            await wait_until(pilot, lambda: app.focused is app.first_use, "first-use choices")
            await pilot.press("down", "down", "enter")
            review = await wait_for_decision(app, pilot)
            assert review.submission is not None
            approved = review.submission.review
            (pull,) = [step for step in approved.steps if step.kind == "pull-base"]
            assert approved.target == release.id
            assert not any(step.kind in {"start", "verify"} for step in approved.steps)

            assert await click_action(pilot, "#review-build")
            await wait_until(pilot, lambda: "Queued" in rendered(app), "admission receipt")
            assert review.receipt is not None
            (job,) = backend.jobs.recent()
            observed = await asyncio.to_thread(backend.run_worker, job.id, job.revision)
            assert observed.state == JobState.UNCERTAIN
            await wait_until(
                pilot, lambda: "uncertain" in rendered(app).casefold(), "uncertain Job"
            )
            assert app.screen is review
            assert release.runtime.release in rendered(app)
            assert "Build v2.10.1" not in rendered(app)
            if build_error:
                assert "Buildx cannot write its state (exit 1). Reconcile in Jobs." in rendered(app)
                assert "token=xyz" not in rendered(app)
            assert await click_action(pilot, "#review-job")
            await wait_until(pilot, lambda: app.screen.id == "job", "original Job details")

            assert job.id in rendered(app)
            if build_error:
                assert "Buildx cannot write its state" in " ".join(rendered(app).split())
                assert "token=xyz" not in rendered(app)
                await pilot.press("e")
                await wait_until(pilot, lambda: app.screen.id == "reconcile", "reconcile decision")
                assert await pilot.click("#reconcile-confirm")
                await wait_until(
                    pilot,
                    lambda: "Last check: No matching image" in " ".join(rendered(app).split()),
                    "missing image explanation",
                )
                text = " ".join(rendered(app).split())
                assert "Buildx cannot write its state" in text
                assert "Do not rebuild" in text
                assert "Reconcile in Jobs" not in text
                assert "reconcile before retry" not in text
            await pilot.press("f")
            assert app.screen.id == "job"
            assert "Review failed…" not in rendered(app)
            receipt = backend.operations().inspect_submission(review.receipt.submission_id)
            assert receipt is not None
            assert receipt.job_id == job.id
            assert receipt.digest == approved.digest
            assert pulls == [pull.target]
            assert [item.id for item in backend.jobs.recent()] == [job.id]
            if build_error:
                await pilot.press("escape")
                await wait_until(pilot, lambda: "Last check:" in rendered(app), "refreshed build")
                assert "Do not rebuild" in rendered(app)
                assert "reconcile before retry" not in rendered(app)
                await select_workspace(pilot, app, Workspace.JOBS)
                await pilot.press("ctrl+a")
                await wait_until(pilot, lambda: "Do not rebuild" in rendered(app), "attention row")
                assert "reconcile before retry" not in rendered(app)

    asyncio.run(exercise())
    assert run.effects == (["pull", "build"] if build_error else [])
    assert not backend.runtimes().release(release.id).installations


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
    assert "Download Base up to 8.81 GiB · build downloads unknown" in " ".join(text.split())

    await pilot.press("s")
    assert bundle in rendered(app)
    assert "Approve build" not in rendered(app)
    await pilot.press("s")
    assert app.focused is app.screen.query_one("#review-back")


@pytest.mark.parametrize("size", PRINCIPAL)
@pytest.mark.parametrize("pointer", [False, True])
def test_advanced_actions_review_the_exact_bundle_without_models(
    tmp_path: Path, size: tuple[int, int], pointer: bool
) -> None:
    run = External()
    backend = runtime_without_models(tmp_path, run)
    release = release_row(workspace(backend))
    app = ui(backend)
    app.theme = "textual-light" if pointer else "textual-dark"

    async def run_ui() -> None:
        async with asyncio.timeout(15), app.run_test(size=size) as pilot:
            await select_workspace(pilot, app, Workspace.RUNTIMES)
            screen = await wait_for_decision(app, pilot, release.runtime.release)
            assert "Advanced runtime actions…" not in check_bar(app)
            if pointer:
                assert await click_action(pilot, "#review-install")
            else:
                await pilot.press("t")
            assert app.screen.id == "bundle"
            await pilot.press("escape")
            assert app.screen is screen
            assert await click_action(pilot, "#review-runtime_advanced")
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
            assert app.screen is screen
            assert release.runtime.release in rendered(app)

    asyncio.run(run_ui())
    assert not run.effects


@pytest.mark.parametrize("size", PRINCIPAL)
@pytest.mark.parametrize("pointer", [False, True])
@pytest.mark.parametrize("registered", [False, True], ids=["packaged", "registered"])
def test_build_follows_one_model_free_job_in_place_until_done(
    tmp_path: Path, size: tuple[int, int], pointer: bool, registered: bool
) -> None:
    building, finish = Event(), Event()

    class HeldBuild(External):
        def __call__(self, argv: tuple[str, ...], *, foreground: bool = False) -> Result:
            if argv[5:6] == ("build",):
                building.set()
                assert finish.wait(10)
            return super().__call__(argv, foreground=foreground)

    run = HeldBuild(base=True)
    backend = (
        runtime_without_models(tmp_path, run) if registered else runtime_backend(tmp_path, run)
    )
    previous = backend.jobs.recent()
    release = backend.runtimes().releases()[0]
    assert release.registered == registered
    version = release.runtime.release
    scheduled: list[str] = []
    app = LauncherApp(
        backend,
        operations=backend.operations(spawn=lambda key, _: scheduled.append(key)),
        runtimes=backend.runtimes(),
        admit_session_build=backend.admit_session_build,
        run_here=lambda _: pytest.fail("A delayed worker is not an access refusal"),
        check_access=lambda _: pytest.fail("Healthy builds need no session check"),
        authenticate=lambda: pytest.fail("Healthy builds need no password prompt"),
    )
    app.theme = "textual-light" if pointer else "textual-dark"

    async def run_ui() -> None:
        async with asyncio.timeout(20), app.run_test(size=size) as pilot:
            await select_workspace(pilot, app, Workspace.RUNTIMES)
            screen = await wait_for_decision(app, pilot, version)
            assert screen.submission is not None
            approved = screen.submission.review
            assert approved.target == release.id
            assert release.runtime.bundle not in rendered(app)
            assert "docker.io/stilldeadcode/radiance@sha256:" not in rendered(app)
            assert "Download the missing pinned base" not in rendered(app)
            await pilot.press("s")
            assert "Pinned base SHA-256:" in rendered(app)
            assert "Enter Build" not in rendered(app)
            await pilot.press("escape")
            assert await wait_for_decision(app, pilot, version) is screen
            assert not scheduled
            assert not run.effects

            if pointer:
                assert await pilot.click("#review-build", times=2)
            else:
                await pilot.press("enter", "enter")
            await wait_until(pilot, lambda: "Queued" in rendered(app), "queued build")
            assert app.screen is screen
            assert version in rendered(app)
            (key,) = scheduled
            job = backend.jobs.inspect_job(key)
            assert job.review.digest == approved.digest
            assert job.state == JobState.QUEUED
            expected_steps = (
                ["build-image"] if registered else ["register-packaged-bundle", "build-image"]
            )
            assert [step.kind for step in job.review.steps] == expected_steps
            check_progress(app, job)
            await pilot.press("k", "x", "ctrl+o")
            assert "Check session access" not in rendered(app)
            assert "Run in this session" not in rendered(app)
            await pilot.press("escape")
            assert backend.jobs.inspect_job(key) == job
            assert not run.effects

            worker = asyncio.create_task(asyncio.to_thread(backend.run_worker, key, job.revision))
            try:
                assert await asyncio.to_thread(building.wait, 4)
                await wait_until(pilot, lambda: "Running" in rendered(app), "running build")
                assert app.screen is screen
                assert version in rendered(app)
                assert ("0 of 1" if registered else "1 of 2") in rendered(app)
                check_progress(app, job)
            finally:
                finish.set()
                completed = await worker
            assert completed.state == JobState.SUCCEEDED
            await wait_until(pilot, lambda: "Succeeded" in rendered(app), "completed build")
            assert app.screen is screen
            assert version in rendered(app)
            assert "Built" in rendered(app)
            check_progress(app, completed)
            await pilot.press("right")
            await select_workspace(pilot, app, Workspace.RUNTIMES)
            await wait_until(pilot, lambda: "Succeeded" in rendered(app), "restored receipt")
            assert version in rendered(app)
            await pilot.press("s")
            assert key in rendered(app)
            assert "No model was started or tested." in rendered(app)
            assert backend.jobs.recent() == (completed, *previous)

    asyncio.run(run_ui())
    assert run.effects == ["build"]


@pytest.mark.parametrize(
    ("size", "pointer", "sudo_rs"),
    [
        pytest.param((120, 30), False, False, id="sudo-keyboard-120x30"),
        pytest.param((120, 30), True, True, id="sudo-rs-pointer-120x30"),
        pytest.param((80, 24), False, True, id="sudo-rs-keyboard-80x24"),
        pytest.param((80, 24), True, False, id="sudo-pointer-80x24"),
    ],
)
@pytest.mark.parametrize("worker_wins", [False, True], ids=["continue", "already-claimed"])
def test_build_continues_only_the_approved_job_after_explicit_worker_refusal(
    tmp_path: Path,
    size: tuple[int, int],
    pointer: bool,
    sudo_rs: bool,
    worker_wins: bool,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    run = External(base=True)
    backend = runtime_backend(tmp_path, run)
    prefix = ("/usr/bin/sudo", "-n", "--") if sudo_rs else ("/usr/bin/sudo", "-n", "-N", "--")
    version = "sudo-rs 0.2.14" if sudo_rs else "Sudo version 1.9.17p2"
    prompt = "interactive authentication is required" if sudo_rs else "a password is required"

    def denied(argv: tuple[str, ...], *, foreground: bool = False) -> Result:
        assert not foreground
        if argv[0] == "/usr/bin/docker":
            return Result(1, err="permission denied")
        if argv == ("/usr/bin/sudo", "-V"):
            return Result(0, version)
        assert argv[: len(prefix)] == prefix
        return Result(1, err=f"sudo: {prompt}")

    detached = replace(backend, docker=replace(backend.docker, run=denied, long_run=denied))
    refusals: list[str] = []
    attempted: list[Job] = []
    started, finish, returned = Event(), Event(), Event()

    def spawn(key: str, revision: int) -> None:
        with pytest.raises(Problem) as refused:
            detached.run_worker(key, revision)
        assert refused.value.reason == Reason.INTERACTIVE
        refusals.append(key)

    def run_here(job: Job) -> Job:
        attempted.append(job)
        started.set()
        assert finish.wait(10)
        result = backend.run_docker_job_here(job)
        returned.set()
        return result

    monkeypatch.setattr(bootstrap, "require_foreground_terminal", lambda: None)
    app = LauncherApp(
        backend,
        operations=backend.operations(spawn=spawn),
        runtimes=backend.runtimes(),
        admit_session_build=backend.admit_session_build,
        run_here=run_here,
        check_access=lambda _: pytest.fail("No separate access action is needed"),
        authenticate=lambda: pytest.fail("Direct access needs no password prompt"),
    )
    app.theme = "textual-light" if pointer else "textual-dark"

    async def exercise() -> None:
        async with asyncio.timeout(20), app.run_test(size=size) as pilot:
            screen = await open_build(app, pilot)
            assert screen.submission is not None
            submission_id = screen.submission.id
            approved = screen.submission.review
            won: Job | None = None
            try:
                if pointer:
                    assert await pilot.click("#review-build")
                else:
                    await pilot.press("enter")
                assert await asyncio.to_thread(started.wait, 4)
                await wait_until(pilot, lambda: "Queued" in rendered(app), "refused worker")
                (queued,) = backend.jobs.recent()
                assert (queued.state, queued.revision) == (JobState.QUEUED, 1)
                assert worker_access_refused(queued)
                assert queued.review.digest == approved.digest
                assert refusals == [queued.id]
                assert attempted == [queued]
                assert not run.effects
                assert not backend.store.roots.data.joinpath("bundles").exists()
                check_progress(app, queued)
                original = backend.jobs.inspect_submission(submission_id)
                assert original is not None
                assert original.job_id == queued.id
                assert original.digest == approved.digest
                if worker_wins:
                    won = await asyncio.to_thread(backend.run_worker, queued.id, queued.revision)
                    assert won.state == JobState.SUCCEEDED
            finally:
                finish.set()
            assert await asyncio.to_thread(returned.wait, 4)
            await wait_until(pilot, lambda: "Succeeded" in rendered(app), "original build result")
            assert app.screen is screen
            (finished,) = backend.jobs.recent()
            assert (finished.id, finished.review.digest) == (queued.id, approved.digest)
            assert finished.state == JobState.SUCCEEDED
            if worker_wins:
                assert finished == won
            assert attempted == [queued]
            assert refusals == [queued.id]
            assert backend.jobs.inspect_submission(submission_id) == replace(
                original, disposition="succeeded"
            )

    asyncio.run(exercise())
    assert run.effects == ["build"]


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
    backend = runtime_backend(tmp_path, run)
    scheduled: list[str] = []
    attempted: list[Job] = []

    def run_here(job: Job) -> Job:
        attempted.append(job)
        return backend.run_docker_job_here(job)

    monkeypatch.setattr(bootstrap, "require_foreground_terminal", lambda: None)
    app = LauncherApp(
        backend,
        authenticate=backend.authenticate,
        operations=backend.operations(spawn=lambda key, _: scheduled.append(key)),
        runtimes=backend.runtimes(),
        admit_session_build=backend.admit_session_build,
        run_here=run_here,
    )
    monkeypatch.setattr(app, "suspend", nullcontext)

    async def run_ui() -> None:
        async with app.run_test(size=size) as pilot:
            await select_workspace(pilot, app, Workspace.RUNTIMES)
            await wait_until(pilot, lambda: "Enter Review build…" in rendered(app), "grant")
            assert run.challenges == 0
            assert "Build v2.10.1" not in check_bar(app)
            assert "No build will start" in rendered(app)
            if pointer:
                assert await pilot.click("#review-prepare_build")
            else:
                await pilot.press("enter")
            screen = await wait_for_decision(app, pilot)
            assert run.challenges == 1
            assert not backend.jobs.recent()
            assert not run.effects
            assert screen.submission is not None
            approved = screen.submission

            if pointer:
                assert await pilot.click("#review-build")
            else:
                await pilot.press("enter")
            await wait_until(pilot, lambda: "Succeeded" in rendered(app), "foreground build")
            assert app.screen is screen
            (job,) = backend.jobs.recent()
            (queued,) = attempted
            assert queued.state == JobState.QUEUED
            assert queued.id == job.id
            assert queued.review.digest == approved.review.digest
            receipt = backend.jobs.inspect_submission(approved.id)
            assert receipt is not None
            assert (receipt.job_id, receipt.disposition) == (job.id, "succeeded")
            check_progress(app, job)

    asyncio.run(run_ui())
    assert not scheduled
    assert run.challenges == 1
    assert run.effects == ["build"]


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
