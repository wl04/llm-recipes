import asyncio
import subprocess
import sys
from pathlib import Path

import pytest

from llm_recipes.application.contracts import Workspace
from llm_recipes.bootstrap import launcher
from llm_recipes.cli import main
from llm_recipes.domain.contracts import Review, Step
from llm_recipes.tui.app import LauncherApp
from llm_recipes.tui.navigation.registry import ACTIONS, edges
from tests.tui.shell.test_shell import rendered


def test_tui_opens_offline_workspace_with_admitted_job(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    authority = tmp_path / "fixed"
    backend = launcher(None, True, authority=authority)
    review = Review(backend.store.initialize(), "build", "one", (Step("build", "one"),))
    receipt = backend.jobs.admit(review, "submit")
    seen: list[str] = []

    async def inspect(ui: LauncherApp) -> None:
        async with ui.run_test(size=(80, 24)) as pilot:
            await ui.workers.wait_for_complete()
            assert ui.tabs.active == Workspace.PROFILES
            await pilot.press("alt+5")
            await ui.workers.wait_for_complete()
            await pilot.pause()
            assert "queued" in rendered(ui)
            assert ui.table.selected
            seen.append(ui.table.selected.key)

    monkeypatch.setattr(LauncherApp, "run", lambda self: asyncio.run(inspect(self)))

    assert main(["--offline", "tui"], authority=authority) == 0
    assert seen == [receipt.job_id]


def test_generate_detects_stale_navigation_without_rewriting_it(tmp_path: Path) -> None:
    script = Path(__file__).resolve().parents[2] / "scripts/generate_ui_graph.py"
    command = [sys.executable, str(script), "--output", str(tmp_path)]
    subprocess.run(command, cwd=tmp_path, timeout=10, check=True)
    actions = (tmp_path / "actions.md").read_text()
    graph = tmp_path / "navigation.md"
    text = graph.read_text()
    assert all(item.id in actions for item in ACTIONS)
    for source, action, destination in edges():
        assert f"| {source} | {action} | {destination} |" in text
    graph.write_text("stale")

    result = subprocess.run([*command, "--check"], cwd=tmp_path, timeout=10, check=False)

    assert result.returncode == 1
    assert graph.read_text() == "stale"
