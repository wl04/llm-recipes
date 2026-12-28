"""Pair instance workspace and launch captures with the Proposal C grids."""

import asyncio
from dataclasses import replace
from pathlib import Path

import pytest
from textual.widgets import OptionList

from llm_recipes.application.contracts import Workspace
from llm_recipes.application.verification import Verifier
from llm_recipes.tui.app import LauncherApp
from scripts.ui_preview import load_screens
from scripts.ui_preview.contract import contract
from scripts.ui_preview.layout import render
from scripts.ui_preview.review import DESIGN
from tests.instances.external import External
from tests.instances.test_lifecycle import prepared, ready, start
from tests.instances.test_verification import API
from tests.tui.instances.test_instance_reviews import finish
from tests.tui.instances.test_managed import activate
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
    api = API(listing=ready(5190, "/v1/models", b""), model="local-api")
    backend = replace(backend, verifier=Verifier(api))
    (tmp_path / ".pi/agent").mkdir(mode=0o700, parents=True)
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
        if key == "W04" and size[0] >= 120:
            expected["panels"] = [
                (x, y, width, size[1] - y - 3) for x, y, width, _ in expected["panels"]
            ]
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
            await pilot.press("ctrl+o")
            overlay = app.screen
            options = overlay.query_one(OptionList)
            title = overlay.query_one(".controls-title")
            assert overlay.focused is options
            assert "Benchmark…" in check_bar(app)
            assert "Back" in check_bar(app)
            (panel,) = contract(render(deck["N00"], *size))["panels"]
            assert (
                title.region.x,
                title.region.y,
                title.region.width,
                options.region.bottom - title.region.y,
            ) == tuple(panel)
            assert options.highlighted_option is not None
            assert options.highlighted_option.id == "instance.benchmark"
            svg = app.export_screenshot()
            (tmp_path / "N00.svg").write_text(svg, encoding="utf-8")
            painted = measure(overlay, painted_runs(svg), palette, mono=mode == "mono")
            assert any("Benchmark…" in span[-1] for span in painted["roles"].get("focus", ()))
            if mode != "mono":
                assert painted["panels"] == [panel]

            await activate(pilot, False, "", "escape", "c")
            capture("L05C", "127.0.0.1:5190/v1", "local-api", "Back")
            assert app.focused is app.screen.query_one("#connect-back")
            await activate(pilot, True, "#connect-pi")
            await activate(pilot, True, "#review-pi")
            await finish(backend, pilot, "clients.pi")
            await activate(pilot, False, "", "escape", "escape", "h")
            capture("L06", "local-api", "fixed local text request", "Back")
            assert app.focused is app.screen.query_one("#review-back")
            await activate(pilot, True, "#review-verify")
            await finish(backend, pilot, "instances.verify")
            capture("L07", "Inference passed", "Text received", "View job")
            await activate(pilot, False, "", "escape", "l")
            capture("L08", "Following", "last 200 lines", "Back")
            assert app.focused is app.screen.query_one("#logs-back")
            await activate(pilot, False, "", "escape", "s")
            capture("L09", "Confirm stop", "Port 5190 stays reserved for Pi", "Back")
            assert app.focused is app.screen.query_one("#review-back")
            await activate(pilot, True, "#review-stop")
            await finish(backend, pilot, "instances.stop")
            capture("L09A", "Local stopped", "Port 5190 stays reserved for Pi", "View job")

    asyncio.run(run())
