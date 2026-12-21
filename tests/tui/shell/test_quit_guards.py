"""Mounted X10Q draft protection and X14 session-worker refusal."""

import asyncio
from dataclasses import replace
from pathlib import Path

import pytest
from rich.style import Style
from textual.widgets import Input

from llm_recipes.application.contracts import JobState, Workspace
from llm_recipes.tui.app import LauncherApp
from llm_recipes.tui.components.bar import ActionBar
from tests.tui.instances.test_managed import settle
from tests.tui.jobs.test_detail import Jobs
from tests.tui.models.test_import_gguf import setup_import
from tests.tui.navigation import select_workspace
from tests.tui.reviews.test_proposal_c import caption_cell, reference_palette, visible_evidence
from tests.tui.shell.test_shell import BREAKPOINTS, PRINCIPAL, check_bar

pytestmark = [pytest.mark.layout, pytest.mark.parametrize("mode", ["dark", "light", "mono"])]


@pytest.fixture(autouse=True)
def guard_colors(monkeypatch: pytest.MonkeyPatch, mode: str) -> None:
    if mode == "mono":
        monkeypatch.setenv("NO_COLOR", "1")
    else:
        monkeypatch.delenv("NO_COLOR", raising=False)


def check_bar_colors(style: Style, mode: str) -> None:
    assert not style.reverse
    if mode != "mono":
        palette = reference_palette(mode)
        assert style.color
        assert style.color.get_truecolor().hex == palette["text"]
        assert style.bgcolor
        assert style.bgcolor.get_truecolor().hex == palette["bar"]


def check_guard(app: LauncherApp, svg: str, mode: str, warning: str, guidance: str) -> str:
    text = check_bar(app, snapshot=svg)
    screen = app.screen
    back = screen.query_one("#quit-back")
    assert app.focused is back
    focus = screen.get_style_at(*caption_cell(svg, "Esc Back", back.region))
    assert focus.bold
    assert not focus.underline
    compact = app.size.width < 80 or app.size.height < 24
    body = screen.query_one(".quit-description" if compact else "#quit-effects")
    heading = screen.get_style_at(*caption_cell(svg, warning, body.region))
    assert heading.bold
    x, y = caption_cell(svg, guidance, screen.region)
    assert y == back.region.y - 1
    assert app.no_color == (mode == "mono")
    if mode == "mono":
        assert focus.reverse
    else:
        assert not focus.reverse
        palette = reference_palette(mode)
        assert focus.bgcolor
        assert focus.bgcolor.get_truecolor().hex == palette["focus"]
        assert focus.color
        assert focus.color.get_truecolor().hex == palette["on-focus"]
        assert heading.color
        assert heading.color.get_truecolor().hex == palette["text" if compact else "warn"]
        ink = screen.get_style_at(x, y).color
        assert ink
        # Terminal color conversion can round the guidance ink by one RGB step.
        expected = tuple(bytes.fromhex(palette["warn"][1:]))
        assert tuple(ink.get_truecolor()) == pytest.approx(expected, abs=1)
    return text


def test_quit_protects_the_import_draft_when_the_resize_guard_covers_it(
    tmp_path: Path, mode: str
) -> None:
    backend, app = setup_import(tmp_path)
    app.theme = "textual-light" if mode == "light" else "textual-dark"

    async def exercise() -> None:
        async with app.run_test(size=PRINCIPAL[0]) as pilot:
            await select_workspace(pilot, app, Workspace.MODELS)
            await pilot.press("alt+i")
            field = app.screen.query_one(Input)
            field.value = "/lab/Atlas.gguf"
            for size in PRINCIPAL:
                await pilot.resize_terminal(*size)
                guarded_size = (79, 24) if size == (80, 24) else (120, 23)
                await pilot.resize_terminal(*guarded_size)
                await pilot.press("ctrl+q")
                await settle(pilot)

                assert app.screen.id == "compact-quit"
                svg = app.export_screenshot()
                (tmp_path / f"X10Q-{app.size.width}x{app.size.height}-{mode}.svg").write_text(
                    svg, encoding="utf-8"
                )
                text = check_guard(app, svg, mode, "Edits will be lost", "Back keeps your edits.")
                assert "The model import draft will be lost." in text
                assert "No unfinished jobs." in text
                assert "Running services are not stopped." in text
                discard = app.screen.query_one("#quit-confirm")
                cell = caption_cell(svg, "Quit and discard", discard.region)
                label = app.screen.get_style_at(*cell)
                assert not label.bold
                check_bar_colors(label, mode)
                assert await pilot.click("#quit-back")
                assert app.screen.id == "guard"
                await pilot.resize_terminal(*size)
                await settle(pilot)
                assert app.focused is field
                assert field.value == "/lab/Atlas.gguf"
                assert app.is_running

    asyncio.run(exercise())
    assert not backend.jobs.recent()


def test_quit_offers_only_back_when_a_session_build_spans_a_resize(
    tmp_path: Path, mode: str
) -> None:
    jobs = Jobs()
    jobs.job = replace(jobs.job, state=JobState.RUNNING)
    app = LauncherApp(jobs, operations=jobs)
    app.theme = "textual-light" if mode == "light" else "textual-dark"
    assert app.commands
    app.commands.session_job = jobs.job

    async def exercise() -> None:
        async with app.run_test(size=(80, 24)) as pilot:
            await settle(pilot)
            await pilot.press("ctrl+q")
            refusal = app.screen
            for size in [*PRINCIPAL, *BREAKPOINTS, (79, 24)]:
                await pilot.resize_terminal(*size)
                if size == (79, 24):
                    assert app.screen.id == "guard"
                    await pilot.press("ctrl+q")
                await settle(pilot)

                assert app.screen is refusal
                svg = app.export_screenshot()
                (tmp_path / f"X14-{app.size.width}x{app.size.height}-{mode}.svg").write_text(
                    svg, encoding="utf-8"
                )
                guidance = "Go Back, then request Quit again."
                text = check_guard(app, svg, mode, "Build Engine · Job job1", guidance)
                assert "Quit unavailable" in text
                assert "Keep the launcher open until the worker exits." in text
                assert "Go Back and check Jobs." in " ".join(text.split())
                assert not refusal.query_one("#quit-confirm").display
                actions = refusal.query_one(ActionBar).region
                assert visible_evidence(svg, actions) == guidance + "Esc Back"
                if size != (79, 24):
                    badge = refusal.query_one(".badge").region
                    state = refusal.get_style_at(*caption_cell(svg, "Back only", badge))
                    assert state.bold
                    check_bar_colors(state, mode)
            await pilot.press("enter")
            assert app.screen.id == "guard"
            assert app.is_running

    asyncio.run(exercise())
    assert jobs.commands == []
