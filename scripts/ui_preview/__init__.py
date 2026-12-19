"""Generate offline review pages from synthetic launcher screens."""

import json
import re
import tomllib
from html import escape
from pathlib import Path

from .contract import contract
from .layout import Line, Panel, Sheet, render
from .review import DESIGN, TEMPLATES, add_review, load_review, screen_scope

SIZES = {80: 24, 120: 30, 160: 45}
OVERVIEW = {
    "P00": "dark",
    "P01": "light",
    "P04": "dark",
    "P06": "light",
    "L01": "light",
    "L05": "dark",
}


def load_screens(path: Path) -> dict[str, Sheet]:
    """Keep the declared journey order and resolve links across journeys."""
    deck: dict[str, Sheet] = {}
    for group, screens in tomllib.loads(path.read_text()).items():
        for key, screen in screens.items():
            if key in deck or not re.fullmatch(r"[A-Z][A-Z0-9]+", key):
                raise ValueError(f"Duplicate or invalid screen ID: {key}")
            panels = []
            for block in screen.pop("panels"):
                rows = tuple(
                    row if isinstance(row, str) else Line(**row) for row in block.pop("rows")
                )
                panels.append(Panel(rows=rows, **block))
            deck[key] = Sheet(key=key, group=group, panels=tuple(panels), **screen)
    for sheet in deck.values():
        if unknown := set(sheet.related.split()) - deck.keys():
            raise ValueError(f"{sheet.key}: unknown related screens {sorted(unknown)}")
    return deck


def generate(destination: Path) -> None:
    """Write the review packet without running the launcher or a browser."""
    deck = load_screens(DESIGN / "screens.toml")
    source, features, plan = load_review(deck)
    foundation: dict[str, str] = {}
    for feature in features:
        if feature.phase == "Foundation":
            for key in feature.pins.split():
                foundation.setdefault(key, feature.title)
    style = (TEMPLATES / "terminal.css").read_text()
    metadata = {}
    contracts = {}
    grids = []
    proof = []
    overview = {}
    for key, sheet in deck.items():
        metadata[key] = {
            "group": sheet.group,
            "scope": screen_scope(key, features),
            "title": sheet.title,
            "note": sheet.note,
            "features": [item.id for item in features if key in item.pins.split()],
            "related": sheet.related.split(),
        }
        for width, height in SIZES.items():
            frame = render(sheet, width, height)
            grids.append(f'<pre id="C-{key}-{width}" hidden>{frame.html}</pre>')
            contracts[f"C-{key}-{width}"] = contract(frame)
            proof.append(f"{key}   {width}x{height}   {sheet.title}\n{frame.plain}\n{sheet.note}\n")
            if width == 80 and key in OVERVIEW:
                overview[key] = (
                    f"<article><h2><b>{key} &nbsp; {width}\u00d7{height}</b> "
                    f"{escape(sheet.title)}</h2>"
                    f'<pre class="{OVERVIEW[key]}">{frame.html}</pre></article>'
                )

    pages = {
        "index.html": (
            (TEMPLATES / "viewer.html")
            .read_text()
            .replace("/* TERMINAL_CSS */", style)
            .replace("<!-- FRAMES -->", "\n".join(grids))
            .replace("<!-- SHEETS -->", json.dumps(metadata).replace("<", r"\u003c"))
            .replace("<!-- FOUNDATION -->", json.dumps(foundation).replace("<", r"\u003c"))
            .replace("/* VIEWER_JS */", (TEMPLATES / "viewer.js").read_text())
        ),
        "launch.html": (TEMPLATES / "demo.html")
        .read_text()
        .replace("/* DEMO_JS */", (TEMPLATES / "demo.js").read_text()),
        "overview.html": (
            (TEMPLATES / "overview.html")
            .read_text()
            .replace("/* TERMINAL_CSS */", style)
            .replace("<!-- FRAMES -->", "".join(overview[key] for key in OVERVIEW))
        ),
        "contracts.json": json.dumps(contracts, ensure_ascii=False) + "\n",
        "frames.txt": "\n".join(proof),
    }
    add_review(pages, deck, source, features, plan)
    destination.mkdir(parents=True, exist_ok=True)
    for name, text in pages.items():
        (destination / name).write_bytes(text.encode())
