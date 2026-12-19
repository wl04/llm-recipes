import asyncio
import sqlite3
from contextlib import closing
from dataclasses import replace
from pathlib import Path

import pytest
from textual.pilot import Pilot
from textual.widgets import OptionList

from llm_recipes import bootstrap
from llm_recipes.application.contracts import GPU, DataOrigin, Workspace
from llm_recipes.application.verification import Verifier
from llm_recipes.domain.contracts import Problem, Reason
from llm_recipes.tui.app import LauncherApp
from llm_recipes.tui.diagnostics.view import Diagnostics
from tests.instances.external import External, Hardware
from tests.instances.test_cli import call
from tests.instances.test_lifecycle import prepared, start
from tests.instances.test_prepare import selected
from tests.instances.test_verification import API
from tests.tui.instances.test_managed import settle
from tests.tui.navigation import select_workspace
from tests.tui.profiles.test_editor import ui
from tests.tui.shell.test_shell import PRINCIPAL, check_bar, rendered


class Unavailable(Hardware):
    def gpus(self) -> tuple[GPU, ...]:
        raise Problem(Reason.DENIED, "GPU inspection denied")

    def check_port(self, port: int) -> str:
        assert port == 5190
        raise Problem(Reason.CONFLICT, "Port occupied", remedy="Review port")


async def inspect_selected(app: LauncherApp, pilot: Pilot[None]) -> str:
    selection = app.table.selected
    assert selection is not None
    await pilot.press("ctrl+o")
    menu = app.screen.query_one(OptionList)
    menu.highlighted = menu.get_option_index("shell.diagnostics")
    await pilot.press("enter")
    await settle(pilot)
    assert isinstance(app.screen, Diagnostics)
    check_bar(app)
    text = str(app.screen.body.content)
    await pilot.press("escape")
    await settle(pilot)
    assert app.focused is app.table
    assert app.table.selected == selection
    return text


@pytest.mark.parametrize("size", PRINCIPAL)
def test_store_diagnostics_agrees_with_cli_without_modifying_legacy_storage(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, size: tuple[int, int]
) -> None:
    run = External()
    backend = bootstrap.launcher(None, True, authority=tmp_path / "fixed", run=run)
    backend.store.initialize()
    with closing(sqlite3.connect(backend.store.path, autocommit=True)) as db:
        db.execute("PRAGMA user_version=2")
    monkeypatch.setattr(bootstrap, "launcher", lambda *args, **kwargs: backend)
    stored = (backend.store.path, backend.store.registration)
    before = tuple(path.read_bytes() for path in stored)
    app = LauncherApp(backend)

    (finding,) = call(tmp_path, "doctor", "--store")["findings"]

    assert finding["reason"] == "unsupported"
    assert finding["storage"] == {
        "status": "legacy-schema",
        "schema": 2,
        "min_schema": 3,
        "max_schema": 3,
    }

    async def exercise() -> None:
        async with app.run_test(size=size) as pilot:
            await settle(pilot)
            assert not app.table.selected
            await pilot.press("ctrl+o")
            menu = app.screen.query_one(OptionList)
            item_index = menu.get_option_index("shell.diagnostics")
            menu.highlighted = item_index
            if size == (80, 24):
                assert await pilot.click(menu, offset=(2, item_index))
            else:
                await pilot.press("enter")
            await settle(pilot)
            assert isinstance(app.screen, Diagnostics)
            assert "fresh store" in rendered(app)
            assert "Observed: Launcher schema 2" in rendered(app)
            assert "Expected: Launcher schema 3 to 3" in rendered(app)
            assert "not migrated or deleted" in rendered(app)
            assert "Initialize" not in rendered(app)
            await pilot.press("r")
            await settle(pilot)
            assert "Observed: Launcher schema 2" in rendered(app)

    asyncio.run(exercise())

    assert not run.effects
    assert tuple(path.read_bytes() for path in stored) == before


@pytest.mark.parametrize("size", PRINCIPAL)
def test_store_diagnostics_shows_read_only_path_evidence_when_data_differs(
    tmp_path: Path, size: tuple[int, int]
) -> None:
    authority = tmp_path / "fixed"
    registered, effective = tmp_path / "registered", tmp_path / "other"
    store = bootstrap.launcher(registered, True, authority=authority).store
    store.initialize()
    store.path.unlink()
    registration = store.registration.read_bytes()
    run = External()
    app = LauncherApp(bootstrap.launcher(effective, True, authority=authority, run=run))

    async def exercise() -> None:
        async with app.run_test(size=size) as pilot:
            await settle(pilot)
            await pilot.press("ctrl+o")
            menu = app.screen.query_one(OptionList)
            index = menu.get_option_index("shell.diagnostics")
            menu.highlighted = index
            if size == (80, 24):
                assert await pilot.click(menu, offset=(2, index))
            else:
                await pilot.press("enter")
            await settle(pilot)
            assert isinstance(app.screen, Diagnostics)
            text = rendered(app)
            assert "Registered data:" in text
            assert "Effective data (--data):" in text
            content = str(app.screen.body.content)
            assert str(registered) in content
            assert str(effective) in content
            assert "Restore the registered location" in content
            assert "Schema not verified" in content
            assert "Retry inspection" in text
            assert "Initialize" not in text
            await pilot.press("r", "escape")
            await settle(pilot)
            assert not isinstance(app.screen, Diagnostics)

    asyncio.run(exercise())

    assert not run.effects
    assert not store.path.exists()
    assert not effective.exists()
    assert store.registration.read_bytes() == registration


def test_store_diagnostics_shows_session_origin_when_paths_match(tmp_path: Path) -> None:
    run = External()
    backend = bootstrap.launcher(
        tmp_path / "registered", True, authority=tmp_path / "fixed", run=run
    )
    backend.store.initialize()
    app = LauncherApp(replace(backend, data_origin=DataOrigin.SESSION))

    async def exercise() -> None:
        async with app.run_test(size=(80, 24)) as pilot:
            await settle(pilot)
            await pilot.press("ctrl+o")
            menu = app.screen.query_one(OptionList)
            menu.highlighted = menu.get_option_index("shell.diagnostics")
            await pilot.press("enter")
            await settle(pilot)
            text = rendered(app)
            assert "Registration: registered" in text
            assert "Effective data (this session):" in text
            await pilot.press("escape")

    asyncio.run(exercise())

    assert not run.effects


@pytest.mark.integration
def test_doctor_reports_missing_profile_instead_of_skipping_unknown_identifier(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    run = External()
    backend, _ = selected(tmp_path, run)
    monkeypatch.setattr(bootstrap, "launcher", lambda *args, **kwargs: backend)

    report = call(tmp_path, "doctor", "--profile", "missing-profile")

    (finding,) = [row for row in report["findings"] if row["subject"] == "profile"]
    assert finding["reason"] == "missing"
    assert finding["severity"] == "error"
    assert not run.effects


def test_doctor_explains_profile_drift_and_access_failures_in_cli_and_help(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    run = External()
    backend, profile = selected(tmp_path, run)
    backend = replace(backend, host=Unavailable(tmp_path))
    monkeypatch.setattr(bootstrap, "launcher", lambda *args, **kwargs: backend)
    model = tmp_path / "model.gguf"
    contents = model.read_bytes()
    model.write_bytes(contents[:-1] + bytes([contents[-1] ^ 1]))
    app = ui(backend)

    report = call(tmp_path, "doctor", "--profile", profile.id)

    findings = {item["subject"]: item for item in report["findings"]}
    assert findings["gpu:selected"]["reason"] == "denied"
    assert findings["model"]["reason"] == "changed"
    assert findings["installation"]["reason"] == "missing"
    assert findings["port"]["reason"] == "conflict"

    async def exercise() -> None:
        async with app.run_test(size=(80, 24)) as pilot:
            await settle(pilot)
            text = await inspect_selected(app, pilot)
            assert f"Scope: profile {profile.id}" in text
            for name in ("gpu:selected", "model", "installation", "port"):
                assert f"{name} / error / {findings[name]['reason']}" in text
            assert "Remedy: Review port" in text

    asyncio.run(exercise())
    assert not run.effects
    assert backend.profiles().get(profile.id) == profile


def test_diagnostics_checks_selected_instance_without_inference_or_repair(tmp_path: Path) -> None:
    run = External()
    backend, profile = prepared(tmp_path, run)
    identity = start(backend, profile)
    api = API(listing=b'{"data":[{"id":"untrusted-response"}]}')
    app = ui(replace(backend, verifier=Verifier(api)))
    before = run.effects.copy()

    async def exercise() -> None:
        async with app.run_test(size=(120, 30)) as pilot:
            await settle(pilot)
            await select_workspace(pilot, app, Workspace.INSTANCES)
            await settle(pilot)
            text = await inspect_selected(app, pilot)
            assert f"Scope: instance {identity.key}" in text
            assert "mount:/model/model.gguf / info" in text
            assert "served_id / error / changed" in text
            assert "Expected: local-api" in text
            assert "untrusted-response" not in text

    asyncio.run(exercise())
    assert api.requests
    assert all(not body for _, _, body in api.requests)
    assert run.effects == before
