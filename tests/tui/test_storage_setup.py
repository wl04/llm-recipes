import asyncio
from functools import partial
from pathlib import Path
from threading import Event
from typing import Never

import pytest
from textual.app import App
from textual.events import MouseDown, MouseUp
from textual.widgets import Button, Input, OptionList

from llm_recipes import bootstrap
from llm_recipes.application.contracts import (
    DataOrigin,
    StorageLocation,
    StorageRecoveryReport,
    Workspace,
)
from llm_recipes.bootstrap import Launcher, launcher
from llm_recipes.cli import main
from llm_recipes.domain.contracts import Problem, Reason
from llm_recipes.infrastructure.paths import Roots
from llm_recipes.tui.app import LauncherApp
from llm_recipes.tui.navigation.registry import edges
from llm_recipes.tui.storage import StorageApp
from tests.instances.external import External, Hardware
from tests.tui.instances.test_managed import settle
from tests.tui.shell.test_shell import BREAKPOINTS, PRINCIPAL, check_bar, rendered


@pytest.fixture
def host(monkeypatch: pytest.MonkeyPatch) -> External:
    boundary = External()
    monkeypatch.setattr(bootstrap, "launcher", partial(launcher, host=Hardware(), run=boundary))
    return boundary


def _check_storage_preview(ui: App[None], proposed: Path) -> Input:
    field = ui.query_one(Input)
    assert field.value == str(proposed)
    text = check_bar(ui)
    for item in (
        "Data directory",
        "Storage preview",
        "Available",
        "Filesystem",
        "Initialize",
        "Cancel",
    ):
        assert item in text
    return field


@pytest.mark.parametrize("size", PRINCIPAL)
@pytest.mark.parametrize("custom", [False, True], ids=["keyboard-default", "pointer-custom"])
def test_tui_initializes_once_and_opens_profiles_with_selected_storage(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    host: External,
    size: tuple[int, int],
    custom: bool,
) -> None:
    authority = tmp_path / "fixed"
    roots = Roots.resolve()
    selected = tmp_path / "[red] AI" if custom else roots.data
    visits: list[str] = []

    async def inspect(ui: App[None]) -> None:
        async with ui.run_test(size=size) as pilot:
            await ui.workers.wait_for_complete()
            await pilot.pause()
            if isinstance(ui, LauncherApp):
                assert visits, "Expected first-run storage selection before Profiles"
                visits.append("profiles")
                assert ui.tabs.active == Workspace.PROFILES
                assert ui.resources
                assert ui.commands
                assert ui.welcome
                assert isinstance(ui.observations, Launcher)
                assert ui.observations.store.roots.data == selected
                assert ui.observations.offline
                return
            visits.append("setup")
            field = _check_storage_preview(ui, roots.data)
            if custom:
                assert await pilot.click(field)
                assert ui.focused is field
                field.value = str(selected)
                await pilot.press("end")
                await pilot.pause()
                await ui.workers.wait_for_complete()
                await pilot.pause()
                assert "[red] AI" in rendered(ui)
                assert not selected.exists()
                assert await pilot.click("#storage-initialize")
            else:
                await pilot.press("ctrl+s")
            await ui.workers.wait_for_complete()

    monkeypatch.setattr(App, "run", lambda self: asyncio.run(inspect(self)))

    for _ in range(2):
        assert main(["--offline", "tui"], authority=authority) == 0

    assert visits == ["setup", "profiles", "profiles"]
    assert (roots.config / "settings.toml").is_file()
    assert Roots.resolve().data == selected
    assert not host.effects


@pytest.mark.layout
@pytest.mark.parametrize("size", [*PRINCIPAL, *BREAKPOINTS])
def test_storage_shows_preview_and_focuses_path_at_breakpoints(
    tmp_path: Path, host: External, size: tuple[int, int]
) -> None:
    proposed = tmp_path / "[red] AI"
    setup = bootstrap.launcher(None, True, authority=tmp_path / "fixed").storage_setup()
    ui = StorageApp(proposed, setup.preview, setup.initialize)

    async def exercise() -> None:
        async with ui.run_test(size=size) as pilot:
            await settle(pilot)
            field = _check_storage_preview(ui, proposed)
            assert ui.focused is field
            assert field.region.height == 1
            assert field.selected_text == ""
            field.cursor_blink = False
            await pilot.press("end", "shift+left", "shift+left")
            assert field.selected_text == "AI"
            x, y = field.cursor_screen_offset
            caret = ui.screen.get_style_at(x, y)
            selected = ui.screen.get_style_at(x + 1, y)
            typed = ui.screen.get_style_at(x - 1, y)
            assert caret.underline
            assert not selected.underline
            assert selected.bgcolor == typed.color
            assert selected.color == typed.bgcolor
            assert ui.query_one("#storage-initialize").display
            directory = ui.query_one("#storage-directory").region
            preview = ui.query_one("#storage-preview").region
            if size[0] == 80:
                assert directory.bottom + 1 == preview.y
            else:
                assert directory.y == preview.y
                assert directory.right + 3 == preview.x
            assert "Measured at" in rendered(ui)
            await pilot.press("end")
            assert "[red] AI" in rendered(ui)
            ui.save_screenshot("storage-chooser.svg", path=str(tmp_path))
            assert await pilot.click("#storage-more")
            menu = ui.screen.query_one(OptionList)
            menu.highlighted = menu.get_option_index("storage.edit")
            await pilot.press("enter")
            assert ui.focused is field

    asyncio.run(exercise())
    assert not proposed.exists()
    assert not host.effects


@pytest.mark.parametrize("size", PRINCIPAL)
@pytest.mark.layout
def test_tui_keeps_draft_through_help_and_resize_and_exits_without_writes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, host: External, size: tuple[int, int]
) -> None:
    async def inspect(ui: App[None]) -> None:
        assert not isinstance(ui, LauncherApp)
        async with ui.run_test(size=size) as pilot:
            field = ui.query_one(Input)
            await pilot.press("f2")
            field.value = str(tmp_path / "other")
            await pilot.pause()
            await pilot.press("ctrl+p")
            assert ui.screen.id == "help"
            await pilot.press("escape")
            assert ui.focused is field
            await pilot.resize_terminal(79, 23)
            await pilot.press("ctrl+s")
            assert ui.screen.id == "guard"
            await pilot.resize_terminal(*size)
            assert ui.focused is field
            assert field.value == str(tmp_path / "other")
            await pilot.press("ctrl+r")
            assert field.value == str(Roots.resolve().data)
            await pilot.press("ctrl+q")
            assert ui.screen.id == "quit"
            await pilot.press("escape")
            assert await pilot.click("#storage-cancel")

    monkeypatch.setattr(App, "run", lambda self: asyncio.run(inspect(self)))

    assert main(["tui"], authority=tmp_path / "fixed") == 0
    assert not list(tmp_path.iterdir())
    assert not host.effects


def test_help_treats_question_mark_as_text_only_when_the_storage_field_has_focus(
    tmp_path: Path,
) -> None:
    async def exercise() -> None:
        proposed = tmp_path / "default"
        ui = StorageApp(proposed, None, None)
        async with ui.run_test(size=(80, 24)) as pilot:
            field = ui.query_one(Input)
            await pilot.press("f2", "end", "question_mark")
            draft = f"{proposed}?"
            assert ui.focused is field
            assert field.value == draft
            cancel = ui.query_one("#storage-cancel", Button)
            cancel.focus()
            await pilot.pause()

            await pilot.press("question_mark")
            assert ui.screen.id == "help"
            choices = ui.screen.query_one(OptionList)
            choices.highlighted = choices.get_option_index("storage.reset")
            await pilot.press("enter")
            assert ui.screen.id == "help"
            await pilot.press("escape")

            assert cancel.has_focus
            assert field.value == draft

    asyncio.run(exercise())


def test_more_preserves_storage_draft_when_resize_interrupts_a_pointer_press(
    tmp_path: Path,
) -> None:
    async def exercise() -> None:
        proposed = tmp_path / "default"
        draft = tmp_path / "chosen"
        ui = StorageApp(proposed, None, None)
        async with ui.run_test(size=(80, 24)) as pilot:
            await pilot.press("f2")
            field = ui.query_one(Input)
            field.value = str(draft)
            await pilot.press("ctrl+o")
            menu = ui.screen.query_one(OptionList)
            row = menu.get_option_index("storage.reset")
            x, y = menu.region.x + 2, menu.region.y + row

            # Post driver events because Pilot's split helpers bypass Click synthesis.
            ui.post_message(MouseDown(None, x, y, 0, 0, 1, False, False, False))
            await pilot.pause()
            await pilot.resize_terminal(79, 24)
            assert ui.screen.id == "guard"
            await pilot.resize_terminal(80, 24)
            release = MouseUp(None, x, y, 0, 0, 1, False, False, False)
            ui.post_message(release)
            await pilot.pause()

            assert ui.screen.id == "more"
            assert field.value == str(draft)

            # Simulate queued input: the releases are close at the driver, but the
            # synthesized Click events are dispatched more than a chain timeout apart.
            await pilot.pause(ui.CLICK_CHAIN_TIME_THRESHOLD + 0.05)
            ui.post_message(MouseDown(None, x, y, 0, 0, 1, False, False, False))
            fresh_release = MouseUp(None, x, y, 0, 0, 1, False, False, False)
            fresh_release.time = release.time + 0.1
            ui.post_message(fresh_release)
            await pilot.pause()
            assert field.value == str(proposed)

    asyncio.run(exercise())


@pytest.mark.parametrize("size", PRINCIPAL)
def test_initialize_ignores_pointer_release_after_help_covers_storage(
    tmp_path: Path, size: tuple[int, int]
) -> None:
    async def exercise() -> None:
        chosen = tmp_path / "chosen"
        initialized: list[StorageLocation] = []

        def initialize(location: StorageLocation) -> str:
            initialized.append(location)
            return "store"

        location = StorageLocation(chosen, 1 << 30, "test", tmp_path, 1, 1)
        ui = StorageApp(chosen, lambda _: location, initialize)
        async with ui.run_test(size=size) as pilot:
            await pilot.press("f2", "enter")
            await ui.workers.wait_for_complete()
            await pilot.pause()
            button = ui.query_one("#storage-initialize", Button)
            assert button.display
            assert not button.disabled
            x, y = button.region.x + 2, button.region.y

            ui.post_message(MouseDown(None, x, y, 0, 0, 1, False, False, False))
            await pilot.pause()
            await pilot.press("ctrl+p")
            assert ui.screen.id == "help"
            await pilot.press("escape")
            ui.post_message(MouseUp(None, x, y, 0, 0, 1, False, False, False))
            await pilot.pause()
            await ui.workers.wait_for_complete()

            assert not initialized
            assert ui.is_running
            assert ui.query_one(Input).value == str(chosen)

    asyncio.run(exercise())


def test_tui_rechecks_changed_location_before_saving_and_allows_correction(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, host: External
) -> None:
    authority = tmp_path / "fixed"
    data = tmp_path / "other"
    data.mkdir(mode=0o700)
    selected = tmp_path / "corrected"
    opened: list[str] = []

    async def inspect(ui: App[None]) -> None:
        if isinstance(ui, LauncherApp):
            opened.append("profiles")
            return
        async with ui.run_test(size=(80, 24)) as pilot:
            field = ui.query_one(Input)
            for path in ("relative", str(data), str(selected)):
                field.value = path
                await pilot.pause()
                await ui.workers.wait_for_complete()
                if path == str(data):
                    (data / "do-not-touch").touch()
                await pilot.press("ctrl+s")
                await ui.workers.wait_for_complete()
                if path != str(selected):
                    assert not authority.exists()
                    assert not (Roots.resolve().config / "settings.toml").exists()
                    assert field.value == path
                    assert "absolute" in rendered(ui) or "empty" in rendered(ui)

    monkeypatch.setattr(App, "run", lambda self: asyncio.run(inspect(self)))

    assert main(["tui"], authority=authority) == 0
    assert opened == ["profiles"]
    assert Roots.resolve().data == selected
    assert (data / "do-not-touch").is_file()
    assert not host.effects


def test_quit_preserves_the_pending_storage_inspection_when_dismissed() -> None:
    started, release = Event(), Event()

    class Recovery:
        def inspect(self, proposed: Path | None) -> StorageRecoveryReport:
            assert proposed is None
            started.set()
            assert release.wait(5)
            raise Problem(Reason.DENIED, "Cannot inspect the registration")

        def resolve(self, *_: object, **_kwargs: object) -> Never:
            raise AssertionError("Quit must not change storage")

    async def exercise() -> None:
        error = Problem(Reason.DENIED, "Read")
        ui = StorageApp(None, None, None, recovery=Recovery(), blocked=error)
        async with ui.run_test(size=(80, 24)) as pilot:
            try:
                await pilot.press("alt+i")
                assert await asyncio.to_thread(started.wait, 2)

                await pilot.press("ctrl+q", "escape")
            finally:
                release.set()
            await settle(pilot)

            assert "Recheck" in check_bar(ui)
            assert "Cannot inspect the registration" in rendered(ui)
            assert "Initialize" not in rendered(ui)

    asyncio.run(exercise())


@pytest.mark.parametrize("orphan", ["state", "data", "authority"])
@pytest.mark.integration
def test_tui_keeps_recovery_read_only_for_incomplete_store(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, host: External, orphan: str
) -> None:
    roots = Roots.resolve()
    authority = tmp_path / "fixed"
    directory = {"state": roots.state, "data": roots.data, "authority": authority}[orphan]
    directory.mkdir(parents=True, mode=0o700)
    (directory / "foreign").touch()
    seen: list[str] = []

    async def inspect(ui: App[None]) -> None:
        assert isinstance(ui, StorageApp)
        async with ui.run_test(size=(80, 24)) as pilot:
            assert "Inspect storage" in rendered(ui)
            await pilot.press("alt+i")
            await settle(pilot)
            text = rendered(ui)
            assert "Recheck" in text
            assert "Initialize" not in text
            assert "Continue to Profiles" not in text
            await pilot.press("escape")
        seen.append("recovery")

    monkeypatch.setattr(App, "run", lambda self: asyncio.run(inspect(self)))

    assert main(["tui"], authority=authority) == 0
    assert seen == ["recovery"]
    assert not (roots.config / "settings.toml").exists()
    assert not (authority / "registration.json").exists()
    assert not host.effects


@pytest.mark.parametrize("size", PRINCIPAL)
@pytest.mark.parametrize("pointer", [False, True], ids=["keyboard", "pointer"])
def test_tui_saves_the_verified_store_after_settings_publication_fails(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    host: External,
    size: tuple[int, int],
    pointer: bool,
) -> None:
    from llm_recipes.infrastructure.rename import exclusive

    authority = tmp_path / "fixed"
    selected = tmp_path / "selected-storage"
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / ("config-" * 18)))
    settings = Roots.resolve().config / "settings.toml"
    visits: list[str] = []

    def fail(directory: int, name: str, destination: str) -> None:
        monkeypatch.setattr("llm_recipes.infrastructure.database.setup.exclusive", exclusive)
        raise OSError("Cannot publish")

    async def inspect(ui: App[None]) -> None:
        if isinstance(ui, LauncherApp):
            async with ui.run_test(size=size) as pilot:
                await settle(pilot)
                assert ui.tabs.active == Workspace.PROFILES
                assert isinstance(ui.observations, Launcher)
                assert ui.observations.store.roots.data == selected
                visits.append("profiles")
            return
        async with ui.run_test(size=size) as pilot:
            await ui.workers.wait_for_complete()
            ui.query_one(Input).value = str(selected)
            await pilot.pause()
            await ui.workers.wait_for_complete()
            await pilot.press("ctrl+s")
            await settle(pilot)
            assert "Inspect storage" in rendered(ui)
            assert ui.query_one(Input).disabled
            store = launcher(selected, True, authority=authority).store
            before = tuple(path.read_bytes() for path in (store.registration, store.path))
            if pointer:
                assert await pilot.click("#storage-inspect")
            else:
                await pilot.press("alt+i")
            await settle(pilot)
            assert not settings.exists()
            assert "Recheck" in rendered(ui)
            if pointer:
                assert await pilot.click("#storage-review")
            else:
                await pilot.press("ctrl+d")
            await settle(pilot)
            text = rendered(ui)
            assert "Save location" in text
            assert "Setting: settings.toml" in text
            assert "Configuration directory:" in text
            assert not settings.exists()
            if pointer:
                assert await pilot.click("#storage-save-registered")
            else:
                await pilot.press("ctrl+w")
            await settle(pilot)
            assert "Continue to Profiles" in rendered(ui)
            assert not visits
            assert tuple(path.read_bytes() for path in (store.registration, store.path)) == before
            if pointer:
                assert await pilot.click("#storage-continue")
            else:
                await pilot.press("ctrl+n")

    monkeypatch.setattr(App, "run", lambda self: asyncio.run(inspect(self)))
    monkeypatch.setattr("llm_recipes.infrastructure.database.setup.exclusive", fail)

    assert main(["--offline", "tui"], authority=authority) == 0
    assert visits == ["profiles"]
    assert Roots.resolve().data == selected
    assert not host.effects


@pytest.mark.parametrize("size", PRINCIPAL)
def test_tui_uses_only_the_verified_registered_location_for_this_session(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, host: External, size: tuple[int, int]
) -> None:
    authority = tmp_path / "authority"
    store = launcher(tmp_path / "registered", True, authority=authority).store
    store_id = store.initialize()
    before = store.registration.read_bytes(), store.path.read_bytes()
    visits: list[str] = []

    async def inspect(ui: App[None]) -> None:
        async with ui.run_test(size=size) as pilot:
            await settle(pilot)
            if isinstance(ui, LauncherApp):
                assert ui.tabs.active == Workspace.PROFILES
                assert isinstance(ui.observations, Launcher)
                assert ui.observations.data_origin == DataOrigin.SESSION
                visits.append(ui.observations.store.identity())
                return
            await pilot.press("alt+i")
            await settle(pilot)
            assert "Session only" in rendered(ui)
            if size == (80, 24):
                assert await pilot.click("#storage-session")
            else:
                await pilot.press("ctrl+u")
            await ui.workers.wait_for_complete()

    monkeypatch.setattr(App, "run", lambda self: asyncio.run(inspect(self)))

    assert main(["--offline", "tui"], authority=authority) == 0
    assert visits == [store_id]
    assert not store.roots.config.exists()
    assert (store.registration.read_bytes(), store.path.read_bytes()) == before
    assert not host.effects


def test_tui_rechecks_instead_of_opening_profiles_when_override_appears_during_handoff(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, host: External
) -> None:
    authority = tmp_path / "authority"
    store = launcher(tmp_path / "registered", True, authority=authority).store
    store.initialize()
    settings = store.roots.config / "settings.toml"
    override = tmp_path / "elsewhere"
    content = f'data = "{override}"'
    create_launcher = bootstrap.launcher
    entering = False
    visits = []

    def launch(data: Path | None, offline: bool, *, authority: Path | None = None) -> Launcher:
        if entering and not settings.exists():
            settings.parent.mkdir(mode=0o700, parents=True)
            settings.write_text(content)
        return create_launcher(data, offline, authority=authority)

    async def inspect(ui: App[None]) -> None:
        nonlocal entering
        assert isinstance(ui, StorageApp), "A conflicting file must block the session handoff"
        visits.append("inspection")
        async with ui.run_test(size=(80, 24)) as pilot:
            await pilot.press("alt+i")
            await settle(pilot)
            if entering:
                assert "Correct the conflicting data path from settings.toml" in rendered(ui)
                assert "Session only" not in rendered(ui)
                await pilot.press("escape")
            else:
                assert "Session only" in rendered(ui)
                await pilot.press("ctrl+u")
                await ui.workers.wait_for_complete()
                entering = True

    monkeypatch.setattr(App, "run", lambda self: asyncio.run(inspect(self)))
    monkeypatch.setattr(bootstrap, "launcher", launch)

    assert main(["--offline", "tui"], authority=authority) == 0
    assert visits == ["inspection", "inspection"]
    assert settings.read_text() == content
    assert not override.exists()
    assert not host.effects


@pytest.mark.parametrize("size", PRINCIPAL)
def test_tui_leaves_settings_untouched_when_review_is_cancelled_after_resize(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, host: External, size: tuple[int, int]
) -> None:
    authority = tmp_path / "authority"
    store = launcher(tmp_path / ("long-" * 12) / "registered", True, authority=authority).store
    store.initialize()
    before = store.registration.read_bytes(), store.path.read_bytes()

    async def inspect(ui: App[None]) -> None:
        assert isinstance(ui, StorageApp)
        async with ui.run_test(size=size) as pilot:
            await pilot.press("alt+i")
            await settle(pilot)
            await pilot.press("ctrl+d")
            await settle(pilot)
            assert "Save location" in rendered(ui)
            assert ui.focused is not None
            assert ui.focused.id == "storage-back"
            for small in ((79, 24), (80, 23)):
                await pilot.resize_terminal(*small)
                await settle(pilot)
                assert ui.screen.id == "guard"
                await pilot.press("ctrl+w", "ctrl+u", "ctrl+n")
                assert not store.roots.config.exists()
                await pilot.resize_terminal(*size)
                await settle(pilot)
                assert "Save location" in rendered(ui)
                assert ui.focused is not None
                assert ui.focused.id == "storage-back"
            assert await pilot.click("#storage-back")
            assert "Review save" in rendered(ui)
            await pilot.press("escape")

    monkeypatch.setattr(App, "run", lambda self: asyncio.run(inspect(self)))

    assert main(["--offline", "tui"], authority=authority) == 0
    assert not store.roots.config.exists()
    assert (store.registration.read_bytes(), store.path.read_bytes()) == before
    assert not host.effects


@pytest.mark.parametrize("origin", ["argument", "environment", "saved", "malformed"])
def test_tui_refuses_to_bypass_conflicting_configuration_on_startup(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, host: External, origin: str
) -> None:
    authority = tmp_path / "authority"
    store = launcher(tmp_path / "registered", True, authority=authority).store
    store.initialize()
    before = store.registration.read_bytes(), store.path.read_bytes()
    other = tmp_path / "override"
    args = ["--offline", "tui"]
    if origin == "argument":
        args[:0] = ["--data", str(other)]
    elif origin == "environment":
        monkeypatch.setenv("LLM_RECIPES_DATA", str(other))
    else:
        store.roots.config.mkdir(mode=0o700, parents=True)
        settings = store.roots.config / "settings.toml"
        settings.write_text(f'data = "{other}"' if origin == "saved" else "[invalid")

    async def inspect(ui: App[None]) -> None:
        assert isinstance(ui, StorageApp)
        async with ui.run_test(size=(80, 24)) as pilot:
            await pilot.press("alt+i")
            await settle(pilot)
            text = rendered(ui)
            assert "Registered data:" in text
            assert "Recheck" in text
            assert "Session only" not in text
            assert "Review save" not in text
            await pilot.press("ctrl+u", "ctrl+w", "ctrl+n", "escape")

    monkeypatch.setattr(App, "run", lambda self: asyncio.run(inspect(self)))

    assert main(args, authority=authority) == 0
    assert (store.registration.read_bytes(), store.path.read_bytes()) == before
    assert not other.exists()
    assert not host.effects


@pytest.mark.policy
def test_navigation_includes_setup_handoff_and_resize_recovery() -> None:
    assert ("storage", "storage.initialize", "profiles") in edges()
    assert ("storage", "resize", "guard") in edges()
    assert ("guard", "restore", "storage") in edges()
    assert ("help", "help.back", "storage") in edges()
