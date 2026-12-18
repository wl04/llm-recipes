"""Bind the draft matrix and roadmap to the screens and audited source revision."""

import json
import tomllib
from dataclasses import asdict, dataclass
from hashlib import sha256
from html import escape
from pathlib import Path
from typing import TypedDict

from .layout import Sheet

ROOT = Path(__file__).resolve().parents[2]
DESIGN = ROOT / "docs/ui/design"
TEMPLATES = Path(__file__).parent / "templates"
REPO = "https://github.com/wl04/llm-recipes"


@dataclass(frozen=True)
class Feature:
    id: str
    issue: int
    title: str
    kind: str
    current: str
    target: str
    pins: str
    cli: str
    actions: str
    code: str
    tests: str
    proof: str
    phase: str
    mvp_route: bool
    missing: str = ""

    @property
    def gate(self) -> str:
        return "Hold" if self.missing or not self.pins else "Review"


class Step(TypedDict):
    title: str
    rows: list[str]
    route: str


class Iteration(TypedDict):
    title: str
    rows: list[str]
    phase: str
    goal: str


class Roadmap(TypedDict):
    mvp: list[Step]
    iterations: list[Iteration]


def load_review(deck: dict[str, Sheet]) -> tuple[str, list[Feature], Roadmap]:
    """Reject unmatched IDs before producing any review pages."""
    matrix = tomllib.loads((DESIGN / "matrix.toml").read_text())
    schedule = tomllib.loads((DESIGN / "roadmap.toml").read_text())
    plan = Roadmap(mvp=schedule["mvp"], iterations=schedule["iterations"])
    route = {key for step in plan["mvp"] for key in step["rows"]}
    assignments = [(key, item["phase"]) for item in plan["iterations"] for key in item["rows"]]
    phases = dict(assignments)
    if len(assignments) != len(phases) or phases.keys() != matrix["features"].keys():
        raise ValueError("Assign each feature to exactly one delivery phase")
    if unknown := route - phases.keys():
        raise ValueError(f"Unknown roadmap features: {sorted(unknown)}")
    features = [
        Feature(id=key, phase=phases[key], mvp_route=key in route, **fields)
        for key, fields in matrix["features"].items()
    ]
    pins = {key for feature in features for key in feature.pins.split()}
    if pins != deck.keys():
        raise ValueError(f"Unmatched screen IDs: {sorted(pins ^ deck.keys())}")
    return matrix["source"], features, plan


def roadmap(plan: Roadmap, features: list[Feature], source: str) -> str:
    titles = {item.id: escape(item.title) for item in features}

    def links(keys: list[str]) -> str:
        return " ".join(
            f'<a href="matrix.html#{key}" title="{titles[key]}">{key}</a>' for key in keys
        )

    steps = "".join(
        f"<li><b>{escape(step['title'])}</b><p>{escape(step['route'])}</p>"
        f"<nav>{links(step['rows'])}</nav></li>"
        for step in plan["mvp"]
    )
    phases = "".join(
        f"<article><small>{escape(item['phase'])}</small><h3>{escape(item['title'])}</h3>"
        f"<p>{escape(item['goal'])}</p><nav>{links(item['rows'])}</nav></article>"
        for item in plan["iterations"]
    )
    return (
        (TEMPLATES / "roadmap.html")
        .read_text()
        .replace("%BLOB%", f"{REPO}/blob/{source}")
        .replace("%STEPS%", steps)
        .replace("%ITERATIONS%", phases)
    )


def row(feature: Feature, deck: dict[str, Sheet], source: str) -> str:
    def links(paths: str, prefix: str) -> str:
        items = []
        for ref in paths.split():
            path, _, line = ref.partition(":")
            anchor = f"#L{line}" if line else ""
            url = f"{REPO}/blob/{source}/{prefix}/{path}{anchor}"
            items.append(f'<a href="{escape(url)}">{escape(ref)}</a>')
        return "<br>".join(items)

    pins = " ".join(
        f'<a href="index.html#{key}-120-dark" title="{escape(deck[key].title)}">{key}</a>'
        for key in feature.pins.split()
    )
    missing = f'<p class="missing">{escape(feature.missing)}</p>' if feature.missing else ""
    route = "mvp" if feature.mvp_route else "later"
    return f"""<tr id="{feature.id}" data-phase="{escape(feature.phase)}" data-route="{route}"
        data-gate="{feature.gate}" data-kind="{escape(feature.kind)}" data-issue="{feature.issue}">
      <th scope="row"><a href="#{feature.id}">{feature.id}</a>
        <a class="issue" href="{REPO}/issues/{feature.issue}">#{feature.issue}</a>
        <h2>{escape(feature.title)}</h2>
        <span class="kind">{escape(feature.kind)} · {escape(feature.phase)}</span></th>
      <td>{escape(feature.current)}<details><summary>Code and actions</summary>
        <b>CLI / intent</b><p>{escape(feature.cli)}</p>
        <b>Source</b><p>{links(feature.code, "src/llm_recipes")}</p>
        <b>Registered actions</b><p><code>{escape(feature.actions) or "No dedicated action"}</code>
        </p></details></td>
      <td>{escape(feature.target)}<details><summary>Automated acceptance</summary>
        <p>{escape(feature.proof)}</p><b>Test anchors</b><p>{links(feature.tests, "tests")}</p>
        </details></td>
      <td><b class="gate">{feature.gate}</b>
        <div class="pins">{pins or "No design yet"}</div>{missing}</td></tr>"""


def add_review(
    pages: dict[str, str],
    deck: dict[str, Sheet],
    source: str,
    features: list[Feature],
    plan: Roadmap,
) -> None:
    """Hash the reproducible pages, excluding the browser-dependent screenshot."""
    pages["roadmap.html"] = roadmap(plan, features, source)
    hashes = {name: sha256(text.encode()).hexdigest() for name, text in pages.items()}
    issues = sorted({item.issue for item in features})
    reviews = sum(item.gate == "Review" for item in features)
    phases = "".join(f"<option>{escape(item['phase'])}</option>" for item in plan["iterations"])
    matrix = (
        (TEMPLATES / "matrix.html")
        .read_text()
        .replace("%SOURCE%", source)
        .replace("%SHORT%", source[:7])
        .replace("%COUNT%", str(len(features)))
        .replace("%REVIEW%", str(reviews))
        .replace("%HOLD%", str(len(features) - reviews))
        .replace("%PLATES%", str(len(deck)))
        .replace("%ACTIONS%", str(sum(len(item.actions.split()) for item in features)))
        .replace("%PHASES%", phases)
        .replace("%ISSUES%", "".join(f'<option value="{n}">#{n}</option>' for n in issues))
        .replace("%ROWS%", "\n".join(row(item, deck, source) for item in features))
    )
    revision = sha256((matrix + json.dumps(hashes, sort_keys=True)).encode()).hexdigest()[:12]
    pages["matrix.html"] = matrix.replace("%PACKET%", revision)
    hashes["matrix.html"] = sha256(pages["matrix.html"].encode()).hexdigest()
    manifest = {
        "status": "Draft",
        "source": source,
        "packet": revision,
        "sha256": hashes,
        "roadmap": plan,
        "designs": {
            key: {"title": sheet.title, "url": f"index.html#{key}-120-dark"}
            for key, sheet in deck.items()
        },
        "features": [
            {
                **asdict(item),
                "gate": item.gate,
                "pins": item.pins.split(),
                "actions": item.actions.split(),
            }
            for item in features
        ],
    }
    pages["matrix.json"] = json.dumps(manifest, ensure_ascii=False, indent=2) + "\n"
