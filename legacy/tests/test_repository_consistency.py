"""Check contracts between checked-in recipes, runtimes, and authoring templates."""

import json
import re
import shutil
import tomllib
from pathlib import Path
from urllib.parse import urlsplit

import build_runtime
import generate_configurations as gen
import pytest
import yaml
from baseline import schema
from baseline_data import sample_results
from check_comfyui import load_checkpoint
from install import RUNTIME_REQUIREMENTS
from launcher import discover_recipes
from radiance_settings import load_radiance_settings

ROOT = Path(__file__).resolve().parents[1]
RECIPES = discover_recipes(ROOT / "recipes")


def test_discover_recipes_includes_every_published_recipe() -> None:
    published = {page.parent.name for page in (ROOT / "recipes").glob("*/recipe.md")}

    assert set(RECIPES) == published


def test_runtime_dependencies_match_pins_in_project_installer_and_dev_requirements() -> None:
    project = tomllib.loads((ROOT / "pyproject.toml").read_text())["project"]
    development_pins = set((ROOT / "dev-requirements.txt").read_text().splitlines())
    project_pins = set(project["dependencies"])

    assert project_pins == set(RUNTIME_REQUIREMENTS), "Installer pins must match pyproject.toml"
    assert project_pins <= development_pins, "Development must use the same runtime pins"


@pytest.mark.parametrize("name", sorted(RECIPES))
def test_recipe_matches_preparation_and_client_with_native_configuration(name: str) -> None:
    recipe = RECIPES[name]
    if recipe.adapter == "comfyui":
        graph = json.loads((recipe.runtime_source / "workflows/smoke.json").read_text())
        assert graph["1"]["inputs"]["ckpt_name"] == load_checkpoint(recipe).filename
        assert recipe.port == 8188
        return
    config = recipe.directory / "config"
    if recipe.adapter == "radiance":
        native = load_radiance_settings(recipe.directory)
        assert native["server"]["port"] == recipe.port
        assert native["models"]["qwen4-35b-a3b"]["max-model-len"] == recipe.context
        assert not (config / "pi.models.json").exists()
        return
    lock = json.loads((config / "models.lock.json").read_text())
    root = Path("/models") / "recipes" / recipe.name
    if recipe.adapter == "strata":
        native = json.loads((config / "strata.json").read_text())
        port, model = native["port"], native["model_name"]
        args = native["args"]
        assert int(args[args.index("--max-context") + 1]) == recipe.context
        bundle = Path("/models/models") / lock["model_id"]
        locked_files = {
            bundle / item["path"]
            for item in lock["files"]
            if item["path"] != lock["projector"]["source"]
        }
        for flag in ("--native", "--ple-gguf"):
            assert Path(args[args.index(flag) + 1]) in locked_files
        assert any(item["path"] == lock["projector"]["source"] for item in lock["files"])
        assert Path(native["vision"]["mmproj"]) == root / "prepared" / lock["projector"]["path"]
        pack = root / "packs" / lock.get("pack", {}).get("directory", "iq3_xxs")
        assert Path(args[args.index("--pack") + 1]) == pack
        assert Path(args[args.index("--mtp") + 1]) == root / "mtp/rt"
        assert Path(native["tokenizer"]) == pack / "tokenizer"
    else:
        native = yaml.safe_load((config / "tabby.yml").read_text())
        port, model = native["network"]["port"], native["model"]["model_name"]
        assert native["model"]["max_seq_len"] == recipe.context
        assert model == lock["target"]["directory"]
        assert native["draft_model"]["draft_model_name"] == lock["conversion"]["directory"]
    assert port == recipe.port
    providers = json.loads((config / "pi.models.json").read_text())["providers"]
    assert any(
        urlsplit(provider["baseUrl"]).port == port
        and any(item["id"] == model for item in provider["models"])
        for provider in providers.values()
    )


@pytest.mark.parametrize("runtime", sorted((ROOT / "runtimes").iterdir()), ids=lambda p: p.name)
def test_build_matches_locked_base_image_for_runtime(runtime: Path) -> None:
    lock = json.loads((runtime / "container/versions.lock.json").read_text())
    dockerfile = (runtime / "container/Dockerfile").read_text()

    command = build_runtime.build_command(
        runtime / "container", lock["base_image"], "test:probe", 4
    )

    assert "ARG BASE_IMAGE\nFROM ${BASE_IMAGE}\n" in dockerfile
    assert f"BASE_IMAGE={lock['base_image']}" in command


@pytest.mark.parametrize(
    "dockerfile",
    sorted((ROOT / "runtimes").rglob("Dockerfile*")),
    ids=lambda path: path.relative_to(ROOT).as_posix(),
)
def test_dockerfile_uses_live_sources_when_installing_apt_packages(dockerfile: Path) -> None:
    instructions = dockerfile.read_text()

    assert "snapshot.ubuntu.com" not in instructions.lower()
    assert "snapshot.debian.org" not in instructions.lower()
    assert not re.search(
        r"(?:\bdeb(?:-src)?(?:\s+\[[^\]\n]+\])?|\bURIs:)\s+"
        r"https?://[^\s'\"]*/\d{8}(?:T\d{6}Z)?\b",
        instructions,
        re.IGNORECASE,
    )
    if any(command in instructions for command in ("apt-get ", "apt install ")):
        assert "ARG APT_REFRESH" in instructions.splitlines()


def test_strata_apt_uses_live_noble_indexes_and_fails_on_fetch_errors() -> None:
    dockerfile = (ROOT / "runtimes/strata/container/Dockerfile").read_text()
    apt_layer = next(
        line
        for line in dockerfile.replace("\\\n", " ").splitlines()
        if line.startswith("RUN ") and "apt-get" in line
    )

    assert "https://archive.ubuntu.com/ubuntu noble main universe" in apt_layer
    assert "https://archive.ubuntu.com/ubuntu noble-updates main universe" in apt_layer
    assert "https://security.ubuntu.com/ubuntu noble-security main universe" in apt_layer
    assert "check-valid-until=no" not in apt_layer
    assert apt_layer.count("Acquire::Retries=3") == 2
    assert "update --error-on=any" in apt_layer
    assert "install -y --no-install-recommends" in apt_layer
    assert "/usr/local/share/llm-recipes/apt-packages.tsv" in apt_layer


def test_templates_generate_current_guides_for_new_recipe(tmp_path: Path) -> None:
    recipe = tmp_path / "tabbyapi-model-format"
    shutil.copytree(ROOT / "templates/recipe", recipe)
    shutil.copytree(ROOT / "templates/container", recipe, dirs_exist_ok=True)
    result = recipe / "001-2026-11-13-check"
    (recipe / "NNN-YYYY-MM-DD-description").rename(result)
    summary = result / "summary.md"
    summary.write_text(summary.read_text().replace("NNN · YYYY-MM-DD", "001 · 2026-11-13"))

    path, _, rendered = gen.update(result)
    path.write_text(rendered)
    index, _, rendered_index = gen.update_index(recipe)
    index.write_text(rendered_index)

    assert gen.update(result)[1] == gen.update(result)[2]
    assert gen.update_index(recipe)[1] == gen.update_index(recipe)[2]
    assert "[Build and run](../setup.md)" in rendered
    assert "[Configuration](001-2026-11-13-check/configuration.md)" in rendered_index


def test_baseline_summary_template_renders_results_and_is_index_compatible(tmp_path: Path) -> None:
    recipe = tmp_path / "tabbyapi-model-format"
    shutil.copytree(ROOT / "templates/recipe", recipe)
    result = recipe / "002-2026-11-13-baseline"
    (recipe / "NNN-YYYY-MM-DD-description").rename(result)
    template = (recipe / "baseline-summary.md").read_text()
    (result / "summary.md").write_text(template.replace("NNN · YYYY-MM-DD", "002 · 2026-11-13"))
    (result / "results.json").write_text(schema.dump_results(sample_results()))

    path, _, rendered = gen.update_summary(result)
    path.write_text(rendered)

    assert gen.update_summary(result)[1] == gen.update_summary(result)[2]
    assert "## Baseline results" in rendered
    assert gen.update_index(recipe)[2].count("002 · 2026-11-13 — Baseline") == 1
