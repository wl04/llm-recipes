import json
import shutil
from dataclasses import replace
from pathlib import Path

import pytest

from llm_recipes.adapters.radiance import build, stage
from llm_recipes.domain.contracts import Problem, Reason
from llm_recipes.infrastructure.images.bundles import LocalBundles

SOURCE = Path(__file__).resolve().parents[3] / "src/llm_recipes/runtime_contexts/radiance"
BASE = (
    "docker.io/stilldeadcode/radiance@sha256:"
    "50b818f14d8e54b01948386863575f2a17ca12cd9d0cc19d6ed13c1cdc3f5a85"
)


def test_build_resolves_pinned_closure_without_model_or_checkout(tmp_path: Path) -> None:
    source = shutil.copytree(SOURCE, tmp_path / "input")
    target = tmp_path / "stage"
    target.mkdir()
    store = LocalBundles(tmp_path / "store", "linux/amd64")

    bundle = stage(source, target)
    shutil.rmtree(source)
    store.materialize(target, bundle.sha256)
    shutil.rmtree(target)
    installed = store.verify(bundle.sha256)
    plan = build(installed)

    assert installed.family == "radiance"
    assert installed.release == "v2.10.1"
    assert installed.architecture == "gfx1201"
    assert installed.bases == (BASE,)
    assert plan.network == ()
    assert plan.size is plan.scratch is None
    assert {item.path for item in installed.files} == {"Dockerfile", "versions.lock.json", "start"}
    recipe = (installed.source / plan.recipe).read_text()
    assert recipe.startswith(f"FROM {BASE}\n")
    assert "ENTRYPOINT []" in recipe
    assert 'CMD ["/runtime/start"]' in recipe
    lock = json.loads((installed.source / "versions.lock.json").read_text())
    assert lock["base_image"] == BASE
    assert lock["sources"]["radiance"]["version"] == installed.release
    assert lock["sources"]["radiance"]["commit"] == "fb0b4a3cfdf4f810592f1bdb3d02dd1f10fa8949"
    assert store.path(bundle.sha256, "start").stat().st_mode & 0o111


@pytest.mark.parametrize("name", ["Dockerfile", "versions.lock.json", "start"])
def test_stage_refuses_altered_release_input_before_writing(tmp_path: Path, name: str) -> None:
    source = shutil.copytree(SOURCE, tmp_path / "input")
    target = tmp_path / "stage"
    target.mkdir()
    path = source / name
    path.write_bytes(b"!" + path.read_bytes()[1:])

    with pytest.raises(Problem) as error:
        stage(source, target)

    assert error.value.reason == Reason.CHANGED
    assert not list(target.iterdir())


def test_stage_requires_physical_empty_target_and_regular_helper(tmp_path: Path) -> None:
    source = shutil.copytree(SOURCE, tmp_path / "input")
    target = tmp_path / "stage"
    target.mkdir()
    alias = tmp_path / "alias"
    alias.symlink_to(target)
    with pytest.raises(Problem):
        stage(source, alias)
    (target / "keep").touch()
    with pytest.raises(Problem):
        stage(source, target)
    (target / "keep").unlink()
    (source / "start").unlink()
    with pytest.raises(Problem) as missing:
        stage(source, target)
    assert missing.value.reason == Reason.MISSING
    (source / "start").symlink_to(SOURCE / "start")
    with pytest.raises(Problem):
        stage(source, target)

    assert not list(target.iterdir())


def test_build_refuses_changed_identity_or_incomplete_inventory(tmp_path: Path) -> None:
    release = stage(SOURCE, tmp_path)
    first, *rest = release.files

    for invalid in (
        replace(release, sha256="0" * 64),
        replace(release, platform="linux/arm64"),
        replace(release, architecture="gfx1100"),
        replace(release, release="v2.9.1"),
        replace(release, release="v2.9.0"),
        replace(release, bases=()),
        replace(release, features=()),
        replace(release, files=tuple(rest)),
        replace(release, files=(*release.files, first)),
        replace(release, files=(replace(first, sha256="1" * 64), *rest)),
        replace(release, files=(replace(first, mode=0o755), *rest)),
    ):
        with pytest.raises(Problem):
            build(invalid)
