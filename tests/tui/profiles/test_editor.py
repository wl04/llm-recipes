import asyncio
from dataclasses import replace
from pathlib import Path
from threading import Event

import pytest
from textual.containers import VerticalScroll
from textual.pilot import Pilot
from textual.widgets import Input, Static

from llm_recipes.application.catalog import Kind
from llm_recipes.application.contracts import GPU, Row, Snapshot, Workspace
from llm_recipes.application.profiles import Draft, Profile, Profiles
from llm_recipes.application.profiles.workspace import ProfileWorkspace
from llm_recipes.bootstrap import Launcher, launcher
from llm_recipes.tui.app import LauncherApp
from llm_recipes.tui.workspaces.runtimes.build import RuntimeBuild
from tests.instances.external import DEVICE, External, Hardware
from tests.instances.test_prepare import selected
from tests.tui.instances.test_managed import settle
from tests.tui.navigation import activate_action
from tests.tui.shell.test_shell import PRINCIPAL, check_bar, click_action, rendered
from tests.tui.waits import wait_for_profile, wait_until


def ui(backend: Launcher) -> LauncherApp:
    return LauncherApp(
        backend,
        operations=backend.operations(spawn=lambda *_: None),
        profiles=backend.editor(),
        runtimes=backend.runtimes(),
        instances=backend.instances(),
    )


async def highlight_runtime(pilot: Pilot[None], release: str = "") -> None:
    picker = pilot.app.screen
    assert isinstance(picker, RuntimeBuild)
    picker.choices.highlighted = next(
        i
        for i, item in enumerate(picker.matches)
        if item.registered and (not release or item.id == release)
    )
    await settle(pilot)
    assert "use_runtime" in picker.context.actions


async def select(pilot: Pilot[None], key: str) -> None:
    await pilot.press(key)
    await settle(pilot)
    if isinstance(pilot.app.screen, RuntimeBuild):
        await highlight_runtime(pilot)
    else:
        assert pilot.app.screen.id == "picker"
    await pilot.press("enter")
    await settle(pilot)
    assert pilot.app.screen.id == "editor"


def test_quit_warns_about_portable_path_and_back_preserves_the_draft(tmp_path: Path) -> None:
    backend = launcher(
        None, True, authority=tmp_path / "fixed", host=Hardware(tmp_path), run=External()
    )
    backend.store.initialize()
    app = ui(backend)

    async def exercise() -> None:
        async with app.run_test(size=(80, 24)) as pilot:
            await settle(pilot)
            await pilot.press("down", "down", "down", "enter")
            await settle(pilot)
            assert app.screen.id == "portable"
            field = app.screen.query_one(Input)
            field.value = str(tmp_path / "draft.json")

            await pilot.resize_terminal(79, 24)
            await pilot.press("ctrl+q")
            await settle(pilot)

            assert "The portable profile path will be lost." in check_bar(app)
            await pilot.press("escape")
            await pilot.resize_terminal(80, 24)
            await settle(pilot)
            assert app.focused is field
            assert field.value == str(tmp_path / "draft.json")

    asyncio.run(exercise())


def test_quit_lists_the_runtime_draft_alongside_the_parent_profile_edits(tmp_path: Path) -> None:
    run = External()
    backend = launcher(None, True, authority=tmp_path / "fixed", host=Hardware(tmp_path), run=run)
    backend.store.initialize()
    app = ui(backend)

    async def exercise() -> None:
        async with app.run_test(size=(80, 24)) as pilot:
            await settle(pilot)
            await pilot.press("n")
            await settle(pilot)
            await pilot.press("a", "ctrl+t")
            await settle(pilot)
            field = app.screen.query_one("#bundle-path", Input)
            field.value = "private-draft-path"
            await pilot.resize_terminal(60, 20)

            await pilot.press("ctrl+q")
            await settle(pilot)

            screen = check_bar(app)
            assert "Unsaved profile settings" in screen
            assert "Unsaved bundle edits" in screen
            assert field.value not in screen
            await pilot.press("escape")
            await pilot.resize_terminal(80, 24)
            assert app.focused is field
            assert field.value == "private-draft-path"

    asyncio.run(exercise())
    assert not run.effects


@pytest.mark.parametrize("size", PRINCIPAL)
def test_quit_warns_about_profile_edits_and_restores_the_field_on_back(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    size: tuple[int, int],
) -> None:
    run = External()
    backend = launcher(None, True, authority=tmp_path / "fixed", host=Hardware(tmp_path), run=run)
    backend.store.initialize()
    observe = Launcher.observe
    source = "/lab/models/large/variants/atlas/desk/quantized/gguf/Atlas Desk.gguf"

    def observe_with_detached_job(
        launcher: Launcher, scope: Workspace, subject: str = ""
    ) -> Snapshot:
        snapshot = observe(launcher, scope, subject)
        if scope != Workspace.JOBS:
            return snapshot
        job = Row("job-814", "2", "models.import", "running", source)
        return replace(snapshot, rows=(job,))

    monkeypatch.setattr(Launcher, "observe", observe_with_detached_job)
    app = ui(backend)

    async def exercise() -> None:
        async with app.run_test(size=size) as pilot:
            await settle(pilot)
            await pilot.press("n")
            await settle(pilot)
            field = app.screen.query_one("#profile-name", Input)
            field.focus()
            await pilot.press("d", "e", "s", "k", "left")
            for compact in (False, True):
                if compact:
                    await pilot.resize_terminal(79, 24)
                await pilot.press("ctrl+q")
                await settle(pilot)

                text = check_bar(app)
                assert "Unsaved profile settings" in text
                assert "This new profile will not be saved." in text
                assert "Quit will not cancel work" in text
                assert "running" in text
                assert "Detached jobs continue" not in text
                assert "Import" in text
                assert "/lab/models" in text
                assert "Desk.gguf" in text, text
                assert "job-814" in text
                assert "Quit and discard" in text
                assert ("Esc Back" if compact else "Esc Stay") in text
                assert app.focused is app.screen.query_one("#quit-back")
                name = "X10Q" if compact else "X13"
                app.save_screenshot(f"{name}.svg", path=str(tmp_path))
                if compact:
                    assert "Back keeps your edits." in text
                await pilot.press("escape")
                if compact:
                    await pilot.resize_terminal(*size)
                await settle(pilot)
                assert app.focused is field
                assert field.value == "desk"
                assert field.cursor_position == 3

    asyncio.run(exercise())
    assert not run.effects


@pytest.mark.parametrize("size", PRINCIPAL)
def test_dirty_back_preserves_the_exact_draft_until_explicit_discard(
    tmp_path: Path, size: tuple[int, int]
) -> None:
    run = External()
    backend = launcher(None, True, authority=tmp_path / "fixed", host=Hardware(tmp_path), run=run)
    backend.store.initialize()
    app = ui(backend)

    async def exercise() -> None:
        async with app.run_test(size=size) as pilot:
            await settle(pilot)
            await pilot.press("n")
            await settle(pilot)
            editor = app.screen
            field = editor.query_one("#profile-name", Input)
            field.focus()
            await pilot.press("d", "e", "s", "k", "left")

            await pilot.press("escape")

            assert app.screen is not editor
            assert "This new profile will not be saved." in " ".join(rendered(app).split())
            assert app.focused is app.screen.query_one("#discard-back")
            decision = app.screen
            await pilot.resize_terminal(79, 24)
            await pilot.press("enter")
            assert app.screen.id == "guard"
            await pilot.resize_terminal(*size)
            assert app.screen is decision
            assert app.focused is decision.query_one("#discard-back")
            await pilot.press("enter")
            assert app.screen is editor
            assert app.focused is field
            assert field.value == "desk"
            assert field.cursor_position == 3

            await pilot.press("escape")
            assert await click_action(pilot, "#discard-confirm")
            assert app.screen.id == "_default"
            assert not backend.observe(Workspace.PROFILES).rows
            assert not backend.jobs.recent()

    asyncio.run(exercise())
    assert not run.effects


@pytest.mark.parametrize("pointer", [False, True])
@pytest.mark.parametrize("size", PRINCIPAL)
@pytest.mark.parametrize(
    ("index", "destination"),
    [(0, "editor"), (1, "import_gguf"), (2, "review"), (3, "portable")],
)
def test_first_use_opens_the_chosen_route_without_execution_on_empty_store(
    tmp_path: Path, pointer: bool, size: tuple[int, int], index: int, destination: str
) -> None:
    run = External()
    backend = launcher(None, True, authority=tmp_path / "fixed", host=Hardware(tmp_path), run=run)
    backend.store.initialize()
    app = ui(backend)

    async def exercise() -> None:
        async with app.run_test(size=size) as pilot:
            await settle(pilot)
            screen, _, footer = check_bar(app).rstrip().rpartition("\n")
            assert "Enter Create a profile" in footer
            for choice in (
                "Build a runtime",
                "Import a model",
                "Create a profile",
                "Import a profile",
            ):
                assert screen.count(choice) == 1
            assert "Use a packaged release without a model" in screen
            assert "Empty library" in screen

            if pointer:
                await pilot.click("#first-use", offset=(3, index * 2))
            else:
                await pilot.press(*(["down"] * index), "enter")
            await settle(pilot)

            assert app.screen.id == destination
            if destination == "review":
                assert app.focused is app.screen.query_one("#build-releases")
                assert not backend.jobs.recent()
                await pilot.press("escape")
                assert app.tabs.active == Workspace.RUNTIMES
                if pointer:
                    assert await pilot.click("#profiles")
                else:
                    await pilot.press("left", "left")
            else:
                await pilot.press("escape")
            await settle(pilot)
            assert app.tabs.active == Workspace.PROFILES
            assert app.focused is app.query_one("#first-use")

    asyncio.run(exercise())
    assert not run.effects


def test_first_use_displays_hardware_only_on_confirmed_empty_store(tmp_path: Path) -> None:
    run = External()
    backend = launcher(None, True, authority=tmp_path / "fixed", host=Hardware(tmp_path), run=run)
    backend.store.initialize()
    app = ui(backend)

    async def exercise() -> None:
        async with app.run_test(size=(80, 24)) as pilot:
            await settle(pilot)
            screen = rendered(app)
            assert "Create a profile" in screen
            assert "gfx1201" in screen
            assert "free" in screen
            check_bar(app)
            assert await pilot.click("#first-use", offset=(3, 0))
            await settle(pilot)
            assert app.screen.id == "editor"
            await pilot.press("escape")
            await settle(pilot)
            assert app.tabs.active == Workspace.PROFILES
            assert len(app.screen_stack) == 1
            backend.store.registration.rename(tmp_path / "unavailable")
            await pilot.press("r")
            await settle(pilot)
            assert "gfx1201" not in rendered(app)
            assert not app.screen.query_one("#shell-new").display
            assert "Build a runtime" not in rendered(app)
            assert "Empty library" not in rendered(app)

    asyncio.run(exercise())
    assert not run.effects
    assert not backend.store.registration.exists()


def test_first_use_keeps_setup_choices_after_last_profile_is_removed(tmp_path: Path) -> None:
    run = External()
    backend, original = selected(tmp_path, run)
    backend.profiles().remove(original.id, original.revision)
    app = ui(backend)

    async def exercise() -> None:
        async with app.run_test(size=(80, 24)) as pilot:
            await settle(pilot)
            screen = check_bar(app)
            assert "No saved profiles" in screen
            assert "Build a runtime" in screen
            assert "Import a model" in screen
            assert "Create a profile" in screen

            await pilot.press("down", "r")
            await settle(pilot)
            await pilot.resize_terminal(120, 30)
            await settle(pilot)
            await pilot.press("enter")
            await settle(pilot)
            assert app.screen.id == "import_gguf"
            await pilot.press("escape")
            await settle(pilot)
            assert app.focused is app.first_use
            assert app.first_use.highlighted_option is not None
            assert app.first_use.highlighted_option.id == "shell.import_gguf"
            await pilot.press("alt+i")
            await settle(pilot)
            assert app.screen.id == "import_gguf"
            await pilot.press("escape")
            await settle(pilot)
            assert not run.effects

    asyncio.run(exercise())


def test_model_selection_refuses_changed_variant_on_picker_return(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    backend, _ = selected(tmp_path, External())
    app = ui(backend)
    choices = ProfileWorkspace.choices

    def changed(workspace: ProfileWorkspace, role: str) -> tuple[Row, ...]:
        rows = choices(workspace, role)
        if role == "model":
            return (replace(rows[0], revision="changed"),)
        return rows

    async def exercise() -> None:
        async with app.run_test(size=(80, 24)) as pilot:
            await settle(pilot)
            await pilot.press("n")
            await settle(pilot)
            await pilot.press("f2")
            await settle(pilot)
            monkeypatch.setattr(ProfileWorkspace, "choices", changed)

            await pilot.press("enter")
            await settle(pilot)

            assert "Model changed" in rendered(app)
            assert "model.gguf" not in rendered(app)
            await pilot.press("escape")
            await settle(pilot)
            assert app.focused is app.table

    asyncio.run(exercise())


@pytest.mark.parametrize("size", PRINCIPAL)
def test_editor_saves_with_enter_after_explicit_model_and_runtime_choices(
    tmp_path: Path, size: tuple[int, int]
) -> None:
    run = External()
    backend, original = selected(tmp_path, run)
    backend.profiles().remove(original.id, original.revision)
    jobs = backend.jobs.recent()
    app = ui(backend)

    async def exercise() -> None:
        async with app.run_test(size=size) as pilot:
            await settle(pilot)
            await pilot.press("n")
            await settle(pilot)
            await pilot.press(*"desk")
            text = rendered(app)
            assert "Enter Choose model" in text
            assert "More settings" in text
            assert "API ID" not in text
            assert "CPU vision" not in text
            assert not app.screen.query_one("#editor-save").display

            await pilot.press("enter")
            await settle(pilot)
            assert "Enter Use model" in rendered(app)
            await pilot.press("enter")
            await settle(pilot)
            assert "Enter Choose runtime" in rendered(app)
            await select(pilot, "enter")
            text = check_bar(app)
            assert "Enter Save profile" in text
            assert "Estimated VRAM" in text
            assert not backend.profiles().catalog.list(Kind.PROFILE)

            await pilot.press("enter")
            await settle(pilot)
            (record,) = backend.profiles().catalog.list(Kind.PROFILE)
            saved = backend.profiles().get(record.id)
            assert saved.draft.name == "desk"
            assert saved.draft.model == original.draft.model
            assert saved.draft.release == original.draft.release
            assert saved.draft.device == DEVICE.claim
            assert not saved.draft.settings

    asyncio.run(exercise())
    assert backend.jobs.recent() == jobs
    assert not run.effects


@pytest.mark.layout
def test_new_profile_fills_the_workspace_with_expanded_fields_on_resize(tmp_path: Path) -> None:
    run = External()
    backend, original = selected(tmp_path, run)
    backend.profiles().remove(original.id, original.revision)
    app = ui(backend)

    async def exercise() -> None:
        async with app.run_test(size=(216, 56)) as pilot:
            await settle(pilot)
            await pilot.press("n")
            await settle(pilot)
            await pilot.press(*"desk")
            await select(pilot, "f2")
            await select(pilot, "f3")
            editor = app.screen
            identity = editor.query_one("#draft-identity")
            effective = editor.query_one("#draft-effective")
            assert identity.region.bottom == effective.region.bottom == 53

            assert await pilot.click("#profile-more")
            served = editor.query_one("#profile-served", Input)
            assert await pilot.click(served)
            await pilot.press("end", "left")
            fields = [
                editor.query_one(f"#profile-{key}")
                for key in ("name", "model", "release", "device", "served", "port")
            ]
            context = editor.query_one("#profile-context")
            vision = editor.query_one("#profile-vision")
            mtp = editor.query_one("#profile-mtp")
            evidence = editor.query_one(VerticalScroll)

            for width, height in ((160, 45), (160, 24), (120, 29), (120, 30), (80, 24), (216, 56)):
                await pilot.resize_terminal(width, height)
                await settle(pilot)

                assert app.focused is served
                assert served.cursor_position == 8
                assert effective.region.bottom == height - 3
                if width >= 120:
                    assert identity.region.y == effective.region.y
                    assert identity.region.bottom == effective.region.bottom
                    assert identity.region.right + 3 == effective.region.x
                else:
                    assert identity.region.bottom + 1 == effective.region.y

                for field in (*fields, context, vision, mtp):
                    assert editor.get_widget_at(*field.region.offset)[0] is field
                step = 2 if height >= 30 else 1
                assert [field.region.y for field in fields] == [
                    fields[0].region.y + index * step for index in range(6)
                ]
                name_offset = fields[0].region.y - identity.region.y
                assert context.region.y - effective.region.y == name_offset
                assert mtp.region.y - vision.region.y == step

                text = rendered(app)
                assert "desk" in text
                assert "model.gguf" in text
                assert "v0.2.33" in text
                assert "5190" in text
                assert evidence.region.height > 0
                assert evidence.region.bottom == effective.region.bottom
                if width >= 120:
                    assert "Estimated VRAM" in text
                if height >= 45:
                    assert "Effective settings:" in text

    asyncio.run(exercise())
    assert not run.effects


def test_editor_opens_import_and_keeps_name_when_no_models_are_registered(tmp_path: Path) -> None:
    run = External()
    backend = launcher(None, True, authority=tmp_path / "fixed", host=Hardware(tmp_path), run=run)
    backend.store.initialize()
    app = ui(backend)

    async def exercise() -> None:
        async with app.run_test(size=(80, 24)) as pilot:
            await settle(pilot)
            await pilot.press("n")
            await settle(pilot)
            await pilot.press(*"desk")
            assert "Enter Import model" in rendered(app)

            await pilot.press("enter")
            await settle(pilot)
            assert app.screen.id == "import_gguf"
            await pilot.press("escape")
            await settle(pilot)
            field = app.screen.query_one("#profile-name", Input)
            assert field.has_focus
            assert field.value == "desk"

    asyncio.run(exercise())
    assert not backend.jobs.recent()
    assert not run.effects


@pytest.mark.parametrize("size", PRINCIPAL)
@pytest.mark.parametrize("pointer", [True, False])
@pytest.mark.parametrize("release_first", [True, False])
def test_new_profile_selects_resources_in_either_order_and_saves_without_execution(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    release_first: bool,
    pointer: bool,
    size: tuple[int, int],
) -> None:
    run = External()
    backend, original = selected(tmp_path, run)
    backend.profiles().remove(original.id, original.revision)
    jobs = backend.jobs.recent()
    app = ui(backend)
    started, release = Event(), Event()
    observe = Launcher.observe

    def delay_after_save(launcher: Launcher, scope: Workspace, subject: str = "") -> Snapshot:
        snapshot = observe(launcher, scope, subject)
        if scope == Workspace.PROFILES and snapshot.rows:
            started.set()
            assert release.wait(timeout=5)
        return snapshot

    monkeypatch.setattr(Launcher, "observe", delay_after_save)

    async def exercise() -> None:
        async with app.run_test(size=size) as pilot:
            await settle(pilot)
            await pilot.press("n")
            await settle(pilot)
            check_bar(app)
            app.screen.query_one("#profile-name", Input).value = "A profile"
            await settle(pilot, wait_for_idle=True)
            order = ("f3", "f2") if release_first else ("f2", "f3")
            for key in order:
                if pointer:
                    action = {"f2": "model", "f3": "release"}[key]
                    assert await pilot.click(f"#profile-{action}")
                    await settle(pilot)
                    if key == "f3":
                        picker = app.screen
                        assert isinstance(picker, RuntimeBuild)
                        index = next(
                            i
                            for i, item in enumerate(picker.matches)
                            if item.id == original.draft.release
                        )
                        assert await pilot.click("#build-releases", offset=(3, index))
                        await settle(pilot)
                        assert await pilot.click("#review-use_runtime")
                    else:
                        assert await pilot.click("#picker-choose")
                    await settle(pilot)
                else:
                    await select(pilot, key)
            body = app.screen.query_one("#profile-estimate", Static)
            assert "GPU" in str(body.content)
            assert "8192" in str(body.content)
            context = app.screen.query_one("#profile-context", Input)
            assert await pilot.click("#profile-more")
            assert await pilot.click(context)
            context.value = "2048"
            await wait_until(pilot, lambda: "context 2048" in str(body.content), "updated estimate")
            await pilot.press("alt+t")
            assert "Overrides · context: 2048" in rendered(app)
            await pilot.resize_terminal(79, 23)
            assert app.screen.id == "guard"
            await pilot.resize_terminal(*size)
            await settle(pilot)
            assert context.value == "2048"
            try:
                if pointer:
                    assert await pilot.click("#editor-save")
                else:
                    await pilot.press("ctrl+s")
                assert await asyncio.to_thread(started.wait, 2)
            finally:
                release.set()
            await settle(pilot)
            (record,) = backend.profiles().catalog.list(Kind.PROFILE)
            await wait_for_profile(pilot, app, record.id, record.revision)
            assert app.table.selected
            assert app.table.selected.label == "A profile"
            await wait_until(pilot, lambda: "Enter Prepare A profile" in rendered(app), "Prepare")
            assert "Get started" not in rendered(app)
            assert "Saved profiles" in rendered(app)
            assert app.focused is app.table

            saved = backend.profiles().get(record.id)
            assert saved.draft.model == original.draft.model
            assert saved.draft.release == original.draft.release
            assert saved.draft.device == DEVICE.claim
            assert dict(saved.effective)["context"] == 2048

    asyncio.run(exercise())
    assert backend.jobs.recent() == jobs
    assert not run.effects


def test_quit_blocks_exit_when_resize_covers_a_pending_profile_save(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    backend, profile = selected(tmp_path, External())
    app = ui(backend)
    started, release = Event(), Event()
    edit = Profiles.edit

    def delayed_edit(
        service: Profiles, key: str, revision: int, draft: Draft, *, expected_hardware: GPU | None
    ) -> Profile:
        started.set()
        assert release.wait(10)
        return edit(service, key, revision, draft, expected_hardware=expected_hardware)

    monkeypatch.setattr(Profiles, "edit", delayed_edit)

    async def exercise() -> None:
        async with app.run_test(size=(80, 24)) as pilot:
            await settle(pilot)
            await pilot.press("u")
            await settle(pilot)
            app.screen.query_one("#profile-name", Input).value = "Renamed"
            await pilot.pause()
            await wait_until(pilot, lambda: "Eligible:" in rendered(app), "save enabled")
            try:
                await pilot.press("ctrl+s")
                assert await asyncio.to_thread(started.wait, 2), rendered(app)

                await pilot.resize_terminal(79, 24)
                await pilot.press("ctrl+q")

                assert "profile save" in rendered(app)
                assert profile.draft.name in rendered(app)
                assert "Quit unavailable" in rendered(app)
                assert "stays unchanged" not in rendered(app)
                assert not app.screen.query_one("#quit-confirm").display
            finally:
                release.set()
            await settle(pilot)
            assert not app.screen.query_one("#quit-confirm").display
            await pilot.press("escape")
            await pilot.resize_terminal(80, 24)
            await settle(pilot)
            assert backend.profiles().get(profile.id).draft.name == "Renamed"

    asyncio.run(exercise())


def test_quit_identifies_saved_profile_when_draft_name_changes(tmp_path: Path) -> None:
    backend, profile = selected(tmp_path, External())
    app = ui(backend)

    async def exercise() -> None:
        async with app.run_test(size=(80, 24)) as pilot:
            await settle(pilot)
            await pilot.press("u")
            await settle(pilot)
            app.screen.query_one("#profile-name", Input).value = "Renamed draft"

            await pilot.press("ctrl+q")
            await settle(pilot)

            text = " ".join(check_bar(app).split())
            assert f"{profile.draft.name} · Unsaved profile settings" in text
            assert "The saved profile stays unchanged." in text
            assert "Quit and discard" in text

    asyncio.run(exercise())


@pytest.mark.parametrize(
    ("field", "invalid", "hint"),
    [("served", "bad id", "API ID must"), ("port", "65536", "port between 1 and 65535")],
)
def test_save_identifies_invalid_field_without_losing_edits(
    tmp_path: Path, field: str, invalid: str, hint: str
) -> None:
    backend, original = selected(tmp_path, External())
    jobs = backend.jobs.recent()
    app = ui(backend)

    async def exercise() -> None:
        async with app.run_test(size=(80, 24)) as pilot:
            await settle(pilot)
            await pilot.press("u")
            await settle(pilot)
            name = app.screen.query_one("#profile-name", Input)
            name.value = "Desk"
            control = app.screen.query_one(f"#profile-{field}", Input)
            valid = control.value
            control.value = invalid
            await settle(pilot)

            await pilot.press("ctrl+s")
            await settle(pilot)

            assert hint in rendered(app)
            assert app.focused is control
            assert "Edit profile · revision 1 / Local" in rendered(app)
            assert backend.profiles().get(original.id) == original
            assert name.value == "Desk"
            control.value = valid
            await settle(pilot)
            await pilot.press("ctrl+s", "ctrl+s")
            await wait_for_profile(pilot, app, original.id, original.revision + 1)

    asyncio.run(exercise())
    saved = backend.profiles().get(original.id)
    assert saved.revision == original.revision + 1
    assert saved.draft.name == "Desk"
    assert backend.jobs.recent() == jobs


def test_rename_keeps_saved_revision_visible_when_name_is_long(tmp_path: Path) -> None:
    backend, profile = selected(tmp_path, External())
    saved_name = "Original " + "a" * 90 + " desk"
    backend.profiles().edit(profile.id, 1, replace(profile.draft, name=saved_name))
    app = ui(backend)

    async def exercise() -> None:
        async with app.run_test(size=(80, 24)) as pilot:
            await settle(pilot)
            await pilot.press("u")
            await settle(pilot)
            app.screen.query_one("#profile-name", Input).value = "Renamed"
            await pilot.pause()
            await settle(pilot)

            text = rendered(app)
            assert "revision 2" in text
            assert "Original" in text
            assert "Renamed" in text
            assert saved_name in str(app.screen.query_one("#profile-estimate", Static).content)

    asyncio.run(exercise())


@pytest.mark.parametrize("dirty", [False, True])
def test_back_keeps_pending_model_choice_when_catalog_read_is_interrupted(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, dirty: bool
) -> None:
    backend, _ = selected(tmp_path, External())
    app = ui(backend)
    started, release = Event(), Event()
    choices = ProfileWorkspace.choices

    def delayed(workspace: ProfileWorkspace, role: str) -> tuple[Row, ...]:
        if role == "model":
            started.set()
            assert release.wait(timeout=10)
        return choices(workspace, role)

    async def exercise() -> None:
        async with app.run_test(size=(80, 24)) as pilot:
            await settle(pilot)
            await pilot.press("n")
            await settle(pilot)
            if dirty:
                await pilot.press("x")
            await pilot.press("f2")
            await settle(pilot)
            monkeypatch.setattr(ProfileWorkspace, "choices", delayed)
            try:
                await pilot.press("enter")
                assert await asyncio.to_thread(started.wait, 2)
                await pilot.press("escape")
                assert "Keep editing" in rendered(app)
                await pilot.press("escape")
            finally:
                release.set()

            await settle(pilot)
            assert "F2 Model model.gguf" in " ".join(rendered(app).split())
            assert app.screen.query_one("#profile-name", Input).value == ("x" if dirty else "")

    asyncio.run(exercise())


@pytest.mark.parametrize("key", ["f2", "f3", "f4", "alt+i", "ctrl+t", "resize", "invalid"])
def test_editor_restores_selection_and_scroll_after_cancel(tmp_path: Path, key: str) -> None:
    backend, profile = selected(tmp_path, External())
    app = ui(backend)

    async def exercise() -> None:
        async with app.run_test(size=(80, 24)) as pilot:
            await settle(pilot)
            await pilot.press("u")
            await settle(pilot)
            name = app.screen.query_one("#profile-name", Input)
            name.value = "Unsaved profile"
            if key == "invalid":
                app.screen.query_one("#profile-served", Input).value = "bad id"
            offset = 1 if key == "invalid" else 3
            await settle(pilot)
            name.focus()
            await pilot.press("end", "shift+left")
            selection = name.selection
            evidence = app.screen.query_one(VerticalScroll)
            evidence.scroll_to(y=offset, animate=False)
            await pilot.pause()
            assert evidence.scroll_y == offset

            if key == "resize":
                await pilot.resize_terminal(79, 23)
                await pilot.resize_terminal(80, 24)
            else:
                await pilot.press("f3" if key == "invalid" else key)
                await settle(pilot)
                assert app.screen.id != "editor"
                await pilot.press("escape")
            await settle(pilot)

            assert app.focused is name
            assert name.value == "Unsaved profile"
            assert name.selection == selection
            assert evidence.scroll_y == offset

    asyncio.run(exercise())
    assert backend.profiles().get(profile.id) == profile


def test_release_cancel_reports_changed_profile_and_restores_input(tmp_path: Path) -> None:
    backend, profile = selected(tmp_path, External())
    app = ui(backend)

    async def exercise() -> None:
        async with app.run_test(size=(80, 24)) as pilot:
            await settle(pilot)
            await pilot.press("u")
            await settle(pilot)
            name = app.screen.query_one("#profile-name", Input)
            name.value = "Unsaved profile"
            await pilot.press("end", "shift+left")
            selection = name.selection
            await pilot.press("f3")
            await settle(pilot)
            backend.profiles().edit(profile.id, 1, replace(profile.draft, name="Another editor"))

            await pilot.press("escape")
            await settle(pilot)

            assert "revision changed" in rendered(app)
            assert app.focused is name
            assert name.selection == selection
            assert name.value == "Unsaved profile"

    asyncio.run(exercise())


def test_editor_keeps_unsaved_input_when_another_client_updates_profile(tmp_path: Path) -> None:
    backend, profile = selected(tmp_path, External())
    app = ui(backend)

    async def exercise() -> None:
        async with app.run_test() as pilot:
            await settle(pilot)
            await pilot.press("u")
            await settle(pilot)
            name = app.screen.query_one("#profile-name", Input)
            name.value = "My edit"
            await pilot.pause()
            await settle(pilot)
            backend.profiles().edit(profile.id, 1, replace(profile.draft, name="Other editor"))
            await pilot.press("ctrl+s")
            await settle(pilot)
            assert "revision changed" in rendered(app)
            assert name.value == "My edit"
            await pilot.press("escape")
            assert "Discard" in rendered(app)
            assert await pilot.click("#discard-confirm")
            await settle(pilot)
            assert app.table.selected
            assert app.table.selected.label == "Other editor"

    asyncio.run(exercise())
    assert backend.profiles().get(profile.id).revision == 2


@pytest.mark.parametrize("size", PRINCIPAL)
def test_reset_options_keeps_overrides_until_confirmed(
    size: tuple[int, int], tmp_path: Path
) -> None:
    backend, profile = selected(tmp_path, External())
    overrides = (("context", 4096),)
    backend.profiles().edit(profile.id, 1, replace(profile.draft, settings=overrides))
    app = ui(backend)

    async def exercise() -> None:
        async with app.run_test(size=size) as pilot:
            await settle(pilot)
            await pilot.press("u")
            await settle(pilot)
            context = app.screen.query_one("#profile-context", Input)

            await activate_action(pilot, app, "editor.reset")
            await settle(pilot)

            assert "Clear overrides" in rendered(app)
            assert context.value == "4096"

            await activate_action(pilot, app, "editor.reset")
            await settle(pilot)

            assert context.value == ""
            assert backend.profiles().get(profile.id).draft.settings == overrides

    asyncio.run(exercise())


def test_comparison_preserves_overrides_and_requires_explicit_variant_selection(
    tmp_path: Path,
) -> None:
    backend, profile = selected(tmp_path, External())
    app = ui(backend)

    async def exercise() -> None:
        async with app.run_test(size=(80, 24)) as pilot:
            await settle(pilot)
            await pilot.press("u")
            await settle(pilot)
            context = app.screen.query_one("#profile-context", Input)
            context.value = "4096"
            await settle(pilot)
            await pilot.press("f6")
            await settle(pilot)
            assert context.value == "4096"
            evidence = app.screen.query_one("#profile-estimate", Static)
            assert "Keep context: 4096" in str(evidence.content)
            await activate_action(pilot, app, "editor.rank")
            await settle(pilot)
            assert app.screen.id == "picker"
            assert "peak staging" in rendered(app)
            await pilot.press("escape")
            await settle(pilot)
            assert context.value == "4096"
            await pilot.press("ctrl+s")
            await settle(pilot)

    asyncio.run(exercise())
    saved = backend.profiles().get(profile.id)
    assert saved.draft.model == profile.draft.model
    assert dict(saved.effective)["context"] == 4096
