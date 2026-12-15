"""Verified selection records for filesystem-only fixture snapshots."""

import json
from pathlib import Path

from launcher import discover_recipes
from runtime_selection import Adoption, RuntimePin, SelectionStack, recipe_inputs, runtime_inputs


def selection_record(
    prefix: Path, name: str, models: Path, *trials: Path, registry: Path | None = None
) -> SelectionStack:
    app = prefix / "app"
    registry = registry or prefix / "fixture-registry"
    (app / "VERSION").write_text(json.dumps({"trial_registry": str(registry)}))

    def pin(root: Path, source: str, image: str) -> RuntimePin:
        recipe = discover_recipes(root / "recipes", local=False, name=name)[name]
        inputs = runtime_inputs(recipe.runtime_directory, recipe.runtime_source)
        return RuntimePin(recipe.runtime, source, image, inputs)

    return SelectionStack(
        name,
        str(registry),
        str(models),
        recipe_inputs(app / "recipes" / name),
        pin(app, "installed", "sha256:" + "a" * 64),
        tuple(
            Adoption(str(trial), "b" * 64, pin(trial, str(trial), "sha256:" + "b" * 64))
            for trial in trials
        ),
    )
