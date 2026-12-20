"""Exercise the design kit without Chrome, Docker, model files or a launcher installation."""

import json
import re
from hashlib import sha256
from html import unescape
from pathlib import Path

import pytest

from scripts.ui_preview import generate, load_screens
from scripts.ui_preview.layout import render


@pytest.fixture(scope="module")
def preview(tmp_path_factory: pytest.TempPathFactory) -> Path:
    destination = tmp_path_factory.mktemp("preview") / "site"
    generate(destination)
    return destination


def test_export_renders_only_the_overview_when_requested(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from scripts.ui_preview.__main__ import main

    calls: list[list[str]] = []

    def capture(command: list[str], *, check: bool, timeout: int) -> None:
        assert check
        assert timeout > 0
        calls.append(command)

    monkeypatch.setattr("subprocess.run", capture)
    monkeypatch.setattr("sys.argv", ["ui_preview", "--export"])
    main(tmp_path)

    (command,) = calls
    assert command[-1] == (tmp_path / "overview.html").as_uri()
    assert f"--screenshot={tmp_path / 'overview.png'}" in command
    assert not any(arg.startswith("--print-to-") for arg in command)


def test_generate_links_all_offline_views_without_a_browser(preview: Path) -> None:
    assert {file.name for file in preview.iterdir()} == {
        "index.html",
        "launch.html",
        "overview.html",
        "frames.txt",
        "contracts.json",
        "matrix.html",
        "matrix.json",
        "roadmap.html",
    }
    for page in preview.glob("*.html"):
        text = page.read_text()
        assert ".pdf" not in text.lower()
        assert "<script src=" not in text
        for link in re.findall(r'href="([^"#]+)', text):
            if not link.startswith("https://"):
                assert (preview / link.partition("?")[0]).is_file(), (page, link)
    assert "Demo hardware" in (preview / "launch.html").read_text()
    assert "/* DEMO_JS */" not in (preview / "launch.html").read_text()


@pytest.mark.parametrize(
    ("actions", "title", "reason"),
    [
        ("Enter Save", "Draft", "focus"),
        ("^Enter Save|^Esc Back", "Draft", "focus"),
        ("!^Enter Save|!Esc Back", "Draft", "primary"),
        ("^Enter Save", "X" * 80, "overflow"),
    ],
)
def test_render_rejects_ambiguous_or_clipped_screens_with_context(
    actions: str, title: str, reason: str
) -> None:
    from dataclasses import replace

    path = Path(__file__).resolve().parents[1] / "docs/ui/design/screens.toml"
    sheet = replace(load_screens(path)["L00"], target=title, actions=actions)

    with pytest.raises(ValueError, match=f"L00 at 80 columns: .*{reason}"):
        render(sheet, 80, 24)


def test_matrix_reports_partial_coverage_without_a_design_gate(preview: Path) -> None:
    packet = json.loads((preview / "matrix.json").read_text())
    matrix = (preview / "matrix.html").read_text()

    assert packet["status"] == "Implementation baseline"
    assert "Partial" in matrix
    assert "Resolve missing MVP states before design approval" not in matrix


def test_matrix_distinguishes_audit_links_from_live_routes_in_preview(preview: Path) -> None:
    page = (preview / "matrix.html").read_text()

    assert "Available today" not in page
    assert "Historical audit" in page
    assert "/blob/main/docs/ui/actions.md" in page
    assert "/blob/main/docs/ui/navigation.md" in page
    source = "c92671e57377c69a53ca03953a220948f3044edd"
    assert f"/blob/{source}/src/llm_recipes/tui/storage.py#L131" in page


def test_gallery_orders_foundation_screens_by_feature_without_duplicate_pins(preview: Path) -> None:
    gallery = (preview / "index.html").read_text()
    packet = json.loads((preview / "matrix.json").read_text())
    groups = [item for item in packet["features"] if item["phase"] == "Foundation"]

    assert 'href="index.html?foundation"' in (preview / "matrix.html").read_text()
    route = json.loads(gallery.split('id="foundation">')[1].split("</script>")[0])

    assert list(route) == list(dict.fromkeys(pin for item in groups for pin in item["pins"]))
    assert list(dict.fromkeys(route.values())) == [item["title"] for item in groups]
    assert set(route) <= {key for key, item in packet["designs"].items() if item["scope"] == "MVP"}


def compact_frame(preview: Path, key: str) -> str:
    frames = (preview / "frames.txt").read_text()
    return "\n".join(frames.split(f"{key}   80x24   ")[1].splitlines()[1:25])


def test_gallery_hides_workspace_shortcuts_when_an_overlay_covers_the_shell(preview: Path) -> None:
    assert "Alt" in compact_frame(preview, "W01")
    assert "Alt" not in compact_frame(preview, "X01")
    assert "Ctrl+Q" in compact_frame(preview, "X10")
    assert "Alt" not in compact_frame(preview, "X10")


def test_import_keeps_back_focused_when_the_receipt_arrives(preview: Path) -> None:
    submitting = compact_frame(preview, "I05P")
    accepted = compact_frame(preview, "I06")

    assert ">Esc Back" in submitting
    assert "View job" not in submitting
    assert ">Esc Back" in accepted
    assert "View job" in accepted


def test_build_offers_cancellation_only_in_more_while_running(preview: Path) -> None:
    for key in ("B07", "B07D"):
        assert "Cancel job" not in compact_frame(preview, key)
        assert "More" in compact_frame(preview, key)
    for key in ("X01", "X01D"):
        assert compact_frame(preview, key).count("Cancel job") == 1


def test_gallery_preserves_cells_and_one_focus_for_every_pinned_state(preview: Path) -> None:
    gallery = (preview / "index.html").read_text()
    packet = json.loads((preview / "matrix.json").read_text())
    sizes = {80: 24, 120: 30, 160: 45}
    grids = re.findall(r'<pre id="C-(\w+)-(\d+)" hidden>(.*?)</pre>', gallery, re.S)

    expected = {(key, w) for key in packet["designs"] for w in sizes}
    assert expected
    assert len(grids) == len(expected)
    for key, columns, markup in grids:
        width = int(columns)
        expected.remove((key, width))
        lines = unescape(re.sub("<[^>]*>", "", markup)).splitlines()
        assert [len(line) for line in lines] == [width] * sizes[width], key
        assert markup.count('class="focus') == 1, key


def test_generate_exports_panel_and_action_geometry_for_build_review(preview: Path) -> None:
    contracts = json.loads((preview / "contracts.json").read_text())

    frame = contracts["C-B02-120"]

    assert frame["size"] == [120, 30]
    assert frame["panels"] == [[4, 5, 54, 9], [61, 5, 54, 9]]
    assert frame["roles"]["current"][0][3] == "Runtimes"
    assert frame["roles"]["badge"][0][3] == "Review"
    assert frame["roles"]["primary"][0][1] == 29
    assert frame["roles"]["focus"] == frame["roles"]["primary"]
    assert contracts["C-B02-80"]["panels"] == [[2, 5, 76, 7], [2, 13, 76, 7]]


def test_generate_separates_new_store_from_unreadable_store(preview: Path) -> None:
    contracts = json.loads((preview / "contracts.json").read_text())

    setup = contracts["C-X04N-80"]["roles"]

    assert "current" not in setup
    assert setup["focus"][0][3] == "/lab/models"
    assert setup["primary"][0][3] == "Ctrl+S Initialize"
    assert "Cancel" in compact_frame(preview, "X04N")
    assert "Initialize" not in compact_frame(preview, "X04")


def test_matrix_binds_screens_actions_and_files_to_the_review_packet(preview: Path) -> None:
    packet = json.loads((preview / "matrix.json").read_text())
    page = (preview / "matrix.html").read_text()
    features = packet["features"]
    pins = {pin for feature in features for pin in feature["pins"]}
    actions = [action for feature in features for action in feature["actions"]]
    # Freeze the reviewed action inventory independently of future production changes.
    digest = sha256("\n".join(sorted(actions)).encode()).hexdigest()

    assert set(packet["designs"]) == pins
    assert packet["source"] == "c92671e57377c69a53ca03953a220948f3044edd"
    assert digest == "5ed217adee007b79804c106e5c3b977bd6f12fbe360a2b54f4652c1dea2e53e7"
    for feature in features:
        assert feature["pins"] or feature["missing"]
        if feature["missing"]:
            assert feature["gate"] == "Hold"
        for key in feature["pins"]:
            assert f'href="index.html#{key}-120-dark"' in page
    assert set(packet["sha256"]) == {file.name for file in preview.iterdir()} - {"matrix.json"}
    for name, digest in packet["sha256"].items():
        assert sha256((preview / name).read_bytes()).hexdigest() == digest


def test_roadmap_requires_both_mvp_paths_without_optional_improvements(preview: Path) -> None:
    packet = json.loads((preview / "matrix.json").read_text())
    features = {item["id"]: item for item in packet["features"]}
    route = {key for key, item in features.items() if item["mvp_route"]}
    scheduled = [key for step in packet["roadmap"]["iterations"] for key in step["rows"]]

    assert {"HOME", "SHELL", "BAR", "DEVICE", "IMPORT", "PREP", "START", "CLIENT"} <= route
    assert {"BENCH", "REPORT"} <= route
    assert features["BENCH"]["phase"] == features["REPORT"]["phase"] == "MVP"
    assert not route & {"PATH", "NETWORK", "SOURCE"}
    assert sorted(scheduled) == sorted(features)
    assert "BetterBench" in (preview / "roadmap.html").read_text()


def test_matrix_separates_required_controls_from_later_conveniences(preview: Path) -> None:
    packet = json.loads((preview / "matrix.json").read_text())
    rows = {item["id"]: item for item in packet["features"]}
    page = (preview / "matrix.html").read_text()

    for item in rows.values():
        assert bool(item["mvp"]) == item["mvp_route"], item["id"]
        assert item["mvp"] or item["post_mvp"], item["id"]
        assert item["mvp_route"] == (item["phase"] != "Post-MVP")
    assert "typed" in rows["IMPORT"]["mvp"].lower()
    assert "I01" in rows["IMPORT"]["pins"]
    assert "browser" in rows["PATH"]["post_mvp"].lower()
    assert "Quick" in rows["BENCH"]["mvp"]
    assert "Full" in rows["BENCH"]["mvp"]
    assert "verified" in rows["REPORT"]["mvp"]
    assert "analytics" in rows["REPORT"]["post_mvp"]
    assert "Post-MVP" in page


def test_start_requires_a_missing_pin_blocker_without_the_post_mvp_editor(preview: Path) -> None:
    packet = json.loads((preview / "matrix.json").read_text())
    rows = {item["id"]: item for item in packet["features"]}

    assert rows["START"]["gate"] == "Hold"
    assert "saved installation" in rows["START"]["missing"]
    assert not rows["PIN"]["mvp_route"]
    assert packet["designs"]["P10A"]["scope"] == "Post-MVP"


def test_gallery_distinguishes_typed_import_from_future_controls(preview: Path) -> None:
    designs = json.loads((preview / "matrix.json").read_text())["designs"]
    frames = (preview / "frames.txt").read_text()

    assert designs["I01"]["scope"] == "MVP"
    assert designs["X03"]["scope"] == "Post-MVP"
    assert designs["P10"]["scope"] == "Post-MVP"
    assert designs["N05"]["scope"] == "MVP"
    assert "Browse" not in frames.split("I01   80x24")[1].split("I02   80x24")[0]
