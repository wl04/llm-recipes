import asyncio
import subprocess
import sys
from pathlib import Path
from threading import Barrier

import pytest

from llm_recipes.application.contracts import JobState, Request, Workspace
from llm_recipes.bootstrap import launcher
from llm_recipes.cli import main
from llm_recipes.domain.contracts import Review, Step
from llm_recipes.infrastructure.detached import Detached
from llm_recipes.tui.app import LauncherApp
from llm_recipes.tui.navigation.registry import ACTIONS, edges
from llm_recipes.tui.workspaces.jobs.detail import JobDetail
from tests.models.fixtures import gguf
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


def test_resume_runs_one_effect_when_cli_tui_and_delayed_worker_compete(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    authority = tmp_path / "fixed"
    backend = launcher(None, True, authority=authority)
    backend.store.initialize()
    source = tmp_path / "test.gguf"
    source.write_bytes(gguf("tiny"))
    review = backend.operations().preview(
        Request("models.add", str(source)), backend.observe(Workspace.MODELS)
    )
    receipt = backend.jobs.admit(review, "one")
    gate = Barrier(3, timeout=8)
    outcomes: list[JobState] = []

    def worker(key: str, revision: int) -> None:
        gate.wait()
        outcomes.append(backend.run_worker(key, revision).state)

    monkeypatch.setattr(type(backend), "_worker_command", lambda _: ("isolated",))
    monkeypatch.setattr(Detached, "__call__", lambda _, key, rev: worker(key, rev))

    async def recover(ui: LauncherApp) -> None:
        async with ui.run_test(size=(80, 24)) as pilot:
            await ui.workers.wait_for_complete()
            await pilot.press("alt+5")
            await ui.workers.wait_for_complete()
            await pilot.press("enter")
            await ui.workers.wait_for_complete()
            assert isinstance(ui.screen, JobDetail)
            args = ["--offline", "--json", "jobs", "resume", receipt.job_id]
            delayed = asyncio.to_thread(worker, receipt.job_id, 1)
            cli = asyncio.to_thread(main, args, authority=authority)
            _, status, _ = await asyncio.gather(delayed, cli, pilot.press("u"))
            await ui.workers.wait_for_complete()
            assert status == 0

    monkeypatch.setattr(LauncherApp, "run", lambda self: asyncio.run(recover(self)))

    assert main(["--offline", "tui"], authority=authority) == 0

    assert len(outcomes) == 3
    assert set(outcomes) <= {JobState.RUNNING, JobState.SUCCEEDED}
    (job,) = backend.jobs.recent()
    assert job.id == receipt.job_id
    assert job.state == JobState.SUCCEEDED
    with backend.store.read() as db:
        assert db.execute("SELECT count(intent) FROM steps").fetchone()[0] == 1
        assert db.execute("SELECT count(*) FROM resources WHERE kind='model'").fetchone()[0] == 1


def test_generate_detects_stale_navigation_without_rewriting_it(tmp_path: Path) -> None:
    script = Path(__file__).resolve().parents[2] / "scripts/generate_ui_graph.py"
    command = [sys.executable, str(script), "--output", str(tmp_path)]
    subprocess.run(command, cwd=tmp_path, timeout=10, check=True)
    actions = (tmp_path / "actions.md").read_text()
    graph = tmp_path / "navigation.md"
    text = graph.read_text()
    assert all(item.id in actions for item in ACTIONS)
    assert any(
        line.startswith("    v_jobs -->|") and line.endswith("| v_job")
        for line in text.splitlines()
    )
    assert not any(
        line.startswith("    v_shell -->|") and line.endswith("| v_job")
        for line in text.splitlines()
    )
    for source, action, destination in edges():
        assert f"| {source} | {action} | {destination} |" in text
    graph.write_text("stale")

    result = subprocess.run([*command, "--check"], cwd=tmp_path, timeout=10, check=False)

    assert result.returncode == 1
    assert graph.read_text() == "stale"
