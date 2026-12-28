"""Protect the visual audit independently of any production screenshot baseline."""

from pathlib import Path

import pytest

from scripts.ui_preview import load_screens
from scripts.ui_preview.contract import Contract, contract
from scripts.ui_preview.layout import render
from scripts.ui_preview.review import DESIGN
from tests.tui.reviews.visual import compare, panel_boxes
from tests.tui.reviews.visual_report import report

pytestmark = pytest.mark.policy


def test_launcher_contract_requires_inline_selection_without_changing_the_reference() -> None:
    from tests.tui.reviews.launcher_contract import launcher_contract

    reference = contract(render(load_screens(DESIGN / "screens.toml")["B01"], 120, 30))

    expected = launcher_contract("B01", reference, mono=False, store="store")

    assert reference["roles"]["badge"][0][-1] == "2 matches"
    assert expected["panels"] == [(4, 4, 112, 13), (4, 20, 112, 7)]
    assert expected["roles"]["current"] == [(22, 0, 10, "Runtimes")]
    assert expected["roles"]["badge"] == [(105, 2, 11, "1 release")]
    assert expected["roles"]["focus"] == [(6, 9, 108, "Radiance v2.10.1 Available")]
    assert expected["roles"]["caption"] == [(4, 18, 38, "Build requirements   Radiance  v2.10.1")]
    assert "idle" not in expected["roles"]
    assert "key" not in expected["roles"]
    assert "2 matches" not in str(expected["roles"])
    assert "badge" in compare(expected, reference)


def test_compare_rejects_a_reversed_gutter_when_the_storage_field_has_focus() -> None:
    from tests.tui.reviews.launcher_contract import launcher_contract

    reference = contract(render(load_screens(DESIGN / "screens.toml")["X04N"], 80, 24))
    expected = launcher_contract("X04N", reference, mono=True, store="")
    roles = {**expected["roles"], "focus": [(4, 8, 73, "/lab/models")]}

    gaps = compare(expected, {**expected, "roles": roles}, mono=True)

    assert set(gaps) == {"focus"}
    assert "caption" not in expected["roles"]
    assert not expected["panels"]


def test_compare_reports_a_centered_dialog_despite_matching_headings() -> None:
    frame = render(load_screens(DESIGN / "screens.toml")["B02"], 120, 30)
    expected = contract(frame)
    actual: Contract = {**expected, "panels": [(15, 3, 90, 24)]}

    gaps = compare(expected, actual)

    assert "panels" in gaps
    assert "caption" not in gaps


def test_compare_tolerates_one_cell_in_panels_but_not_a_shifted_footer() -> None:
    expected = contract(render(load_screens(DESIGN / "screens.toml")["B02"], 120, 30))
    roles = {**expected["roles"], "bar": [(0, 0, 120, ""), (0, 26, 120, "")]}
    actual: Contract = {**expected, "panels": [(5, 6, 54, 9), (62, 6, 54, 9)], "roles": roles}

    gaps = compare(expected, actual)

    assert set(gaps) == {"bar"}


def test_compare_requires_primary_and_focus_independently_when_both_are_on_one_action() -> None:
    expected = contract(render(load_screens(DESIGN / "screens.toml")["B02"], 80, 24))
    roles = expected["roles"].copy()
    del roles["primary"]

    gaps = compare(expected, {**expected, "roles": roles})

    assert set(gaps) == {"primary"}


def test_panel_boxes_separate_columns_and_stacked_surfaces_with_canvas_gaps() -> None:
    rows = [".###.###.", ".###.###.", ".........", ".#######."]

    boxes = panel_boxes(rows)

    assert boxes == [(1, 0, 3, 2), (5, 0, 3, 2), (1, 3, 7, 1)]


def test_report_preserves_geometry_after_json_round_trip(tmp_path: Path) -> None:
    import json

    from scripts.ui_preview import SIZES
    from tests.tui.reviews.visual import FIXTURES
    from tests.tui.reviews.visual_report import MODES

    sheets = load_screens(DESIGN / "screens.toml")
    for width, height in SIZES.items():
        for mode in MODES:
            case = tmp_path / f"{width}x{height}-{mode}"
            case.mkdir()
            for key in (*FIXTURES, "B02-focused"):
                frame = render(sheets[key.removesuffix("-focused")], width, height)
                (case / f"{key}.json").write_text(json.dumps(contract(frame)))
                (case / f"{key}.launcher.json").write_text(json.dumps(contract(frame)))
                (case / f"{key}.svg").write_text(
                    '<svg viewBox="0 0 100 100"><clipPath id="test-clip-terminal">'
                    '<rect width="80" height="24"/></clipPath>'
                    '<g transform="translate(0,0)" clip-path="url(#test-clip-terminal)"/></svg>'
                )

    failures = report(tmp_path, tmp_path / "result", "revision")

    assert failures == 0
    html = (tmp_path / "result/index.html").read_text()
    assert html.count("data:image/svg+xml;base64,") == 108
    assert html.count("Optional keyboard focus on Build") == 9
    assert "Initial safe Back focus" not in html
    assert 'id="X04N-120-light"' in html
    assert "Supplemental · Launcher X04N" in html
    assert "Proposal C · 901394a000f6" in html
    assert 'id="X12-80-dark"' in html
    assert 'id="X13-160-mono"' in html
    assert 'id="B03-80-dark"' in html
    assert 'id="B07-80-dark"' in html
    assert 'id="B08-160-mono"' in html
    assert 'id="B02-80-dark"' in html
    packet = json.loads((tmp_path / "result/comparison.json").read_text())
    assert packet["frames"]["B01-80-dark"]["launcher_gaps"] == {}

    case = tmp_path / "80x24-dark"
    actual = json.loads((case / "B01.json").read_text())
    actual["roles"]["badge"][0][3] = "1 match"
    (case / "B01.json").write_text(json.dumps(actual))
    with pytest.raises(ValueError, match="Launcher contract failed: B01-80-dark"):
        report(tmp_path, tmp_path / "result", "revision")
    (case / "B01.launcher.json").write_text(json.dumps(actual))

    assert report(tmp_path, tmp_path / "result", "revision") == 1
    packet = json.loads((tmp_path / "result/comparison.json").read_text())
    picker = packet["frames"]["B01-80-dark"]
    assert set(picker["gaps"]) == {"badge"}
    assert picker["launcher_gaps"] == {}
    assert picker["expected"] != picker["launcher_expected"]

    decision = json.loads((case / "B02.json").read_text())
    decision["roles"]["primary"][0][3] = "Build a different release"
    (case / "B02.json").write_text(json.dumps(decision))
    with pytest.raises(ValueError, match="Launcher contract failed: B02-80-dark"):
        report(tmp_path, tmp_path / "result", "revision")


def test_compare_ignores_color_surfaces_but_requires_mono_cues_without_color() -> None:
    expected = contract(render(load_screens(DESIGN / "screens.toml")["B00"], 80, 24))
    roles = expected["roles"].copy()
    del roles["focus"]
    del roles["caption"]

    gaps = compare(expected, {**expected, "roles": roles, "panels": []}, mono=True)

    assert set(gaps) == {"focus"}


@pytest.mark.parametrize(
    ("key", "role", "wrong"),
    [
        ("X12C", "focus", "Esc Quit"),
        ("B02", "primary", "Do not approve build"),
        ("B02", "title", "Delete Radiance"),
        ("B02", "badge", "Succeeded"),
        ("B02", "caption", "Logs"),
        ("B01", "badge", "1 match"),
        ("B02", "caption", "Changes on daemon-a"),
        ("B02", "primary", "Approve build"),
        ("X12C", "bar", "Esc Quit   Stay"),
        ("B07", "hint", "Quit now"),
    ],
)
def test_compare_rejects_wrong_semantics_at_the_right_position(
    key: str, role: str, wrong: str
) -> None:
    frame = contract(render(load_screens(DESIGN / "screens.toml")[key], 80, 24))
    roles = frame["roles"].copy()
    first, *rest = roles[role]
    roles[role] = [(*first[:3], wrong), *rest]

    gaps = compare(frame, {**frame, "roles": roles})

    assert set(gaps) == {role}


@pytest.mark.parametrize("role", ["current", "focus", "primary"])
def test_compare_reports_narrow_emphasis_when_label_and_position_match(role: str) -> None:
    frame = contract(render(load_screens(DESIGN / "screens.toml")["B02"], 80, 24))
    x, y, width, label = frame["roles"][role][0]
    roles = {**frame["roles"], role: [(x, y, width - 3, label)]}

    gaps = compare(frame, {**frame, "roles": roles}, mono=True)

    assert set(gaps) == {role}


@pytest.mark.parametrize("mono", [False, True])
def test_measure_distinguishes_focused_primary_from_decorative_underline(mono: bool) -> None:
    from unittest.mock import Mock

    from rich.style import Style
    from textual.screen import Screen

    from tests.tui.reviews.test_proposal_c import reference_palette
    from tests.tui.reviews.visual import measure

    palette = reference_palette("dark")
    screen = Mock(spec=Screen)
    screen.size = (24, 5)
    screen.focused.region.contains.side_effect = lambda x, y: y == 4
    action = "> Approve build"
    normal = Style(bgcolor=palette["bg"])
    primary = Style(bgcolor=palette["accent"], reverse=mono)

    def style_at(x: int, y: int) -> Style:
        if y == 4 and x < len(action):
            return primary
        return Style(underline=True) if y == 1 else normal

    screen.get_style_at.side_effect = style_at
    runs = [(0, 0, "not a bar"), (1, 1, "Caption"), (0, 4, action)]

    actual = measure(screen, runs, palette, mono=mono)

    assert actual["roles"]["focus"] == [(0, 4, len(action), action)]
    assert actual["roles"]["primary"] == actual["roles"]["focus"]
    if mono:
        assert actual["roles"]["bar"] == [(0, 4, 24, action)]
    else:
        assert "bar" not in actual["roles"]


def test_report_refuses_partial_evidence_when_a_capture_is_missing(tmp_path: Path) -> None:
    with pytest.raises(ValueError, match="Missing"):
        report(tmp_path, tmp_path / "result", "revision")
