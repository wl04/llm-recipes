"""Audit Proposal C against the cells painted by the production launcher."""

import asyncio
import json
import re
from collections.abc import Iterator
from dataclasses import replace
from pathlib import Path
from xml.etree import ElementTree

import pytest
from rich.cells import cell_len
from textual.geometry import Region
from textual.widgets import Input, OptionList, Tab, Tabs

from llm_recipes.application.contracts import Row, Snapshot, StorageLocation, Workspace
from llm_recipes.bootstrap import launcher
from llm_recipes.domain.contracts import Problem, Reason
from llm_recipes.tui.app import LauncherApp
from llm_recipes.tui.components.bar import ActionBar
from llm_recipes.tui.storage import StorageApp
from llm_recipes.tui.workspaces.runtimes.build import RuntimeBuild
from scripts.ui_preview import load_screens
from scripts.ui_preview.contract import contract
from scripts.ui_preview.layout import render
from scripts.ui_preview.review import DESIGN
from tests.instances.external import External, Hardware
from tests.instances.test_prepare import selected as saved_profile
from tests.tui.navigation import focus_control
from tests.tui.profiles.test_editor import ui
from tests.tui.reviews.launcher_contract import launcher_contract
from tests.tui.reviews.test_build_progress import running_build
from tests.tui.reviews.visual import FIXTURES, compare, measure
from tests.tui.reviews.visual_report import REVISION
from tests.tui.shell.test_shell import (
    BREAKPOINTS,
    PRINCIPAL,
    Catalog,
    check_bar,
    click_action,
    rendered,
    screen_text,
)
from tests.tui.waits import wait_until

PALETTE = Path(__file__).resolve().parents[3] / "scripts/ui_preview/templates/terminal.css"
SVG_TEXT = "{http://www.w3.org/2000/svg}text"


def painted_runs(svg: str) -> Iterator[tuple[int, int, str]]:
    """Recover cell positions from Rich's clipped, monospace SVG text runs."""
    for node in ElementTree.fromstring(svg).iter(SVG_TEXT):
        line = node.get("clip-path", "").rpartition("-line-")[2].rstrip(")")
        text = (node.text or "").replace("\xa0", " ")
        if line and text.strip():
            cell_width = float(node.attrib["textLength"]) / cell_len(text)
            yield round(float(node.attrib["x"]) / cell_width), int(line), text


def caption_cell(svg: str, caption: str, region: Region) -> tuple[int, int]:
    for x, y, text in painted_runs(svg):
        if (offset := text.find(caption)) >= 0:
            cell = (x + cell_len(text[:offset]), y)
            if region.contains(*cell):
                return cell
    raise AssertionError(f"{caption!r} is not painted in {region}")


def assert_panel_rows(
    svg: str, region: Region, heading: str, labels: tuple[str, ...], stride: int
) -> None:
    first = caption_cell(svg, heading, region)[1] + 2
    actual = [caption_cell(svg, label, region)[1] for label in labels]
    assert actual == [first + index * stride for index in range(len(labels))], heading


def visible_evidence(svg: str, region: Region) -> str:
    return "".join(text.strip() for x, y, text in painted_runs(svg) if region.contains(x, y))


def reference_palette(mode: str) -> dict[str, str]:
    selector = "pre" if mode == "dark" else "pre.light"
    css = PALETTE.read_text(encoding="utf-8")
    block = re.search(rf"^{re.escape(selector)}\s*\{{([^}}]+)\}}", css, re.MULTILINE)
    assert block is not None, f"Missing Proposal C palette: {selector}"
    return {
        token: color if len(color) == 7 else "#" + "".join(channel * 2 for channel in color[1:])
        for token, color in re.findall(
            r"--([\w-]+):\s*(#(?:[\da-f]{6}|[\da-f]{3}))\s*;", block[1].lower()
        )
    }


def painted_position(svg: str, label: str) -> tuple[float, float] | None:
    for node in ElementTree.fromstring(svg).iter(SVG_TEXT):
        text = (node.text or "").replace("\xa0", " ")
        if label in text:
            return (float(node.attrib["x"]), float(node.attrib["y"]))
    return None


def review_gaps(svg: str, pane: Region | None = None) -> list[str]:
    evidence = screen_text(svg)
    if pane is not None:
        evidence = " ".join(text for x, y, text in painted_runs(svg) if pane.contains(x, y))
    text = " ".join(evidence.casefold().split())
    required = (
        "build requirements radiance v2.10.1",
        "download base up to 438.71 mib",
        "disk space ~160 gib peak allowance cannot verify free space",
        "docker ready · rechecked at build time",
        "register the package, download the base and build the image locally.",
    )
    gaps = [f"B02: not visible before Build: {fact}" for fact in required if fact not in text]
    if re.search(r"sha-256:|[\da-f]{64}|--network=|--pull=", screen_text(svg).casefold()):
        gaps.append("B02: technical evidence is visible before Details")
    effects = painted_position(svg, "Register the package")
    costs = painted_position(svg, "Disk space")
    if not effects or not costs or effects[0] != costs[0] or costs[1] >= effects[1]:
        gaps.append("B02: costs must precede effects in one aligned column")
    return gaps


def screen_color(review: RuntimeBuild, x: int, y: int, *, foreground: bool = False) -> str:
    style = review.get_style_at(x, y)
    use_foreground = foreground != bool(style.reverse)
    color = style.color if use_foreground else style.bgcolor
    return color.get_truecolor().hex if color and not color.is_default else "default"


def review_palette(review: RuntimeBuild, mode: str, svg: str) -> dict[str, dict[str, str]]:
    palette = reference_palette(mode)
    summary = review.query_one("#review-summary").content_region
    actions = review.query_one(ActionBar).content_region
    releases = review.query_one("#build-releases").content_region
    details = review.query_one("#review-expand").content_region
    build = review.query_one("#review-build").content_region
    selected = caption_cell(svg, "Radiance", releases)
    primary = caption_cell(svg, "Build v2.10.1", build)
    samples = {
        "canvas": ("bg", (0, 1), False),
        "summary surface": ("panel", (summary.x, summary.y), False),
        "summary text": ("text", caption_cell(svg, "Register the package", summary), True),
        "Docker access": ("good", caption_cell(svg, "Ready", summary), True),
        "action bar": ("bar", (actions.right - 1, actions.bottom - 1), False),
        "details key": ("key", caption_cell(svg, "s", details), True),
        "release focus": ("focus", selected, False),
        "release text": ("on-focus", selected, True),
        "primary action fill": ("accent", primary, False),
        "primary action text": ("ink", primary, True),
    }
    for label in ("Download", "Disk space", "Docker"):
        cell = caption_cell(svg, label, Region(summary.x, summary.y, 10, 4))
        samples[f"{label} label"] = ("quiet", cell, True)
    return {
        role: {"expected": palette[token], "observed": screen_color(review, *cell, foreground=fg)}
        for role, (token, cell, fg) in samples.items()
    }


def assert_build_pane(review: RuntimeBuild, svg: str) -> tuple[int, int]:
    tabs = review.query_one(Tabs)
    assert tabs.active == "runtimes"
    tab = tabs.query_one("#runtimes", Tab)
    assert review.get_widget_at(*caption_cell(svg, "Runtimes", tab.region))[0] is tab
    panel = review.query_one("#build-content").region
    subject = review.query_one("#build-subject").region
    gutter = {80: 2, 120: 4, 160: 8}[review.size.width]
    assert panel.x == subject.x
    assert panel.right == subject.right == review.size.width - gutter
    assert panel.bottom == review.bar.region.y - 1
    assert review.viewport.max_scroll_x == 0
    listing = review.query_one("#release-list")
    if review.evidence.display:
        assert not listing.display
        assert subject.y == 4
        assert panel.x == gutter
        assert panel.y == subject.bottom + 1
    else:
        if review.size.width >= 120:
            assert listing.region.x == gutter
            assert listing.region.right + 3 == subject.x
            assert listing.region.y == subject.y == 4
            assert listing.region.bottom == panel.bottom
            assert subject.bottom == panel.y
        else:
            assert panel.x == gutter
            assert panel.y == subject.bottom + 1
            assert listing.region == Region(gutter, 4, panel.width, subject.y - 5)
        releases = review.query_one("#build-releases")
        assert listing.region.contains_region(releases.region)
        assert releases.region.bottom == listing.region.bottom - 1
        assert releases.has_focus
        assert panel.contains_region(review.query_one("#review-summary").region)
        assert review.viewport.max_scroll_y == 0
    title = caption_cell(svg, "Runtimes", Region(0, 2, review.size.width, 1))
    assert title == (gutter + 1, 2)
    return title


@pytest.mark.policy
def test_visible_evidence_excludes_matching_text_outside_details() -> None:
    svg = """<svg xmlns="http://www.w3.org/2000/svg">
        <text x="0" textLength="60" clip-path="url(#test-line-2)">abc123</text>
        <text x="0" textLength="80" clip-path="url(#test-line-3)">Base pin</text>
        <text x="0" textLength="60" clip-path="url(#test-line-4)">def456</text>
    </svg>"""

    evidence = visible_evidence(svg, Region(0, 3, 40, 1))

    assert evidence == "Base pin"


@pytest.mark.policy
def test_measure_excludes_the_scrollbar_when_a_read_only_pane_has_focus() -> None:
    from unittest.mock import Mock

    from rich.style import Style
    from textual.containers import VerticalScroll
    from textual.screen import Screen

    screen = Mock(spec=Screen)
    screen.size = (12, 5)
    screen.focused = Mock(spec=VerticalScroll)
    screen.focused.region = screen.focused.content_region = Region(0, 1, 12, 2)
    screen.focused.scrollable_content_region = Region(0, 1, 10, 2)
    screen.get_style_at.side_effect = lambda x, y: Style(reverse=y == 1 and x >= 10)
    runs = [(0, 1, "Details"), (10, 1, "▇▇"), (0, 4, "Esc Back")]

    actual = measure(screen, runs, reference_palette("dark"), mono=True)

    assert "focus" not in actual["roles"]


@pytest.mark.policy
@pytest.mark.parametrize(
    ("cost_x", "cost_y", "aligned"), [(10, 30, True), (200, 30, False), (10, 100, False)]
)
def test_review_audit_requires_one_column_when_build_effects_and_costs_are_visible(
    cost_x: int, cost_y: int, aligned: bool
) -> None:
    svg = f'''<svg xmlns="http://www.w3.org/2000/svg">
        <text x="10" y="0">Build requirements Radiance v2.10.1 </text>
        <text x="10" y="12">Download Base up to 438.71 MiB </text>
        <text x="{cost_x}" y="{cost_y}">Disk space ~160 GiB peak allowance
            cannot verify free space </text>
        <text x="10" y="48">Docker Ready · Rechecked at build time </text>
        <text x="10" y="84">Register the package, download the base
            and build the image locally.</text>
    </svg>'''

    gaps = review_gaps(svg)

    assert gaps == ([] if aligned else ["B02: costs must precede effects in one aligned column"])


@pytest.mark.layout
@pytest.mark.parametrize("mode", ["dark", "light", "mono"])
def test_storage_marks_the_error_and_disabled_action_when_preview_fails(
    monkeypatch: pytest.MonkeyPatch, mode: str
) -> None:
    if mode == "mono":
        monkeypatch.setenv("NO_COLOR", "1")
    else:
        monkeypatch.delenv("NO_COLOR", raising=False)

    def denied(_: Path) -> StorageLocation:
        raise Problem(Reason.DENIED, "Cannot inspect path")

    app = StorageApp(Path("/lab/models"), denied, lambda _: pytest.fail("unexpected write"))
    app.theme = "textual-light" if mode == "light" else "textual-dark"

    async def exercise() -> None:
        async with app.run_test(size=(80, 24)) as pilot:
            await wait_until(pilot, lambda: "Location unavailable" in rendered(app), "refusal")

            svg = app.export_screenshot()
            retry = caption_cell(svg, "Edit the path or press Enter to retry", app.bar.region)
            initialize = caption_cell(svg, "Initialize", app.bar.region)
            error = app.screen.get_style_at(*retry)
            disabled = app.screen.get_style_at(*initialize)
            assert error.bold
            assert disabled.italic
            assert app.focused is app.field
            assert app.selection is None
            if mode != "mono":
                palette = reference_palette(mode)
                assert disabled.color
                assert disabled.color.get_truecolor().hex == palette["quiet"]
                assert error.color
                # Textual rounds the composited hint ink to whole RGB channels.
                actual = error.color.get_truecolor()
                expected = bytes.fromhex(palette["bad"][1:])
                assert all(abs(a - b) <= 1 for a, b in zip(actual, expected, strict=True))

    asyncio.run(exercise())


@pytest.mark.layout
@pytest.mark.parametrize("size", [*PRINCIPAL, *BREAKPOINTS])
@pytest.mark.parametrize("mode", ["dark", "light", "mono"])
def test_build_review_reports_visual_conformance_for_an_uncached_base(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    size: tuple[int, int],
    mode: str,
) -> None:
    if mode == "mono":
        monkeypatch.setenv("NO_COLOR", "1")
    else:
        monkeypatch.delenv("NO_COLOR", raising=False)
    external = External(base=False)
    backend = launcher(
        None, False, authority=tmp_path / "authority", host=Hardware(tmp_path), run=external
    )
    backend.store.initialize()
    release = next(
        entry for entry in backend.runtimes().releases() if entry.runtime.family == "radiance"
    )
    app = ui(backend)
    app.theme = "textual-light" if mode == "light" else "textual-dark"

    async def exercise() -> None:
        artifacts = tmp_path / f"{size[0]}x{size[1]}-{mode}"
        artifacts.mkdir()
        (artifacts / "manifest.json").write_text(
            json.dumps(
                {
                    "design_revision": REVISION,
                    "supplemental": {"X04N": "Launcher storage reference"},
                    "frames": {key: f"C-{key}-{size[0]}" for key in FIXTURES},
                    "alternate_focus": {"B02-focused.svg": "Optional keyboard focus on Build"},
                    "fixtures": FIXTURES,
                    "terminal": size,
                    "mode": mode,
                },
                indent=2,
            )
            + "\n",
            encoding="utf-8",
        )

        def capture(key: str, source: LauncherApp | StorageApp = app) -> str:
            svg = source.export_screenshot(title=f"{key} / {size[0]}x{size[1]} / {mode}")
            (artifacts / f"{key}.svg").write_text(svg, encoding="utf-8")
            if key in FIXTURES or key == "B02-focused":
                palette = reference_palette("light" if mode == "light" else "dark")
                actual = measure(source.screen, painted_runs(svg), palette, mono=mode == "mono")
                (artifacts / f"{key}.json").write_text(json.dumps(actual), encoding="utf-8")
            return svg

        async with app.run_test(size=size) as pilot:
            await wait_until(pilot, lambda: app.focused is app.first_use, "first use")
            entry_svg = capture("B00")
            entry = check_bar(app, snapshot=entry_svg)
            assert app.first_use.region.bottom <= app.bar.region.y
            assert "What would you like to do?" in entry
            assert "Build a runtime" in entry
            assert "Enter Build a runtime" in entry
            assert "Ctrl+O More" in entry
            device = app.query_one("#profiles .summary")
            choices = app.query_one("#profiles .inventory").region
            assert "This device" in entry
            assert "Next step" not in entry
            assert device.region.x == choices.x
            assert device.region.width == choices.width
            assert device.region.y == choices.bottom + 1
            assert device.region.bottom <= app.bar.region.y - 1
            labels = [
                caption_cell(entry_svg, label, device.region)[1]
                for label in ("GPU", "Memory", "Storage")
            ]
            assert len(set(labels)) == (3 if size[0] == 80 else 1)
            assert "GiB free" in entry
            assert "Enter Details" not in entry
            assert "then Enter to choose" in entry
            cell = caption_cell(entry_svg, "Build a runtime", app.first_use.content_region)
            selected = app.screen.get_style_at(*cell)
            assert selected.bold
            assert not selected.underline
            assert selected.bgcolor != app.screen.get_style_at(cell[0], cell[1] + 2).bgcolor
            for point in (
                caption_cell(entry_svg, "Profiles", app.tabs.region),
                caption_cell(entry_svg, "Enter Build a runtime", app.bar.region),
            ):
                style = app.screen.get_style_at(*point)
                assert not style.underline
                assert style.bold
                assert bool(style.reverse) == (mode == "mono" and point[1] == 0)
            if mode == "light":
                assert await pilot.click("#shell-packaged")
            else:
                await pilot.press("enter")
            review = app.screen
            assert isinstance(review, RuntimeBuild)
            releases = review.query_one("#build-releases", OptionList)
            field = review.query_one("#build-filter", Input)
            action = review.query_one("#review-build")
            assert app.no_color == (mode == "mono")

            async def ready() -> None:
                await wait_until(
                    pilot, lambda: "Enter Build v2.10.1" in rendered(app), "Radiance decision"
                )
                assert releases.has_focus
                assert review.submission is not None
                assert review.submission.review.target == release.id
                assert review.receipt is None
                assert not backend.jobs.recent()
                assert review is app.screen

            await ready()
            summary = capture("B02")
            header = assert_build_pane(review, summary)
            initial = " ".join(check_bar(app, snapshot=summary).split())
            assert "Radiance v2.10.1 Available" in initial
            assert "Enter Build v2.10.1" in initial
            assert "Esc Back" not in initial
            assert "s Details" in initial
            assert "Approve" not in initial
            assert "Review build" not in initial
            assert "Warning: For an installed runtime" not in initial
            assert not review.evidence.display
            assert action.region.y == size[1] - 1
            assert not action.disabled
            assert not field.display
            assert releases.option_count == 3
            facts_region = review.query_one("#review-summary").region
            columns = review.query_one("#release-columns").region
            first = caption_cell(summary, "Radiance", releases.region)
            second = caption_cell(summary, "Strata", releases.region)
            last = caption_cell(summary, "TabbyAPI", releases.region)
            for label, value in (
                ("Runtime", "Radiance"),
                ("Version", "v2.10.1"),
                ("Status", "Available"),
            ):
                x, y = caption_cell(summary, label, columns)
                assert caption_cell(summary, value, releases.region) == (x, y + 2)
            assert second == (first[0], first[1] + 1)
            assert last == (first[0], first[1] + 2)
            assert review.get_widget_at(*first)[0] is releases
            assert review.get_widget_at(*last)[0] is releases
            assert review.get_style_at(*first).bold
            assert not review.get_style_at(*second).bold
            assert not review.get_style_at(*last).bold
            build_cell = caption_cell(summary, "Enter Build v2.10.1", action.region)
            style = review.get_style_at(*build_cell)
            assert style.bold
            assert not style.reverse
            assert not style.underline
            assert review.get_widget_at(*build_cell)[0] is action
            for index, label, value in (
                (0, "Download", "Base up to 438.71 MiB"),
                (1, "Disk space", "~160 GiB"),
                (3, "Docker", "Ready"),
            ):
                row = Region(facts_region.x, facts_region.y + index, facts_region.width, 1)
                assert caption_cell(summary, label, row) == (row.x, row.y)
                assert caption_cell(summary, value, row) == (row.x + 12, row.y)
            assert review.get_style_at(*caption_cell(summary, "Ready", facts_region)).bold
            pane = review.selected_label.region.union(review.viewport.region)
            gaps = review_gaps(summary, pane)
            if mode != "mono":
                colors = review_palette(review, mode, summary)
                (artifacts / "B02-palette.json").write_text(
                    json.dumps(colors, indent=2) + "\n", encoding="utf-8"
                )
                gaps.extend(
                    f"B02 palette {role}: expected {values['expected']}"
                    f", observed {values['observed']}"
                    for role, values in colors.items()
                    if values["expected"] != values["observed"]
                )

            await pilot.press("tab")
            assert review.viewport.has_focus
            assert "Enter Build" not in check_bar(app)
            await pilot.press("tab")
            focused = capture("B02-focused")
            assert action.has_focus
            point = caption_cell(focused, "Enter Build v2.10.1", action.region)
            assert review.get_widget_at(*point)[0] is action
            assert review.get_style_at(*point).bold
            if mode == "mono":
                assert review.get_style_at(*point).reverse
            else:
                palette = reference_palette(mode)
                assert screen_color(review, *point) == palette["focus"]
                for key in ("s", "Ctrl+O", "?"):
                    region = (
                        review.query_one("#review-expand").region
                        if key == "s"
                        else review.bar.region
                    )
                    point = caption_cell(focused, key, region)
                    assert review.get_style_at(*point).bold
                    assert screen_color(review, *point, foreground=True) == palette["key"]
            assert review.receipt is None
            await pilot.press("shift+tab", "shift+tab")
            await ready()
            if size == (120, 30) and mode == "dark":
                await pilot.press("down")
                for width, height in ((120, 29), (160, 24), (120, 30)):
                    await pilot.resize_terminal(width, height)
                    await wait_until(
                        pilot, lambda: "Enter Build v0.2.33" in rendered(app), "Strata preview"
                    )
                    resized = app.export_screenshot()
                    assert_build_pane(review, resized)
                    facts = " ".join(check_bar(app, snapshot=resized).split())
                    assert "Build requirements Strata v0.2.33" in facts
                    assert releases.highlighted == 1
                    assert releases.has_focus
                    assert not backend.jobs.recent()
                assert await pilot.click(releases, offset=(2, first[1] - releases.region.y))
                await ready()

            await pilot.press("/")
            assert field.has_focus
            await pilot.press(*"rad")
            await wait_until(pilot, lambda: releases.option_count == 1, "filtered release")
            assert "Enter Build" not in rendered(app)
            await pilot.press("enter")
            await ready()
            picker = capture("B01")
            assert assert_build_pane(review, picker) == header
            picker_text = " ".join(check_bar(app, snapshot=picker).split())
            assert field.value == "rad"
            caption_cell(picker, "rad", field.region)
            assert "Radiance v2.10.1 Available" in picker_text
            assert "Strata" not in picker_text
            assert "TabbyAPI" not in picker_text
            assert "Esc Back Enter Build v2.10.1" in picker_text
            assert releases.highlighted == 0
            shift = 2 if size[0] >= 120 else 1
            assert caption_cell(picker, "Radiance", releases.region) == (first[0], first[1] + shift)
            assert review.selected_label.region.union(review.viewport.region) == pane
            assert not review_gaps(picker, pane)
            if size[0] == 80:
                await pilot.press("/", "end", "z", "enter")
                await wait_until(pilot, lambda: releases.option_count == 0, "no matches")
                assert "No matching releases" in rendered(app)
                assert "Build v2.10.1" not in rendered(app)
                assert not action.display or action.disabled
                await pilot.press("/", "end", "backspace", "enter")
                await ready()

            assert review.submission is not None
            (pull,) = [step for step in review.submission.review.steps if step.kind == "pull-base"]
            _, separator, base_digest = pull.target.partition("@sha256:")
            assert separator
            assert len(base_digest) == 64
            await pilot.press("s")
            assert review.evidence.display
            assert review.viewport.has_focus
            assert not action.display
            details = capture("B03")
            assert assert_build_pane(review, details) == header
            detail_text = " ".join(check_bar(app, snapshot=details).split())
            assert "Radiance v2.10.1" in detail_text
            assert "s Hide details" in detail_text
            assert "Technical details · build inputs" in detail_text
            assert "Read only. Back returns to Runtimes." in detail_text
            assert "Docker daemon-a · linux/amd64" in detail_text
            assert "Context Verified package · worker resolves path and labels" in detail_text
            assert "Flags --quiet --pull=false --platform=linux/amd64 --network=none" in detail_text
            assert "Download Base up to 438.71 MiB" in detail_text
            assert "171798694583 B" in detail_text
            region = review.find_widget(review.evidence).visible_region
            evidence = visible_evidence(details, region)
            assert release.runtime.bundle in evidence
            assert base_digest in evidence
            await pilot.press("enter", "pagedown")
            assert review.viewport.scroll_y > 0
            assert review.receipt is None
            assert not backend.jobs.recent()
            await pilot.press("end")
            assert review.evidence.region.bottom <= review.bar.region.y
            await pilot.press("escape")
            assert not review.evidence.display
            assert review.viewport.scroll_y == 0
            await ready()
            assert await pilot.click("#review-expand")
            assert review.evidence.display
            assert not action.display
            assert release.runtime.bundle in rendered(app)
            assert await pilot.click("#review-back")
            assert not review.evidence.display
            await ready()
            await pilot.press("escape")
            await ready()
            assert not field.display
            assert releases.option_count == 3
            assert "Esc Back" not in check_bar(app)
            if mode == "light":
                assert await pilot.click(review.query_one("#profiles", Tab))
            else:
                await pilot.press("left", "left")
            await wait_until(pilot, lambda: app.first_use.has_focus, "Profiles tab")
            assert app.screen is app.screen_stack[0]

            await pilot.press("ctrl+q")
            await wait_until(pilot, lambda: "No active jobs" in rendered(app), "clean Quit")
            quit_view = check_bar(app, snapshot=capture("X12C"))
            assert "No unsaved changes" in quit_view
            assert "No unfinished jobs" not in quit_view
            assert "Running services are not stopped by Quit." in quit_view
            assert f"Stay to return to {app.table.scope.value.title()}." in quit_view
            assert "Esc Stay" in quit_view
            back_to_app = app.screen.query_one("#quit-back")
            assert app.focused is back_to_app
            assert "No active jobs" in quit_view
            assert back_to_app.region.bottom == size[1]
            stay = back_to_app.region
            point = caption_cell(app.export_screenshot(), "Esc", stay)
            focus_style = app.screen.get_style_at(*point)
            assert focus_style.bold
            assert bool(focus_style.reverse) == (mode == "mono")
            assert "> Esc" not in quit_view
            await pilot.press("escape")
            assert app.screen is app.screen_stack[0]

        class ProfileCatalog(Catalog):
            def observe(self, scope: Workspace, subject: str = "") -> Snapshot:
                if scope == Workspace.JOBS:
                    job = Row("job-814", "2", "models.import", "running", "/lab/Atlas Desk.gguf")
                    return Snapshot(scope, self.store, "2", 0, (job,))
                return super().observe(scope, subject)

        catalog = ProfileCatalog()
        profile_root = tmp_path / "profiles"
        profile_root.mkdir()
        for kind in ("STATE", "CACHE", "CONFIG", "DATA"):
            monkeypatch.setenv(f"XDG_{kind}_HOME", str(profile_root / kind.lower()))
        profile_backend, original = saved_profile(profile_root, External())
        desk = profile_backend.profiles().edit(
            original.id, original.revision, replace(original.draft, name="Desk")
        )
        editor = profile_backend.editor()
        catalog.store = editor.materials.models.store
        catalog.rows = (
            Row(
                desk.id,
                str(desk.revision),
                desk.draft.name,
                "Prepared",
                "Atlas Desk · Q6_K / Strata v0.2.33",
                (("service", "127.0.0.1:8080 / desk"), ("verification", "No launch evidence")),
                actions=("prepare", "start"),
            ),
            Row("b", "2", "Code", "Needs an image", "Atlas Code / Radiance"),
        )
        profiles = LauncherApp(
            catalog,
            operations=profile_backend.operations(spawn=lambda *_: None),
            profiles=editor,
            runtimes=profile_backend.runtimes(),
            instances=profile_backend.instances(),
        )
        profiles.theme = app.theme
        async with profiles.run_test(size=size) as pilot:
            await wait_until(
                pilot, lambda: "Needs an image" in rendered(profiles), "saved profiles"
            )
            await pilot.press("ctrl+q")
            await wait_until(pilot, lambda: "job-814" in rendered(profiles), "detached job")
            job_svg = capture("X12", profiles)
            pending = check_bar(profiles, snapshot=job_svg)
            assert "Quit will not cancel work" in pending
            assert f"Reopen Jobs in {catalog.store} to check progress." in pending
            panel = profiles.screen.query_one("#quit-effects").region
            job_x, job_y = caption_cell(job_svg, "job-814", panel)
            assert caption_cell(job_svg, "Job", panel) == (panel.x + 2, job_y)
            assert caption_cell(job_svg, "Operation", panel) == (panel.x + 2, job_y + 2)
            assert caption_cell(job_svg, "Import /lab/Atlas Desk.gguf", panel) == (job_x, job_y + 2)
            assert caption_cell(job_svg, "No unsaved changes.", panel)[1] == job_y + 4
            stay_button = profiles.screen.query_one("#quit-back")
            assert profiles.focused is stay_button
            assert "1 running job" in pending
            assert stay_button.region.bottom == size[1]
            await pilot.press("escape")
            await wait_until(pilot, lambda: "Needs an image" in rendered(profiles), "return")
            svg = capture("W01", profiles)
            assert "Needs an image" in check_bar(profiles, snapshot=svg)
            assert "Next step" not in screen_text(svg)
            stride = 1 if size == (80, 24) else 2
            assert_panel_rows(
                svg,
                profiles.query_one("#profiles .inventory").region,
                "Saved profiles",
                ("Desk", "Code"),
                stride,
            )
            if stride == 2:
                x, y = caption_cell(svg, "Desk", profiles.table.region)
                focus = profiles.screen.get_style_at(x, y)
                spacer = profiles.screen.get_style_at(x, y + 1)
                assert not spacer.reverse
                if mode != "mono":
                    assert spacer.bgcolor != focus.bgcolor
                    assert spacer.bgcolor == profiles.screen.get_style_at(x, y + 2).bgcolor
            assert_panel_rows(
                svg,
                profiles.query_one("#profiles .summary").region,
                "Desk",
                ("Model", "Runtime", "Inference", "Port"),
                stride,
            )
            if size == (120, 30) and mode == "dark":
                await pilot.resize_terminal(160, 24)
                narrow = profiles.export_screenshot()
                assert_panel_rows(
                    narrow,
                    profiles.query_one("#profiles .summary").region,
                    "Desk",
                    ("Model", "Runtime", "Inference", "Port"),
                    1,
                )
                assert caption_cell(narrow, "Saved profiles", profiles.screen.region) == (10, 6)
                await pilot.resize_terminal(*size)
            facts = " ".join(screen_text(svg).split())
            assert "Model Atlas Desk · Q6_K" in facts
            assert "Runtime Strata v0.2.33" in facts
            assert "Inference No launch evidence" in facts
            assert "Port 8080" in facts
            assert profiles.query_one("#shell-details").has_class("-recommended")
            assert "g Review start" in facts
            assert "Enter View profile" in facts
            start = profiles.query_one("#shell-start")
            point = caption_cell(svg, "Review start", start.region)
            default = profiles.query_one("#shell-details")
            primary_cell = caption_cell(svg, "Enter View profile", default.region)
            idle = profiles.screen.get_style_at(*primary_cell)
            assert idle.bold
            assert not idle.reverse
            assert "New profile" not in facts
            cell = caption_cell(svg, "Profiles", profiles.tabs.region)
            primary = profiles.screen.get_style_at(*cell)
            assert not primary.underline
            assert bool(primary.reverse) == (mode == "mono")
            await pilot.press("tab")
            assert "Selected" in rendered(profiles)
            await focus_control(pilot, start)
            active = profiles.screen.get_style_at(*point)
            assert active.bold
            assert not active.underline
            if mode == "mono":
                assert active.reverse
            else:
                assert active.bgcolor
                assert active.bgcolor.get_truecolor().hex == reference_palette(mode)["focus"]
            focused_bar = check_bar(profiles)
            assert "Enter View profile" not in focused_bar
            assert "> g Review start" not in focused_bar
            assert await click_action(pilot, "#shell-new")
            await wait_until(pilot, lambda: profiles.screen.id == "editor", "new profile from More")
            await wait_until(pilot, lambda: not profiles.screen.query_one(Input).disabled, "draft")
            await pilot.press("escape")
            await wait_until(pilot, lambda: "Needs an image" in rendered(profiles), "return")
            await pilot.press("u")
            await wait_until(
                pilot,
                lambda: (
                    profiles.screen.id == "editor"
                    and profiles.screen.query_one("#profile-name", Input).value == "Desk"
                ),
                "edit Desk",
            )
            field = profiles.screen.query_one("#profile-name", Input)
            field.focus()
            await pilot.press("end", "x", "ctrl+q")
            await wait_until(pilot, lambda: "job-814" in rendered(profiles), "edits and job")
            combined_svg = capture("X13", profiles)
            combined = check_bar(profiles, snapshot=combined_svg)
            facts = " ".join(combined.split())
            assert "Desk · Unsaved profile settings" in facts
            assert "The saved profile stays unchanged." in combined
            assert "Quit will not cancel work" in combined
            assert "Import /lab/Atlas Desk.gguf · job-814 · running" in facts
            assert "Stay to review the edits. Quitting will not cancel the job." in combined
            assert "Quit and discard" in combined
            stay_button = profiles.screen.query_one("#quit-back")
            assert profiles.focused is stay_button
            assert stay_button.region.bottom == size[1]
            edits = profiles.screen.query_one("#quit-effects").region
            work = profiles.screen.query_one("#quit-work").region
            warning = caption_cell(combined_svg, "Edits will be lost", edits)
            if mode != "mono":
                ink = profiles.screen.get_style_at(*warning).color
                assert ink
                assert ink.get_truecolor().hex == reference_palette(mode)["warn"]
            if size[0] >= 120:
                assert caption_cell(combined_svg, "running", work)[1] == work.y + 3
            guidance = visible_evidence(combined_svg, work).replace(" ", "")
            assert f"ReopenJobsin{catalog.store}forprogress." in guidance
            if size[0] == 80:
                assert edits.bottom + 1 == work.y
            else:
                assert edits.right + 3 == work.x
            await pilot.press("escape")
            assert profiles.focused is field
            assert field.value == "Deskx"

        path = Path("/lab/models")
        location = StorageLocation(path, 256 * 1024**3, "ext4", path.parent, 1, 2)
        chooser = StorageApp(path, lambda _: location, lambda _: pytest.fail("unexpected write"))
        chooser.theme = app.theme
        async with chooser.run_test(size=size) as pilot:
            await wait_until(pilot, lambda: chooser.selection == location, "new store preview")
            assert chooser.focused is chooser.field
            assert not chooser.field.selected_text
            assert chooser.field.cursor_position == len(str(path))
            storage_svg = capture("X04N", chooser)
            storage = screen_text(storage_svg)
            assert_panel_rows(
                storage_svg,
                chooser.screen.region,
                "Storage preview",
                ("Filesystem", "Available", "Measured at"),
                stride,
            )
            if size == (120, 30) and mode == "dark":
                await pilot.resize_terminal(120, 24)
                assert_panel_rows(
                    chooser.export_screenshot(),
                    chooser.screen.region,
                    "Storage preview",
                    ("Filesystem", "Available", "Measured at"),
                    1,
                )
                await pilot.resize_terminal(*size)
            assert storage.count("/lab/models") == 1
            assert "New location" in storage
            assert "Measuredat/lab" in "".join(storage.split())
            assert "256 GiB" in storage
            assert "ext4" in storage
            assert "Ctrl+S Initialize" in storage
            assert "Ctrl+P Help" in storage
            assert "F2 Edit path" not in storage
            assert chooser.field.region.height == 1
            path_row = chooser.field.region
            path_style = chooser.screen.get_style_at(path_row.x + 2, path_row.y)
            if mode == "mono":
                assert path_style.reverse
                for x in (path_row.x, path_row.x + 1, path_row.right - 2, path_row.right - 1):
                    assert not chooser.screen.get_style_at(x, path_row.y).reverse
            else:
                assert path_style.bgcolor
                assert path_style.bgcolor.get_truecolor().hex == reference_palette(mode)["focus"]
            assert chooser.bar.region.bottom == size[1]
            await pilot.press("shift+left")
            assert chooser.field.selected_text == "s"
            assert chooser.field.value == str(path)
        for kind in ("STATE", "CACHE", "CONFIG", "DATA"):
            monkeypatch.setenv(f"XDG_{kind}_HOME", str(tmp_path / "progress" / kind.lower()))
        async with running_build(tmp_path / "progress", size, app.theme) as progress:
            build, pilot, finish, task = progress
            receipt_screen = build.screen
            assert isinstance(receipt_screen, RuntimeBuild)
            receipt = receipt_screen.receipt
            assert receipt is not None
            live_svg = capture("B07", build)
            assert assert_build_pane(receipt_screen, live_svg) == header
            live = " ".join(check_bar(build, snapshot=live_svg).split())
            subject = receipt_screen.query_one("#build-subject")
            heading = " ".join(visible_evidence(live_svg, subject.region).split())
            assert heading == "Running Radiance v2.10.1"
            assert "Radiance v2.10.1 Building" in live
            assert "Register package Done" in live
            assert "Download base Running" in live
            assert "Downloading the pinned base" in live
            assert "Transfer size unknown" in live
            assert "Build image Pending" in live
            assert "1 of 3 steps complete" in live
            assert "Building in the background." in live
            assert "Esc Back" not in live
            assert "View installation" not in live
            assert "Check session access" not in live
            assert "%" not in live
            if size == (120, 30) and mode == "dark":
                for height in (29, 30):
                    await pilot.resize_terminal(120, height)
                    assert_build_pane(receipt_screen, build.export_screenshot())
                    assert receipt_screen.receipt == receipt
                    assert "Transfer size unknown" in check_bar(build)
            finish.set()
            completed = await task
            assert completed.id == receipt.job_id
            assert completed.review.digest == receipt.digest
            await wait_until(pilot, lambda: "built locally." in rendered(build), "build receipt")
            assert receipt_screen.receipt == receipt
            done_svg = capture("B08", build)
            assert assert_build_pane(receipt_screen, done_svg) == header
            done = " ".join(check_bar(build, snapshot=done_svg).split())
            heading = " ".join(visible_evidence(done_svg, subject.region).split())
            assert heading == "Succeeded Radiance v2.10.1"
            assert "Radiance v2.10.1 Built" in done
            assert "3 of 3 steps complete" in done
            assert "Radiance v2.10.1 built locally." in done
            assert "Enter Done" not in done
            assert "Esc Back" not in done
            assert "j View job" in done
            assert "Check session access" not in done
            assert receipt_screen is build.screen
            await pilot.press("ctrl+o")
            assert "View installation" in rendered(build)
            await pilot.press("escape")
            assert build.screen is receipt_screen
            if mode == "light":
                assert await pilot.click(receipt_screen.query_one("#instances", Tab))
            else:
                await pilot.press("right")
            await wait_until(pilot, lambda: build.table.scope == Workspace.INSTANCES, "Instances")
            assert build.screen is build.screen_stack[0]
        print(f"Proposal C {size[0]}x{size[1]} {mode}; evidence: {artifacts}")
        deck = load_screens(DESIGN / "screens.toml")
        for key in FIXTURES:
            painted = json.loads((artifacts / f"{key}.json").read_text())
            expected = contract(render(deck[key], *size))
            expected = launcher_contract(key, expected, mono=mode == "mono", store=catalog.store)
            (artifacts / f"{key}.launcher.json").write_text(json.dumps(expected), encoding="utf-8")
            differences = compare(expected, painted, mono=mode == "mono")
            for role, message in differences.items():
                gaps.append(f"{key} {role}: {message}")
        if gaps:
            pytest.fail("\n".join(gaps), pytrace=False)

    asyncio.run(exercise())
    assert not backend.jobs.recent()
    assert not external.effects
