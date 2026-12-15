import asyncio
from contextlib import nullcontext
from dataclasses import replace
from pathlib import Path

import pytest

from llm_recipes.application.contracts import Workspace
from llm_recipes.application.runtimes.workspace import Comparison, Family, Release, RuntimeWorkspace
from llm_recipes.domain.contracts import Problem, Reason
from tests.instances.external import External
from tests.instances.test_prepare import selected
from tests.runtimes.test_workspace import release_row, workspace
from tests.tui.runtimes.test_versions import versions
from tests.tui.shell.test_shell import rendered


@pytest.mark.parametrize("size", [(80, 24), (120, 30)])
def test_authenticate_retries_only_selected_comparison_after_success(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, size: tuple[int, int]
) -> None:
    run = External()
    backend, profile = selected(tmp_path, run)
    jobs = backend.observe(Workspace.JOBS).rows
    release = release_row(workspace(backend))
    compare = RuntimeWorkspace.compare
    attempts: list[Release] = []
    challenges = 0

    def inspect(service: RuntimeWorkspace, proposal: Release) -> tuple[Comparison, ...]:
        attempts.append(proposal)
        if challenges < 3:
            raise Problem(Reason.INTERACTIVE, "Access required")
        return compare(service, proposal)

    def authenticate() -> None:
        nonlocal challenges
        challenges += 1
        if challenges == 1:
            raise KeyboardInterrupt

    monkeypatch.setattr(RuntimeWorkspace, "compare", inspect)

    async def run_ui() -> None:
        async with versions(backend, size) as (app, pilot):
            monkeypatch.setattr(app, "suspend", nullcontext)
            app.reads.authenticate = authenticate
            await pilot.press("v", "enter", "c")
            await app.workers.wait_for_complete()
            await pilot.pause()
            assert "Cannot compare" in rendered(app)
            assert "A: Authenticate and inspect" in rendered(app)
            assert challenges == 0
            focus = app.focused

            await pilot.press("a")
            assert "Authentication cancelled" in rendered(app)
            assert app.focused is focus
            assert attempts == [release]

            await pilot.press("a")
            await app.workers.wait_for_complete()
            await pilot.pause()
            assert challenges == 2
            assert attempts == [release, release]
            assert await pilot.click("#versions-more")
            assert "Authenticate and inspect" in rendered(app)
            await pilot.press("end", "up", "enter")
            await app.workers.wait_for_complete()
            await pilot.pause()

            assert app.screen.id == "versions"
            assert "If switched" in rendered(app)
            assert "Authenticate and inspect" not in rendered(app)
            assert "Selected: 0" in rendered(app)
            await pilot.press("a")
            assert challenges == 3
            assert attempts == [release] * 3

    asyncio.run(run_ui())
    assert backend.profiles().get(profile.id) == profile
    assert backend.observe(Workspace.JOBS).rows == jobs
    assert not run.effects


def test_authenticate_drops_blocked_comparison_on_refresh_picker_and_back(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    backend, _ = selected(tmp_path, External())
    family = workspace(backend).family(backend.observe(Workspace.RUNTIMES).rows[0].key)
    (release,) = family.releases
    other = replace(release, id="other", runtime=replace(release.runtime, bundle="f" * 64))
    attempts: list[Release] = []

    def read_family(_service: RuntimeWorkspace, key: str) -> Family:
        assert key == family.id
        return replace(family, releases=(release, other))

    def inspect(_service: RuntimeWorkspace, proposal: Release) -> tuple[Comparison, ...]:
        attempts.append(proposal)
        raise Problem(Reason.INTERACTIVE, "Access required")

    def authenticate() -> None:
        pytest.fail("No challenge without a current comparison and explicit consent")

    monkeypatch.setattr(RuntimeWorkspace, "family", read_family)
    monkeypatch.setattr(RuntimeWorkspace, "compare", inspect)

    async def run_ui() -> None:
        async with versions(backend) as (app, pilot):
            monkeypatch.setattr(app, "suspend", nullcontext)
            app.reads.authenticate = authenticate
            await pilot.press("v", "enter", "c", "r", "a")
            assert "Cannot compare" not in rendered(app)
            await pilot.press("c", "v", "down", "enter", "a")
            assert other.runtime.bundle in rendered(app)
            assert "Cannot compare" not in rendered(app)
            await pilot.press("c", "escape", "a")
            assert len(app.screen_stack) == 1
            assert attempts == [release, release, other]

    asyncio.run(run_ui())
