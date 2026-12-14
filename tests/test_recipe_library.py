"""CPU-only tests for catalog observation and personal membership."""

import json
from pathlib import Path
from unittest.mock import Mock

import pytest
import recipe_library as library
from launcher import discover_recipes
from prepare_comfyui_models import load_smoke_checkpoint


def test_read_membership_distinguishes_empty_from_unconfigured(tmp_path: Path) -> None:
    assert library.read_membership(tmp_path) is None

    library.save_membership(tmp_path, (), expected=None)

    assert library.read_membership(tmp_path) == ()
    assert not (tmp_path / "app").exists()


def test_save_membership_preserves_invalid_preferences(tmp_path: Path) -> None:
    directory = tmp_path / "preferences"
    directory.mkdir()
    preferences = directory / "recipes.json"
    preferences.write_text('{"schema_version": 2, "selected": []}')

    with pytest.raises(ValueError, match="Unsupported"):
        library.save_membership(tmp_path, ("alpha",), expected=None)

    assert json.loads(preferences.read_text())["schema_version"] == 2


@pytest.mark.parametrize("name", ["../alpha", "", "/alpha"])
def test_save_membership_rejects_invalid_ids(tmp_path: Path, name: str) -> None:
    with pytest.raises(ValueError, match="lowercase letters"):
        library.save_membership(tmp_path, (name,), expected=None)

    assert library.read_membership(tmp_path) is None


def test_save_membership_rejects_stale_picker(tmp_path: Path) -> None:
    library.save_membership(tmp_path, ("alpha",), expected=None)

    with pytest.raises(ValueError, match="changed"):
        library.save_membership(tmp_path, ("beta",), expected=None)

    assert library.read_membership(tmp_path) == ("alpha",)


def test_observe_library_resolves_only_members_with_isolated_failures(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    recipes = tmp_path / "app/recipes"
    alpha = recipes / "alpha"
    alpha.mkdir(parents=True)
    (recipes / "historical/config").mkdir(parents=True)
    (recipes / "historical/config/launch.json").write_text("not JSON")
    (alpha / "catalog.json").write_text('{"status": "archived"}')
    resolved = Mock(name="alpha recipe")
    discover = Mock(return_value={"alpha": resolved})
    monkeypatch.setattr(library, "discover_recipes", discover)
    library.save_membership(tmp_path, ("alpha", "missing"), expected=None)

    observation = library.observe_library(recipes, tmp_path)

    discover.assert_called_once_with(
        recipes, name="alpha", prefix=tmp_path, bounded=True, local=True
    )
    assert observation.entries["alpha"].recipe is resolved
    assert observation.entries["alpha"].archived
    assert observation.entries["missing"].recipe is None
    assert observation.entries["missing"].reason


def test_suggest_membership_keeps_existing_data_opt_in(tmp_path: Path) -> None:
    data = tmp_path / "data"
    (data / "recipes/alpha/prepared").mkdir(parents=True)
    (data / "recipes/alpha/prepared/weights").touch()
    (data / "recipes/beta").mkdir()
    (data / "recipes/beta/prepared").symlink_to("prepared", target_is_directory=True)

    assert library.suggest_membership(("alpha", "beta"), {}, data) == ("alpha",)
    assert library.read_membership(tmp_path) is None


def test_observe_catalog_isolates_redirected_directories(tmp_path: Path) -> None:
    recipes = tmp_path / "app/recipes"
    (recipes / "alpha/config").mkdir(parents=True)
    (recipes / "alpha/config/launch.json").write_text("not JSON")
    (recipes / "loop").symlink_to("loop", target_is_directory=True)
    (recipes / "redirect").symlink_to("alpha", target_is_directory=True)
    library.save_membership(tmp_path, ("loop",), expected=None)

    catalog = library.observe_catalog(recipes, tmp_path)

    assert set(catalog.entries) == {"alpha", "loop"}
    assert catalog.entries["loop"].recipe is None
    assert catalog.entries["loop"].reason


def test_suggest_membership_recognizes_locked_comfyui_checkpoint_without_hashing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    recipe = discover_recipes(Path("recipes").resolve(), name="comfyui", local=False)["comfyui"]
    entries = {recipe.name: library.CatalogEntry(recipe)}
    checkpoint = load_smoke_checkpoint(recipe.directory)
    path = checkpoint.path(tmp_path)
    path.parent.mkdir(parents=True)
    monkeypatch.setattr(
        "prepare_comfyui_models._checkpoint_digest",
        Mock(side_effect=AssertionError("must not hash")),
    )
    path.touch()
    assert library.suggest_membership(entries, entries, tmp_path) == ()
    with path.open("wb") as stream:
        stream.truncate(checkpoint.size_bytes)

    suggestions = library.suggest_membership(entries, entries, tmp_path)

    assert suggestions == ("comfyui",)
    assert not (tmp_path / "recipes").exists()
    assert library.read_membership(tmp_path) is None
