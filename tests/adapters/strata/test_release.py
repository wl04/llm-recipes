import ast
import posixpath
import re
import shutil
from dataclasses import replace
from pathlib import Path

import pytest

from llm_recipes.adapters.strata import build, stage
from llm_recipes.domain.contracts import Problem
from llm_recipes.infrastructure.images.bundles import LocalBundles

SOURCE = Path(__file__).resolve().parents[3] / "src/llm_recipes/runtime_contexts/strata"


def test_stage_resolves_engine_symbols_from_vision_cmake_source(tmp_path: Path) -> None:
    bundle = stage(SOURCE, tmp_path)
    recipe = (bundle.source / build(bundle).recipe).read_text()

    configure = re.search(r"\bcmake\s+-S\s+(\S+)\s+-B\s+/opt/build/vision\b", recipe)
    assert configure is not None
    source = configure.group(1)
    symbols = posixpath.normpath(f"{source}/../../../engine/cmake/strata_symbols.cmake")

    assert symbols == "/opt/src/strata-source/engine/cmake/strata_symbols.cmake"
    assert source == "/opt/src/strata-source/terminal/tools/vision"
    assert "WORKDIR /opt/src/strata" in recipe.splitlines()


def test_stage_resolves_sealed_release_without_original_source(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    source = shutil.copytree(SOURCE, tmp_path / "input")
    target = tmp_path / "stage"
    target.mkdir()
    bundles = LocalBundles(tmp_path / "store", "linux/amd64")
    monkeypatch.chdir(tmp_path)

    release = stage(source, target)
    shutil.rmtree(source)
    installed = bundles.materialize(target, release.sha256)
    shutil.rmtree(target)
    recipe = build(bundles.verify(release.sha256))

    assert recipe.recipe == "Dockerfile"
    assert installed.family == "strata"
    assert installed.release == "v0.2.33"
    assert installed.architecture == "gfx1201"
    assert (installed.source / recipe.recipe).read_text().startswith(f"FROM {installed.bases[0]}\n")
    assert (
        "https://codeload.github.com/Niko1221/Strata/tar.gz/4f07a6b1821ddb9f367ed113d68341d7761b1ceb"
        in recipe.network
    )
    assert not any("huggingface" in url for url in recipe.network)
    for name in ("start", "convert"):
        assert bundles.path(release.sha256, name).stat().st_mode & 0o111
    for helper in installed.source.glob("*.py"):
        ast.parse(helper.read_text(), feature_version=(3, 12))


@pytest.mark.parametrize(
    "name", ["Dockerfile", "versions.lock.json", "requirements.lock", "build-requirements.lock"]
)
def test_stage_refuses_modified_pins_before_publication(tmp_path: Path, name: str) -> None:
    source = shutil.copytree(SOURCE, tmp_path / "input")
    target = tmp_path / "stage"
    target.mkdir()
    (source / name).write_text("{}")

    with pytest.raises(Problem):
        stage(source, target)

    assert not list(target.iterdir())


def test_stage_refuses_redirected_helper_and_existing_output(tmp_path: Path) -> None:
    source = shutil.copytree(SOURCE, tmp_path / "input")
    target = tmp_path / "stage"
    target.mkdir()
    (target / "keep").touch()
    with pytest.raises(Problem):
        stage(source, target)
    (target / "keep").unlink()
    (source / "start").unlink()
    (source / "start").symlink_to(SOURCE / "start")

    with pytest.raises(Problem):
        stage(source, target)


def test_build_refuses_incomplete_or_incompatible_inventory(tmp_path: Path) -> None:
    release = stage(SOURCE, tmp_path)
    missing = tuple(item for item in release.files if item.path != "convert")

    for invalid in (
        replace(release, files=missing),
        replace(release, features=()),
        replace(release, release="v0.2.28"),
        replace(release, bases=()),
        replace(release, architecture="gfx9999"),
    ):
        with pytest.raises(Problem):
            build(invalid)
