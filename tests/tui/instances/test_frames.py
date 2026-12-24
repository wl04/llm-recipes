"""Pair instance workspace and launch captures with the Proposal C grids."""

import asyncio
from pathlib import Path

import pytest

from llm_recipes.application.contracts import Workspace
from llm_recipes.tui.app import LauncherApp
from scripts.ui_preview import load_screens
from scripts.ui_preview.contract import contract
from scripts.ui_preview.layout import render
from scripts.ui_preview.review import DESIGN
from tests.instances.external import External
from tests.instances.test_lifecycle import prepared, start
from tests.tui.navigation import select_workspace
from tests.tui.reviews.test_proposal_c import painted_runs, reference_palette
from tests.tui.reviews.visual import measure
from tests.tui.shell.test_shell import PRINCIPAL, check_bar


@pytest.mark.layout
@pytest.mark.parametrize("size", [*PRINCIPAL, (160, 45)])
@pytest.mark.parametrize("mode", ["dark", "light", "mono"])
def test_instance_frames_preserve_visible_actions_and_panel_geometry_at_reference_sizes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, size: tuple[int, int], mode: str
) -> None:
    if mode == "mono":
        monkeypatch.setenv("NO_COLOR", "1")
    else:
        monkeypatch.delenv("NO_COLOR", raising=False)
    deck = load_screens(DESIGN / "screens.toml")
    palette = reference_palette("light" if mode == "light" else "dark")
    backend, profile = prepared(tmp_path, External())
    app = LauncherApp(
        backend,
        operations=backend.operations(spawn=lambda *_: None),
        instances=backend.instances(),
        performance=backend.performance(),
    )
    app.theme = "textual-light" if mode == "light" else "textual-dark"

    def capture(key: str, *labels: str) -> None:
        screen = check_bar(app)
        for label in labels:
            assert label in screen
        svg = app.export_screenshot()
        (tmp_path / f"{key}.svg").write_text(svg, encoding="utf-8")
        if mode == "mono":
            assert app.no_color
            return
        actual = measure(app.screen, painted_runs(svg), palette, mono=False)
        expected = contract(render(deck[key], *size))
        assert len(actual["panels"]) == len(expected["panels"])
        for mounted, reference in zip(actual["panels"], expected["panels"], strict=True):
            assert all(abs(a - b) <= 1 for a, b in zip(mounted, reference, strict=True)), (
                key,
                actual["panels"],
                expected["panels"],
            )

    async def run() -> None:
        async with app.run_test(size=size) as pilot:
            await select_workspace(pilot, app, Workspace.INSTANCES)
            capture("W04E", "Manage endpoints", "reserved port")
            start(backend, profile)
            await pilot.press("r")
            await app.workers.wait_for_complete()
            await pilot.pause()
            await select_workspace(pilot, app, Workspace.INSTANCES)
            capture("W04", "Logs", "Details", "Stop", "local-api")
            await pilot.press("i")
            capture("L05", "Verify inference", "Logs", "Stop", "Back", "More", "local-api")

    asyncio.run(run())
