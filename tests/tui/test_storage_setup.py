import asyncio
from functools import partial
from pathlib import Path

import pytest
from textual.app import App
from textual.widgets import Input

from llm_recipes import bootstrap
from llm_recipes.application.contracts import Workspace
from llm_recipes.bootstrap import Launcher, launcher
from llm_recipes.cli import main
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
    for item in ("Welcome to llm-recipes", "Available space", "Filesystem", "Initialize"):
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
                assert await pilot.click("#storage-edit")
                assert ui.focused is field
                field.value = str(selected)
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
@pytest.mark.parametrize("size", BREAKPOINTS)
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
            assert "[red] AI" in rendered(ui)
            assert ui.query_one("#storage-initialize").display
            assert await pilot.click("#storage-edit")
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

    def inspect(ui: App[None]) -> None:
        assert isinstance(ui, LauncherApp)
        assert ui.resources is None
        assert ui.commands is None
        seen.append("recovery")

    monkeypatch.setattr(App, "run", inspect)

    assert main(["tui"], authority=authority) == 0
    assert seen == ["recovery"]
    assert not (roots.config / "settings.toml").exists()
    assert not (authority / "registration.json").exists()
    assert not host.effects


def test_tui_offers_recovery_instead_of_reinitializing_after_settings_failure(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, host: External
) -> None:
    authority = tmp_path / "fixed"

    def fail(directory: int, name: str, destination: str) -> None:
        raise OSError("Cannot publish")

    async def inspect(ui: App[None]) -> None:
        assert not isinstance(ui, LauncherApp)
        async with ui.run_test(size=(80, 24)) as pilot:
            await ui.workers.wait_for_complete()
            await pilot.press("ctrl+s")
            await ui.workers.wait_for_complete()
            await pilot.press("ctrl+r", "ctrl+s")
            text = rendered(ui)
            assert "same path" in text
            assert "Edit the path" not in text
            assert ui.query_one(Input).disabled
            await pilot.press("escape")

    monkeypatch.setattr(App, "run", lambda self: asyncio.run(inspect(self)))
    monkeypatch.setattr("llm_recipes.infrastructure.database.setup.exclusive", fail)

    assert main(["tui"], authority=authority) == 0
    assert (authority / "registration.json").exists()
    assert not host.effects


@pytest.mark.policy
def test_navigation_includes_setup_handoff_and_resize_recovery() -> None:
    assert ("storage", "storage.initialize", "profiles") in edges()
    assert ("storage", "resize", "guard") in edges()
    assert ("guard", "restore", "storage") in edges()
    assert ("help", "help.back", "storage") in edges()
