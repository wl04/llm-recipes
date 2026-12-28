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
from textual.widgets import Input, OptionList

from llm_recipes.application.contracts import Row, Snapshot, StorageLocation, Workspace
from llm_recipes.bootstrap import launcher
from llm_recipes.domain.contracts import Problem, Reason
from llm_recipes.tui.app import LauncherApp
from llm_recipes.tui.components.bar import ActionBar
from llm_recipes.tui.reviews.view import ReviewScreen
from llm_recipes.tui.storage import StorageApp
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


def review_gaps(svg: str, columns: int) -> list[str]:
    text = " ".join(screen_text(svg).casefold().split())
    information = {
        "peak disk estimate": ("disk peak", "peak disk"),
        "available space": ("disk free", "gib free"),
        "download estimate": ("download:", "download size"),
        "Docker access at review": ("allowed at review", "allowed now"),
        "Docker access can change": ("rechecked at execution", "can expire"),
    }
    gaps = [
        f"B02: not visible before approval: {label}"
        for label, names in information.items()
        if not any(name in text for name in names)
    ]
    effects = (
        (
            "register",
            "register-packaged-bundle",
            ("register the verified package", "register package"),
        ),
        ("download", "pull-base", ("download the missing pinned base", "download pinned base")),
        ("build", "build-image", ("build and install the image", "build and install image")),
    )
    for label, internal, phrases in effects:
        if any(phrase in text for phrase in phrases):
            continue
        if internal in text:
            gaps.append(f"B02: {label} effect is shown only as internal step ID {internal}")
        else:
            gaps.append(f"B02: not visible before approval: {label} effect")
    if "sha-256:" in text or re.search(r"[\da-f]{64}", text):
        gaps.append("B02: technical hashes are visible before Details")
    changes = painted_position(svg, "Changes on")
    costs = painted_position(svg, "Cost and access")
    if changes is None or costs is None:
        gaps.append("B02: separate Changes and Cost and access panels are not visible")
    elif columns >= 120 and (changes[0] >= costs[0] or changes[1] != costs[1]):
        gaps.append("B02: Changes and Cost and access must be side by side")
    elif columns < 120 and (changes[0] != costs[0] or changes[1] >= costs[1]):
        gaps.append("B02: Changes must stack above Cost and access")
    return gaps


def screen_color(review: ReviewScreen, x: int, y: int, *, foreground: bool = False) -> str:
    style = review.get_style_at(x, y)
    use_foreground = foreground != bool(style.reverse)
    color = style.color if use_foreground else style.bgcolor
    return color.get_truecolor().hex if color and not color.is_default else "default"


def review_palette(review: ReviewScreen, mode: str, svg: str) -> dict[str, dict[str, str]]:
    palette = reference_palette(mode)
    summary = review.query_one("#build-effects").content_region
    actions = review.query_one(ActionBar).content_region
    back = review.query_one("#review-back").content_region
    approve = review.query_one("#review-build").content_region
    samples = {
        "canvas": ("bg", (0, 1), False),
        "summary surface": ("panel", (summary.x, summary.y), False),
        "summary text": ("text", (summary.x, summary.y), True),
        "action bar": ("bar", (actions.right - 1, actions.bottom - 1), False),
        "safe exit focus": ("focus", (back.x + 2, back.y), False),
        "safe exit text": ("on-focus", caption_cell(svg, "Back", back), True),
        "primary action fill": ("accent", (approve.x + 2, approve.y), False),
        "primary action text": ("ink", caption_cell(svg, "Approve", approve), True),
    }
    return {
        role: {"expected": palette[token], "observed": screen_color(review, *cell, foreground=fg)}
        for role, (token, cell, fg) in samples.items()
    }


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
@pytest.mark.parametrize(
    ("columns", "cost_x", "cost_y", "expected"),
    [
        (80, 10, 100, []),
        (120, 200, 30, []),
        (120, 10, 100, ["B02: Changes and Cost and access must be side by side"]),
    ],
)
def test_review_audit_checks_panel_placement_when_decision_content_is_visible(
    columns: int, cost_x: int, cost_y: int, expected: list[str]
) -> None:
    svg = f'''<svg xmlns="http://www.w3.org/2000/svg">
        <text x="10" y="30">Changes on daemon-a</text>
        <text x="10" y="48">Register the verified package</text>
        <text x="10" y="66">Download the missing pinned base</text>
        <text x="10" y="84">Build and install the image locally</text>
        <text x="{cost_x}" y="{cost_y}">Cost and access</text>
        <text x="{cost_x}" y="{cost_y + 18}">Disk peak: 160 GiB / Disk free: unknown</text>
        <text x="{cost_x}" y="{cost_y + 36}">Download: size unknown</text>
        <text x="{cost_x}" y="{cost_y + 54}">Allowed at review, rechecked at execution</text>
    </svg>'''

    gaps = review_gaps(svg, columns)

    assert gaps == expected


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
                    "alternate_focus": {"B02-focused.svg": "B02 after Tab from Back"},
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
            await wait_until(
                pilot, lambda: "Pinned base required" in rendered(app), "uncached plan"
            )
            if size == (120, 30) and mode == "dark":
                releases = app.screen.query_one(OptionList)
                await pilot.press("down")
                for height, step in ((30, 2), (24, 1), (30, 2)):
                    await pilot.resize_terminal(120, height)
                    await wait_until(pilot, lambda: "Verified package" in rendered(app), "inputs")
                    unfiltered = app.export_screenshot()
                    assert_panel_rows(
                        unfiltered,
                        app.screen.query_one("#release-list").region,
                        "Releases",
                        ("Radiance", "Strata", "TabbyAPI"),
                        step,
                    )
                    assert_panel_rows(
                        unfiltered,
                        app.screen.query_one("#release-preview").region,
                        "Build locally",
                        ("Docker", "Inputs", "Network"),
                        step,
                    )
                    assert releases.highlighted == 1
                    assert app.focused is releases
                await pilot.press("up")
            await pilot.press("shift+tab", *"rad", "tab")
            await wait_until(
                pilot,
                lambda: (
                    app.screen.query_one(OptionList).option_count == 1
                    and "Pinned base required" in rendered(app)
                ),
                "filtered Radiance plan",
            )
            picker = capture("B01")
            picker_text = screen_text(picker)
            for label in (
                "Packaged runtimes",
                "1 match",
                "Releases",
                "Build locally",
                "daemon-a",
                "Pinned base required",
                "No model required. No profiles use this release.",
                "Esc Back",
                "Enter Review build",
            ):
                assert label in picker_text
            extras = ("Transfer:", "Peak disk:", "Disk peak", "Images recorded:", "Download size")
            for detail in extras:
                assert detail not in picker_text
            caption_cell(picker, "rad", app.screen.query_one("#release-filter").region)
            assert app.focused is app.screen.query_one(OptionList)
            for selector in ("#picker-back", "#picker-choose"):
                button = app.screen.query_one(selector)
                assert button.region.y == size[1] - 1
                assert app.screen.get_widget_at(*button.region.offset)[0] is button
            action = app.screen.query_one("#picker-choose")
            cell = caption_cell(picker, "Review build", action.region)
            action_style = app.screen.get_style_at(*cell)
            assert action_style.bold
            assert not action_style.underline
            assert not action_style.reverse
            choices = app.screen.query_one(OptionList).region
            first_x, first_y = caption_cell(picker, "Radiance", choices)
            assert first_x == choices.x + 2
            assert caption_cell(picker, "Available", choices) == (choices.right - 11, first_y)
            assert action.region.right <= app.screen.query_one("#picker-back").region.x
            preview = app.screen.query_one("#release-preview").region
            picker_colors = reference_palette(mode) if mode != "mono" else None
            if picker_colors:
                back_region = app.screen.query_one("#picker-back").region
                esc = app.screen.get_style_at(*caption_cell(picker, "Esc", back_region))
                assert esc.bold
                assert esc.color
                assert esc.color.get_truecolor().hex == picker_colors["key"]
            for index, (name, value) in enumerate(
                (("Docker", "daemon-a"), ("Inputs", "Verified package"), ("Network", "Pinned base"))
            ):
                line = preview.y + 3 + index * (1 if size == (80, 24) else 2)
                assert caption_cell(picker, name, preview) == (preview.x + 2, line)
                assert caption_cell(picker, value, preview) == (preview.x + 17, line)
                if picker_colors:
                    ink = app.screen.get_style_at(preview.x + 2, line).color
                    assert ink
                    assert ink.get_truecolor().hex == picker_colors["quiet"]
            cell = caption_cell(picker, "Verified package", preview)
            verified = app.screen.get_style_at(*cell)
            assert verified.bold
            if picker_colors:
                assert verified.color
                assert verified.color.get_truecolor().hex == picker_colors["good"]
            if size[0] >= 120:
                assert choices.right <= preview.x
            else:
                assert choices.bottom <= preview.y
            if size[0] == 80:
                if mode == "mono":
                    await pilot.press("tab")
                    assert app.focused is app.screen.query_one("#picker-back")
                    back = measure(
                        app.screen,
                        painted_runs(app.export_screenshot()),
                        reference_palette("dark"),
                        mono=True,
                    )
                    assert back["roles"]["primary"][0][3].strip() == "Review build"
                    assert back["roles"]["focus"][0][3].strip() == "Esc Back"
                    await pilot.press("shift+tab")
                await pilot.press("shift+tab", "z", "tab")
                assert "No matching releases" in rendered(app)
                assert app.focused is app.screen.query_one(OptionList)
                assert action.disabled
                search = app.screen.query_one("#release-search").region
                cue = caption_cell(app.export_screenshot(), "Releases", search)
                assert app.screen.get_style_at(*cue).reverse
                await pilot.press("shift+tab", "backspace", "tab")
                await wait_until(pilot, lambda: not action.disabled, "filtered release restored")
            await pilot.press("enter")
            await wait_until(pilot, lambda: "Approve build" in rendered(app), "build review")
            review = app.screen
            assert isinstance(review, ReviewScreen)
            assert review.submission is not None
            assert review.submission.review.target == release.id
            (pull,) = [step for step in review.submission.review.steps if step.kind == "pull-base"]
            _, separator, base_digest = pull.target.partition("@sha256:")
            assert separator
            assert len(base_digest) == 64
            detail_panel = review.evidence
            assert not detail_panel.display
            approve = review.query_one("#review-build")
            assert app.focused is review.query_one("#review-back")
            assert app.no_color == (mode == "mono")
            if size == (160, 45) and mode == "dark":
                await pilot.resize_terminal(160, 24)
                compact = app.export_screenshot()
                assert_panel_rows(
                    compact,
                    review.query_one("#build-effects-panel").region,
                    "Changes on",
                    ("Register the verified", "Download the missing", "Build and install"),
                    1,
                )
                assert_panel_rows(
                    compact,
                    review.query_one("#build-costs-panel").region,
                    "Cost and access",
                    ("Disk peak", "Download", "Docker"),
                    1,
                )
                assert review.viewport.max_scroll_y == 0
                await pilot.resize_terminal(*size)
            summary = capture("B02")
            initial = check_bar(app, snapshot=summary)
            costs = review.query_one("#build-costs-panel").region
            for index, (name, value) in enumerate(
                (
                    ("Disk peak", "~160 GiB  ·  Disk free: unknown"),
                    ("Download", "Size unknown  ·  network required"),
                    ("Docker", "Allowed now · can expire"),
                )
            ):
                line = costs.y + 3 + index * (2 if size[0] >= 120 else 1)
                assert caption_cell(summary, name, costs) == (costs.x + 2, line)
                assert caption_cell(summary, value, costs) == (costs.x + 17, line)
                if picker_colors:
                    ink = review.get_style_at(costs.x + 2, line).color
                    assert ink
                    assert ink.get_truecolor().hex == picker_colors["quiet"]
            allowed = review.get_style_at(*caption_cell(summary, "Allowed now", costs))
            assert allowed.bold
            if picker_colors:
                assert allowed.color
                assert allowed.color.get_truecolor().hex == picker_colors["good"]
            assert "Disk free: unknown" in initial
            assert "Direct · rechecked at execution" in initial
            assert "Build Radiance  v2.10.1" in initial
            assert "linux/amd64 · gfx1201" in initial
            assert "daemon-a" in initial
            assert "Disk use may be higher. No model will start or run tests." in initial
            assert "Enter Approve" not in initial
            assert "Warning: For an installed runtime" not in initial
            assert "Approve build" in initial
            assert "Esc Back" in initial

            gaps = review_gaps(summary, size[0])
            if mode == "mono":
                back_button = review.query_one("#review-back")
                point = caption_cell(summary, "Esc", back_button.region)
                assert review.get_style_at(*point).reverse
                cell = caption_cell(summary, "Approve", approve.content_region)
                style = review.get_style_at(*cell)
                assert style.bold
                assert not style.reverse
            else:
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

            # The gallery shows approval after navigation, not the initial safe focus.
            await pilot.press("tab")
            assert app.focused is approve
            focused = capture("B02-focused")
            footer = screen_text(focused).strip().splitlines()[-1]
            assert "Enter Approve build" in footer
            assert "only" not in footer
            assert ">" not in footer
            if picker_colors:
                for key in ("Esc", "s", "Ctrl+O", "?"):
                    region = (
                        review.query_one("#review-expand").region
                        if key == "s"
                        else review.bar.region
                    )
                    point = caption_cell(focused, key, region)
                    key_style = review.get_style_at(*point)
                    assert key_style.bold
                    assert key_style.color
                    assert key_style.color.get_truecolor().hex == picker_colors["key"]
            await pilot.press("shift+tab")
            assert app.focused is review.query_one("#review-back")
            assert "Enter Approve" not in rendered(app)
            await pilot.press("s")
            assert app.screen is review
            assert detail_panel.display
            assert app.focused is review.query_one("#review-expand")
            assert app.screen is review
            assert review.receipt is None
            assert not backend.jobs.recent()
            assert not approve.display
            assert "Read only" in rendered(app)
            details = capture("B03")
            detail_text = screen_text(details)
            assert "s Hide details" in detail_text
            assert "Technical details  ·  build inputs" in detail_text
            assert "Read only. Return to the review to approve." in detail_text
            assert "Docker    daemon-a · linux/amd64" in detail_text
            assert "Context   Verified package · worker resolves path and labels" in detail_text
            flags = "--quiet --pull=false --platform=linux/amd64 --network=none"
            assert f"Flags     {flags}" in detail_text
            assert flags not in initial
            assert "Download  unknown" in detail_text
            assert "171798694583 B" in detail_text
            region = app.screen.find_widget(detail_panel).visible_region
            evidence = visible_evidence(details, region)
            if not evidence:
                gaps.append("B03: explicit Details does not bring technical evidence into view")
            if release.runtime.bundle not in evidence:
                gaps.append("B03: the exact bundle digest is not visible in Details")
            if base_digest not in evidence:
                gaps.append("B03: the exact pinned-base digest is not visible in Details")
            await pilot.press("shift+tab", "shift+tab")
            assert app.focused is review.viewport
            await pilot.press("enter", "pagedown")
            assert review.viewport.scroll_y > 0
            assert not approve.display
            assert review.receipt is None
            assert not backend.jobs.recent()
            await pilot.press("escape")
            assert app.screen is review
            assert not detail_panel.display
            assert app.focused is review.query_one("#review-back")
            assert await pilot.click("#review-expand")
            assert detail_panel.display
            assert not approve.display
            assert review.viewport.scroll_y == 0
            assert release.runtime.bundle in rendered(app)
            assert await pilot.click("#review-back")
            assert not detail_panel.display
            await pilot.press("escape", "escape")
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
            back = build.screen.query_one("#review-back")
            assert build.focused is back
            live_svg = capture("B07", build)
            live = check_bar(build, snapshot=live_svg)
            assert_panel_rows(
                live_svg,
                build.screen.region,
                "Build steps",
                ("Register package", "Download base", "Build image"),
                stride,
            )
            assert_panel_rows(
                live_svg,
                build.screen.region,
                "Downloading the pinned base",
                ("1 of 3 steps complete", "Transfer size unknown"),
                stride,
            )
            assert "Transfer size unknown" in live
            assert "1 of 3 steps complete" in live
            assert "Build steps" in live
            assert "View installation" not in live
            if size == (120, 30) and mode == "dark":
                for height, expected_stride in ((29, 1), (30, 2)):
                    await pilot.resize_terminal(120, height)
                    assert_panel_rows(
                        build.export_screenshot(),
                        build.screen.region,
                        "Build steps",
                        ("Register package", "Download base", "Build image"),
                        expected_stride,
                    )
                    assert build.focused is back
            finish.set()
            await task
            await wait_until(pilot, lambda: "Succeeded" in rendered(build), "build receipt")
            assert build.focused is back
            done_svg = capture("B08", build)
            done = check_bar(build, snapshot=done_svg)
            assert_panel_rows(
                done_svg,
                build.screen.region,
                "Build completed on",
                ("3 of 3 steps complete", "No model was started or tested."),
                stride,
            )
            assert "3 of 3 steps complete" in done
            assert "No model was started or tested." in done
            assert "i View installation" in done
            assert "j View job" in done
        print(f"Proposal C {size[0]}x{size[1]} {mode}; evidence: {artifacts}")
        deck = load_screens(DESIGN / "screens.toml")
        for key in FIXTURES:
            name = "B02-focused" if key == "B02" else key
            painted = json.loads((artifacts / f"{name}.json").read_text())
            expected = contract(render(deck[key], *size))
            expected = launcher_contract(key, expected, mono=mode == "mono", store=catalog.store)
            (artifacts / f"{name}.launcher.json").write_text(json.dumps(expected), encoding="utf-8")
            differences = compare(expected, painted, mono=mode == "mono")
            for role, message in differences.items():
                gaps.append(f"{key} {role}: {message}")
        if gaps:
            pytest.fail("\n".join(gaps), pytrace=False)

    asyncio.run(exercise())
    assert not backend.jobs.recent()
    assert not external.effects
