"""Audit Proposal C against the cells painted by the production launcher."""

import asyncio
import json
import re
from collections.abc import Iterator
from pathlib import Path
from xml.etree import ElementTree

import pytest
from rich.cells import cell_len
from textual.geometry import Region

from llm_recipes.bootstrap import launcher
from llm_recipes.tui.components.bar import ActionBar
from llm_recipes.tui.reviews.view import ReviewScreen
from tests.instances.external import External, Hardware
from tests.tui.profiles.test_editor import ui
from tests.tui.shell.test_shell import BREAKPOINTS, PRINCIPAL, check_bar, rendered, screen_text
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
        "download estimate": ("download:", "transfer:"),
        "Docker access": ("allowed now", "access: direct"),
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
    summary = review.query_one("#review-summary").content_region
    actions = review.query_one(ActionBar).content_region
    back = review.query_one("#review-back").content_region
    approve = review.query_one("#review-build").content_region
    samples = {
        "canvas": ("bg", (0, 0), False),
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
        <text x="{cost_x}" y="{cost_y + 18}">Disk peak: 160 GiB</text>
        <text x="{cost_x}" y="{cost_y + 36}">Download: size unknown</text>
        <text x="{cost_x}" y="{cost_y + 54}">Docker: Allowed now</text>
    </svg>'''

    gaps = review_gaps(svg, columns)

    assert gaps == expected


@pytest.mark.layout
@pytest.mark.parametrize("size", [*PRINCIPAL, *BREAKPOINTS])
@pytest.mark.parametrize("mode", ["dark", "light", "mono"])
def test_build_review_reports_visual_conformance_for_an_uncached_base(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    pytestconfig: pytest.Config,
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

    async def exercise() -> list[str]:
        artifacts = tmp_path / f"{size[0]}x{size[1]}-{mode}"
        artifacts.mkdir()
        async with app.run_test(size=size) as pilot:
            await wait_until(pilot, lambda: app.focused is app.first_use, "first use")
            await pilot.press("enter")
            await wait_until(
                pilot, lambda: "Pinned base download required" in rendered(app), "uncached plan"
            )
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
            summary = app.export_screenshot(title="B02 / uncached packaged runtime")
            (artifacts / "B02.svg").write_text(summary, encoding="utf-8")
            initial = check_bar(app, snapshot=summary)
            assert release.runtime.release in initial
            assert "Approve build" in initial
            assert "Esc Back" in initial

            gaps = review_gaps(summary, size[0])
            if mode == "mono":
                if "> Esc Back" not in initial:
                    gaps.append("B02: safe exit focus is not marked without color")
                cell = caption_cell(summary, "Approve", approve.content_region)
                style = review.get_style_at(*cell)
                if not (style.underline or style.reverse):
                    gaps.append("B02: primary action lacks a non-color emphasis cue")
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

            await pilot.press("s")
            assert app.screen is review
            assert detail_panel.display
            details = app.export_screenshot(title="B03 / explicit build details")
            (artifacts / "B03.svg").write_text(details, encoding="utf-8")
            region = app.screen.find_widget(detail_panel).visible_region
            evidence = visible_evidence(details, region)
            if not evidence:
                gaps.append("B03: explicit Details does not bring technical evidence into view")
            if release.runtime.bundle not in evidence:
                gaps.append("B03: the exact bundle digest is not visible in Details")
            if base_digest not in evidence:
                gaps.append("B03: the exact pinned-base digest is not visible in Details")
            if approve.display and not approve.disabled:
                gaps.append("B03: approval is available while viewing read-only Details")
            await pilot.press("s")
            assert not detail_panel.display
        print(f"Proposal C {size[0]}x{size[1]} {mode}; evidence: {artifacts}")
        for gap in gaps:
            print(gap)
        return gaps

    gaps = asyncio.run(exercise())
    assert not backend.jobs.recent()
    assert not external.effects
    if gaps and pytestconfig.getoption("proposal_c"):
        pytest.fail("\n".join(gaps), pytrace=False)
