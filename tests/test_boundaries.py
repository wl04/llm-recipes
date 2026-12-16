import ast
import re
from pathlib import Path
from urllib.parse import unquote, urlsplit

import pytest

ROOT = Path(__file__).resolve().parents[1]
PACKAGE = ROOT / "src/llm_recipes"


def test_dependencies_preserve_domain_and_application_boundaries() -> None:
    for source in PACKAGE.rglob("*.py"):
        layer = source.relative_to(PACKAGE).parts[0]
        if layer == "runtime_contexts":
            continue
        for node in ast.walk(ast.parse(source.read_text())):
            if isinstance(node, ast.ImportFrom):
                names = [f"{node.module or ''}.{alias.name}" for alias in node.names]
            elif isinstance(node, ast.Import):
                names = [alias.name for alias in node.names]
            else:
                continue
            for name in names:
                parts = name.split(".")
                assert not {"scripts", "runtime_contexts"}.intersection(parts), source
                if layer in {"domain", "application"}:
                    assert not {
                        "infrastructure",
                        "tui",
                        "cli",
                        "sqlite3",
                        "textual",
                        "rich",
                        "bootstrap",
                    }.intersection(parts), source
                if layer == "domain":
                    assert "application" not in parts, source


@pytest.mark.parametrize(
    "statement", ["from llm_recipes import infrastructure", "from .. import cli"]
)
def test_import_check_refuses_alias_crossing_boundary(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, statement: str
) -> None:
    source = tmp_path / "domain/policy.py"
    source.parent.mkdir()
    source.write_text(statement)
    monkeypatch.setitem(globals(), "PACKAGE", tmp_path)

    with pytest.raises(AssertionError):
        test_dependencies_preserve_domain_and_application_boundaries()


@pytest.mark.parametrize("path", [ROOT / "README.md", *sorted((ROOT / "docs").rglob("*.md"))])
def test_links_resolve_in_active_documentation(path: Path) -> None:
    prose = re.sub(r"```.*?```|`[^`]*`", "", path.read_text(), flags=re.S)
    for link in re.findall(r"\[[^\]]*\]\(([^)\s]+)", prose):
        parsed = urlsplit(link)
        if parsed.scheme:
            continue
        target = (path.parent / unquote(parsed.path)).resolve() if parsed.path else path
        assert target.is_relative_to(ROOT), link
        assert target.is_file(), link
        if parsed.fragment:
            headers = re.findall(r"^#+ (.+)", target.read_text(), re.M)
            slugs = {re.sub(r"[^\w -]", "", title.lower()).replace(" ", "-") for title in headers}
            assert unquote(parsed.fragment) in slugs, link
