import asyncio
from pathlib import Path

from llm_recipes.adapters import radiance
from llm_recipes.application.contracts import Workspace
from llm_recipes.bootstrap import launcher
from tests.instances.external import External, Hardware
from tests.instances.test_runtime import approve
from tests.runtimes.test_workspace import RUNTIMES, workspace
from tests.tui.runtimes.test_versions import versions
from tests.tui.shell.test_shell import rendered


def test_versions_exposes_pinned_capabilities_without_suggesting_latest(tmp_path: Path) -> None:
    run = External()
    backend = launcher(
        None, False, authority=tmp_path / "authority", host=Hardware(tmp_path), run=run
    )
    backend.store.initialize()
    source = tmp_path / "radiance"
    source.mkdir()
    bundle = radiance.stage(RUNTIMES / "radiance", source)
    review = workspace(backend).register(
        source, bundle.sha256, backend.operations(), backend.observe(Workspace.RUNTIMES)
    )
    backend.run_worker(approve(backend, review, "register"), 1)

    async def run_ui() -> None:
        async with versions(backend) as (app, pilot):
            assert "Pinned only" in rendered(app)
            await pilot.press("v", "enter")
            text = rendered(app)
            assert "v2.10.1" in text
            assert "gfx1201" in text
            assert "Qwen4-35B-A3B" in text
            assert "text only" in text
            assert "no draft" in text
            assert "Verify image…" not in text

    asyncio.run(run_ui())
    assert not run.effects
