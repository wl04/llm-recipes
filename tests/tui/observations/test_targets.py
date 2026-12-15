import asyncio
from dataclasses import replace
from pathlib import Path

import pytest
from textual.pilot import Pilot
from textual.widgets import OptionList

from llm_recipes import bootstrap
from llm_recipes.application.contracts import GPU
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
from tests.tui.profiles.test_editor import ui
from tests.tui.shell.test_shell import check_bar


class Unavailable(Hardware):
    def gpus(self) -> tuple[GPU, ...]:
        raise Problem(Reason.DENIED, "GPU inspection denied")

    def check_port(self, port: int) -> str:
        assert port == 5190
        raise Problem(Reason.CONFLICT, "Port occupied", remedy="Review port")


async def inspect_selected(app: LauncherApp, pilot: Pilot[None]) -> str:
    selection = app.table.selected
    assert selection is not None
    await pilot.press("ctrl+p")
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
            await pilot.press("alt+4")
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
