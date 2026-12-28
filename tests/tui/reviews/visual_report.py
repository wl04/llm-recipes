"""Run the mounted audit and publish a local, offline comparison packet."""

import argparse
import base64
import json
import re
import subprocess
import sys
from hashlib import sha256
from html import escape
from pathlib import Path
from tempfile import TemporaryDirectory
from xml.etree import ElementTree

from scripts.ui_preview import SIZES, load_screens
from scripts.ui_preview.contract import Contract, contract
from scripts.ui_preview.layout import render
from scripts.ui_preview.review import DESIGN, TEMPLATES
from tests.tui.reviews.visual import FIXTURES, compare

ROOT = DESIGN.parents[2]
REVISION = "901394a000f61095bce5141046cb04d41f490694"
MODES = ("dark", "light", "mono")


def image(svg: str) -> str:
    """Crop Rich's window decorations and use local fonts only."""
    svg = re.sub(r"@font-face\s*\{[^}]*\}", "", svg)
    svg = svg.replace("Fira Code, monospace", "DejaVu Sans Mono, monospace")
    if re.search(r"(?:url\(|href=)[\s'\"]*https?://", svg):
        raise ValueError("External SVG resource")
    root = ElementTree.fromstring(svg)
    clips = root.findall(".//{*}clipPath")
    clip = next(c for c in clips if c.get("id", "").endswith("-clip-terminal"))
    group = root.find(f".//{{*}}g[@clip-path='url(#{clip.attrib['id']})']")
    if group is None:
        raise ValueError("Missing terminal viewport")
    x, y = group.attrib["transform"].removeprefix("translate(").removesuffix(")").split(",")
    box = f"{x} {y} {clip[0].attrib['width']} {clip[0].attrib['height']}"
    cropped = re.sub('viewBox="[^"]+"', f'viewBox="{box}"', svg, count=1)
    return base64.b64encode(cropped.encode()).decode("ascii")


def report(source: Path, destination: Path, revision: str) -> int:
    """Reject incomplete matrices. Return the number of frames with visual gaps."""
    sheets = load_screens(DESIGN / "screens.toml")
    css = (TEMPLATES / "terminal.css").read_text()
    # The storage proposal is supplemental; never label a changed gallery as the pinned design.
    baseline = "".join(
        render(sheets[key], width, height).html
        for key in sorted(FIXTURES.keys() - {"X04N"})
        for width, height in SIZES.items()
    )
    digest = "2e69ee613c3147c76f8e5e132ef04bb16496831bbe4cbf5a821abae2db48be5f"
    if sha256((css + baseline).encode()).hexdigest() != digest:
        raise ValueError(f"Reference markup or palette differs from {REVISION}")
    sections = []
    links = []
    results = {}
    failures = 0
    for key, fixture in FIXTURES.items():
        reference = "Launcher X04N" if key == "X04N" else REVISION
        label = f"Proposal C · {REVISION[:12]}" if key != "X04N" else f"Supplemental · {reference}"
        for width, height in SIZES.items():
            frame = render(sheets[key], width, height)
            expected = contract(frame)
            for mode in MODES:
                name = f"{key}-{width}-{mode}"
                paths = list(source.rglob(f"{width}x{height}-{mode}/{key}.json"))
                if len(paths) != 1 or not paths[0].with_suffix(".svg").is_file():
                    raise ValueError(f"Missing or duplicate capture: {name}")
                path = paths[0]
                alternate = ""
                if key == "B02":
                    focused = path.with_name("B02-focused.json")
                    if not focused.is_file() or not focused.with_suffix(".svg").is_file():
                        raise ValueError(f"Missing post-navigation capture: {name}")
                    action = image(focused.with_suffix(".svg").read_text())
                    alternate = (
                        "<details><summary>Optional keyboard focus on Build</summary>"
                        f'<img alt="Build action" src="data:image/svg+xml;base64,{action}">'
                        "</details>"
                    )
                actual: Contract = json.loads(path.read_text())
                gaps = compare(expected, actual, mono=mode == "mono")
                launcher_path = path.with_suffix(".launcher.json")
                if not launcher_path.is_file():
                    raise ValueError(f"Missing launcher contract: {name}")
                launcher: Contract = json.loads(launcher_path.read_text())
                launcher_gaps = compare(launcher, actual, mono=mode == "mono")
                if launcher_gaps:
                    raise ValueError(f"Launcher contract failed: {name}: {launcher_gaps}")
                failures += bool(gaps)
                results[name] = {
                    "reference": reference,
                    "fixture": fixture,
                    "frame_sha256": sha256(frame.html.encode()).hexdigest(),
                    "expected": expected,
                    "observed": actual,
                    "gaps": gaps,
                    "launcher_expected": launcher,
                    "launcher_gaps": launcher_gaps,
                }
                svg = image(path.with_suffix(".svg").read_text())
                items = "".join(
                    f"<li><b>{role}</b>: {escape(message)}</li>" for role, message in gaps.items()
                )
                links.append(f'<a href="#{name}">{name} ({len(gaps)})</a>')
                sections.append(
                    f'<section id="{name}"><h2>{name} · {width}&times;{height} · '
                    f"{len(gaps)} reference differences · Launcher checks passed "
                    f'<a href="#top">Index</a></h2><p>{escape(fixture)}</p>'
                    f"<article><div>{label}"
                    f'<pre class="{mode}" style="font-size:{100 / (width * 0.6021)}cqw">'
                    f"{frame.html}</pre></div><div>Mounted · {escape(revision)}"
                    f'<img alt="{name}" src="data:image/svg+xml;base64,{svg}"></div></article>'
                    f"{alternate}<ul>{items}</ul></section>"
                )
    destination.mkdir(parents=True, exist_ok=True)
    packet = {"production": revision, "frames": results}
    (destination / "comparison.json").write_text(json.dumps(packet, indent=2) + "\n")
    template = Path(__file__).with_name("comparison.html").read_text()
    page = template.replace("/* PALETTE */", css).replace("<!-- LINKS -->", " ".join(links))
    (destination / "index.html").write_text(page.replace("<!-- PAIRS -->", "".join(sections)))
    return failures


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--strict", action="store_true", help="Fail on any visual gap")
    args = parser.parse_args()
    revision = subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=ROOT, text=True).strip()
    if subprocess.check_output(["git", "status", "--porcelain"], cwd=ROOT):
        revision += " + local edits"
    destination = ROOT / "dist/proposal-c"
    with TemporaryDirectory() as folder:
        source = Path(folder) / "cases"
        subprocess.run(
            [
                sys.executable,
                "-m",
                "pytest",
                "-q",
                "tests/tui/reviews/test_proposal_c.py",
                f"--basetemp={source}",
            ],
            cwd=ROOT,
            check=True,
        )
        failures = report(source, destination, revision)
    print(f"{failures} frames with visual gaps. {(destination / 'index.html').as_uri()}")
    return int(args.strict and failures > 0)


if __name__ == "__main__":
    raise SystemExit(main())
