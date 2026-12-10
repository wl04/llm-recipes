"""Tests for the model preparation lock in prepare_models.py."""

import fcntl
import os
import subprocess
import sys
from pathlib import Path

import pytest

RECIPE_SCRIPTS = Path(__file__).resolve().parents[1] / "runtimes" / "exllamav3-tabbyapi" / "scripts"
sys.path.insert(0, str(RECIPE_SCRIPTS))

import prepare_models  # noqa: E402


def test_preparation_lock_allows_when_free(tmp_path: Path) -> None:
    with prepare_models.preparation_lock(tmp_path):
        assert (tmp_path / ".prepare.lock").is_file()


def test_preparation_lock_fails_when_already_held(tmp_path: Path) -> None:
    with (tmp_path / ".prepare.lock").open("a") as guard:
        fcntl.flock(guard, fcntl.LOCK_EX)
        with (
            pytest.raises(SystemExit, match="already running"),
            prepare_models.preparation_lock(tmp_path),
        ):
            pass


def test_model_root_derives_from_recipe_folder_name(tmp_path: Path) -> None:
    import json

    recipe = tmp_path / "recipes/my-model"
    (recipe / "config").mkdir(parents=True)
    (recipe / "config/launch.json").write_text(json.dumps({"runtime": "exllamav3-tabbyapi"}))
    assert (
        prepare_models.model_root(recipe, tmp_path / "models")
        == tmp_path / "models/recipes/my-model"
    )


def test_model_root_rejects_undeclarable_recipe_name(tmp_path: Path) -> None:
    import json

    recipe = tmp_path / "recipes/Outside"
    (recipe / "config").mkdir(parents=True)
    (recipe / "config/launch.json").write_text(json.dumps({"runtime": "exllamav3-tabbyapi"}))
    with pytest.raises(ValueError, match="recipe folder name"):
        prepare_models.model_root(recipe, tmp_path / "models")


@pytest.mark.parametrize("action", ["download", "quantize-draft"])
def test_prepare_wrapper_targets_serving_model_root_for_shipped_recipe(
    tmp_path: Path, action: str
) -> None:
    root = RECIPE_SCRIPTS.parents[2]
    recipe = root / "recipes/tabbyapi-qwen3.8-27b-exl3"
    sudo = tmp_path / "sudo"
    sudo.write_text(
        '#!/bin/sh\nset -eu\ncase "$*" in\n'
        '  "docker context inspect "*) printf "unix:///tmp/engine.sock\\n";;\n'
        '  "docker --host unix:///tmp/engine.sock info "*) printf "local-engine\\n";;\n'
        '  "docker --host unix:///tmp/engine.sock create "*) printf "%s\\n" "$@" >&2; '
        f'printf "%s\\n" {"c" * 64};;\n'
        '  "docker --host unix:///tmp/engine.sock container "*) exit 0;;\n'
        "  *) exit 99;;\nesac\n"
    )
    sudo.chmod(0o755)
    gpu_group = "42424"
    (tmp_path / "sitecustomize.py").write_text(
        f"import launcher\nlauncher.gpu_groups = lambda: [{gpu_group}]\n"
    )
    environment = {
        **os.environ,
        "PATH": f"{tmp_path}{os.pathsep}{os.environ['PATH']}",
        "PYTHONPATH": os.pathsep.join((str(tmp_path), str(root / "scripts"))),
        "LLM_RECIPES_PYTHON": sys.executable,
    }

    arguments = ["--approved-files", "bundle/model.safetensors"] if action == "download" else []
    result = subprocess.run(
        [
            "bash",
            RECIPE_SCRIPTS / "prepare-models.sh",
            recipe,
            action,
            tmp_path / "models",
            *arguments,
        ],
        check=False,
        text=True,
        capture_output=True,
        env=environment,
        timeout=10,
    )

    assert result.returncode == 0, result.stderr
    arguments = result.stderr.splitlines()
    if action == "quantize-draft":
        assert arguments[arguments.index("--group-add") + 1] == gpu_group
    else:
        assert "--group-add" not in arguments
    container_recipe = Path(arguments[arguments.index("--recipe") + 1])
    if action == "download":
        assert arguments[-2:] == ["--approved-files", "bundle/model.safetensors"]
        assert "--model-lock-sha256" in arguments
    else:
        assert arguments[-1] == action
    assert f"type=bind,src={recipe},dst={container_recipe},readonly" in arguments
    models = tmp_path / "models"
    assert f"type=bind,src={models},dst=/models,readonly" in arguments
    prepared = models / "recipes" / container_recipe.name / "prepared"
    assert (
        f"type=bind,src={prepared},dst=/models/recipes/{container_recipe.name}/prepared"
        in arguments
    )
    write_sources = f"type=bind,src={models / 'models'},dst=/models/models"
    assert (write_sources in arguments) == (action == "download")
