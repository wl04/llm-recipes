"""Pair the mounted Edit journey with the Proposal C profile frames."""

import asyncio
import json
from functools import partial
from pathlib import Path

import pytest
from textual.widgets import Input

from llm_recipes.bootstrap import Launcher
from llm_recipes.tui.app import LauncherApp
from scripts.ui_preview import SIZES, load_screens
from scripts.ui_preview.contract import contract
from scripts.ui_preview.layout import render
from scripts.ui_preview.review import DESIGN, TEMPLATES
from tests.instances.external import External
from tests.instances.test_prepare import selected
from tests.tui.instances.test_managed import settle
from tests.tui.profiles.test_editor import ui
from tests.tui.reviews.test_proposal_c import painted_runs, reference_palette
from tests.tui.reviews.visual import compare, measure
from tests.tui.reviews.visual_report import MODES, REVISION, image
from tests.tui.shell.test_shell import check_bar, screen_text
from tests.tui.waits import wait_for_profile

P02_WIDE_PANELS = {
    (120, 30): [(4, 5, 54, 22), (61, 5, 55, 22)],
    (160, 45): [(8, 6, 70, 36), (81, 6, 71, 36)],
}


def mounted_editor(backend: Launcher, monkeypatch: pytest.MonkeyPatch, mode: str) -> LauncherApp:
    mono = mode == "mono"
    if mono:
        monkeypatch.setenv("NO_COLOR", "1")
    else:
        monkeypatch.delenv("NO_COLOR", raising=False)
    app = ui(backend)
    app.theme = "textual-light" if mode == "light" else "textual-dark"
    return app


def capture_frame(
    app: LauncherApp, tmp_path: Path, mode: str, key: str, focus: str, *facts: str
) -> str:
    size = app.screen.size
    mono = mode == "mono"
    assert app.no_color == mono
    deck = load_screens(DESIGN / "screens.toml")
    css = (TEMPLATES / "terminal.css").read_text(encoding="utf-8")
    palette = reference_palette("light" if mode == "light" else "dark")
    proposal = render(deck[key], *size)
    svg = app.export_screenshot()
    (tmp_path / f"{key}.svg").write_text(svg, encoding="utf-8")
    (tmp_path / f"{key}.html").write_text(
        f'<!doctype html><meta charset="utf-8"><title>{key} · {mode}</title><style>{css}'
        "main {display:grid; grid-template-columns:1fr 1fr; gap:1em}"
        "section {container-type:inline-size} pre {line-height:1.204; padding:0}"
        "img {width:100%}</style>"
        f"<main><section><h2>Proposal C · {REVISION[:8]}</h2>"
        f'<pre class="{mode}" style="font-size:{100 / (size[0] * 0.6021)}cqw">'
        f"{proposal.html}</pre></section><section><h2>Mounted {key} · {mode}</h2>"
        f'<img alt="{key}" src="data:image/svg+xml;base64,{image(svg)}"></section></main>',
        encoding="utf-8",
    )
    expected = contract(proposal)
    observed = measure(app.screen, painted_runs(svg), palette, mono=mono)
    gaps = compare(expected, observed, mono=mono)
    comparison = {
        "reference": REVISION,
        "mode": mode,
        "expected": expected,
        "observed": observed,
        "gaps": gaps,
    }
    (tmp_path / f"{key}.json").write_text(json.dumps(comparison, indent=2), encoding="utf-8")
    if key in ("P02", "P08", "P09") and not mono:
        if key == "P02" and size.width >= 120:
            assert observed["panels"] == P02_WIDE_PANELS[size]
        else:
            assert "panels" not in gaps
        assert "badge" not in gaps
    if key == "P01":
        for selector in ("#review-back", "#review-use_runtime"):
            button = app.screen.query_one(selector)
            assert button.region.y == size[1] - 1
            assert app.screen.get_widget_at(*button.region.offset)[0] is button
    text = screen_text(svg) if key in ("P01", "P11") else check_bar(app, snapshot=svg)
    text = " ".join(text.split())
    missing = [fact for fact in facts if fact not in text]
    assert not missing, (key, missing, text)
    cues = observed["roles"].get("focus", [])
    assert any(focus in label for _, _, _, label in cues), (key, focus, cues)
    return text


@pytest.mark.layout
@pytest.mark.parametrize("size", SIZES.items())
@pytest.mark.parametrize("mode", MODES)
def test_editor_frames_show_targets_and_focus_when_editing_a_saved_profile(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, size: tuple[int, int], mode: str
) -> None:
    backend, profile = selected(tmp_path, External())
    app = mounted_editor(backend, monkeypatch, mode)
    capture = partial(capture_frame, app, tmp_path, mode)

    async def exercise() -> None:
        async with app.run_test(size=size) as pilot:
            await wait_for_profile(pilot, app, profile.id, profile.revision)
            capture("W01", "Local", "Saved profiles", "u Edit")
            await pilot.press("u")
            await settle(pilot)
            editor = app.screen
            name = editor.query_one("#profile-name", Input)
            assert app.focused is name

            await pilot.press("f2")
            await settle(pilot)
            capture("P00", "model.gguf", "Choose primary model", "Enter Use model", "Esc Back")
            await pilot.press("escape")
            assert app.screen is editor
            assert app.focused is name

            await pilot.press("f3")
            await settle(pilot)
            capture("P01", "Strata", "v0.2.33", "Registered", "Enter Use this runtime", "Esc Back")
            await pilot.press("escape")
            assert app.screen is editor
            assert app.focused is name

            assert await pilot.click("#profile-more")
            assert await pilot.click(name)
            await pilot.press("end")
            await settle(pilot)
            capture(
                "P02",
                "Local",
                "Strata settings",
                "model.gguf",
                "v0.2.33",
                "local-api",
                "5190",
                "Enter Save profile",
                "Esc Back",
            )
            await pilot.press("x", "escape")
            assert app.focused is app.screen.query_one("#discard-back")
            capture(
                "X11",
                "Keep editing",
                "Discard edits to Local?",
                "The unsaved profile settings will be lost.",
                "The saved profile stays unchanged.",
                "Esc Keep editing",
                "Discard edits",
            )
            assert await pilot.click("#discard-back")
            assert app.screen is editor
            assert app.focused is name
            assert name.value == "Localx"

    asyncio.run(exercise())
