import hashlib
import json
from dataclasses import replace
from pathlib import Path

import pytest

from llm_recipes.adapters.tabbyapi import build, stage
from llm_recipes.domain.contracts import Problem, Reason

SOURCE = Path(__file__).resolve().parents[3] / "src/llm_recipes/runtime_contexts/tabbyapi"


def test_stage_binds_locked_image_engine_api_and_helpers_without_model(tmp_path: Path) -> None:
    bundle = stage(SOURCE, tmp_path)

    recipe = build(bundle)

    assert bundle.family == "tabbyapi"
    assert bundle.release == "v1.7.4"
    assert bundle.architecture == "gfx1201"
    assert bundle.platform == "linux/amd64"
    assert bundle.features == ("exllamav3", "exl3", "draft")
    assert {item.name for item in tmp_path.iterdir()} == {
        "manifest.json",
        "requirements.lock",
        "versions.lock.json",
        "Dockerfile",
        "check_image.py",
        "fetch_sources.py",
        "start",
        "convert",
        "commands.py",
    }
    for item in bundle.files:
        path = tmp_path / item.path
        assert hashlib.sha256(path.read_bytes()).hexdigest() == item.sha256
        assert path.stat().st_mode & 0o777 == item.mode
        assert path.stat().st_size == item.size
    lock = json.loads((tmp_path / "versions.lock.json").read_bytes())
    assert lock["sources"]["exllamav3"]["revision"] == "813d9d3f13379770e260b9178a465fcb75ddf6fc"
    docker = (tmp_path / recipe.recipe).read_text()
    assert bundle.bases == (lock["base_image"],)
    assert docker.startswith(f"FROM {bundle.bases[0]}\n")
    assert "--require-hashes" in docker
    assert "--no-build-isolation" in docker
    assert "--build-only" in docker
    for source in lock["sources"].values():
        assert any(url.endswith("/tar.gz/" + source["revision"]) for url in recipe.network)


def test_build_refuses_changes_to_any_trusted_input_or_release(tmp_path: Path) -> None:
    bundle = stage(SOURCE, tmp_path)
    invalid = [
        replace(bundle, family="strata"),
        replace(bundle, release="v1.6.7"),
        replace(bundle, files=bundle.files[1:]),
        replace(bundle, sha256="0" * 64),
        replace(bundle, bases=()),
    ]
    for index, item in enumerate(bundle.files):
        changed = replace(item, sha256="0" * 64)
        files = (*bundle.files[:index], changed, *bundle.files[index + 1 :])
        invalid.append(replace(bundle, files=files))

    for candidate in invalid:
        with pytest.raises(Problem):
            build(candidate)


def test_stage_refuses_modified_helper_before_writing_manifest(tmp_path: Path) -> None:
    source, target = tmp_path / "source", tmp_path / "target"
    source.mkdir()
    target.mkdir()
    stage(SOURCE, source)
    (source / "commands.py").write_text("raise SystemExit(1)")

    with pytest.raises(Problem) as captured:
        stage(source, target)

    assert captured.value.reason is Reason.CHANGED
    assert not list(target.iterdir())


def test_stage_refuses_nonempty_or_linked_target(tmp_path: Path) -> None:
    target = tmp_path / "linked"
    real = tmp_path / "real"
    real.mkdir()
    target.symlink_to(real)

    with pytest.raises(Problem):
        stage(SOURCE, target)
    with pytest.raises(Problem):
        stage(SOURCE, tmp_path)

    assert not list(real.iterdir())
