"""Validate and render the tracked offline Radiance profile."""

import re
from pathlib import Path
from typing import Any

import yaml
from private_records import read_bounded_record
from radiance_models import load_model

MAX_RADIANCE_CONTEXT = 266240
_SUPPORTED_PROFILE = {
    "tp": 1,
    "max-num-seqs": 1,
    "max-num-batched-tokens": 2048,
    "kv-cache-dtype": "i8",
    "ngram-placement": "disk",
    "mm-max-patches": 0,
    "checkpoint-slots": 0,
    "num-speculative-tokens": 0,
}


def load_radiance_settings(recipe_directory: Path) -> dict[str, Any]:
    """Require one pinned local model and the supported text-only, no-draft profile."""
    path = recipe_directory / "config/radiance.yaml"
    try:
        settings = yaml.safe_load(read_bounded_record(path, max_bytes=64 * 1024))
    except yaml.YAMLError as error:
        raise ValueError(f"Invalid Radiance YAML: {path}") from error
    if not isinstance(settings, dict) or set(settings) != {"server", "models"}:
        raise ValueError("Radiance requires server settings and one local model")
    server, models = settings["server"], settings["models"]
    if (
        not isinstance(server, dict)
        or set(server) != {"host", "port"}
        or server["host"] != "0.0.0.0"
        or type(server["port"]) is not int
        or not 1 <= server["port"] <= 65535
    ):
        raise ValueError("Radiance must listen on a valid container port and 0.0.0.0")
    if not isinstance(models, dict) or len(models) != 1:
        raise ValueError("Radiance requires one local model")
    name, model = next(iter(models.items()))
    if not isinstance(name, str) or not re.fullmatch(r"[a-z0-9][a-z0-9_-]{0,127}", name):
        raise ValueError("Invalid Radiance model ID")
    expected_fields = {*_SUPPORTED_PROFILE, "model", "max-model-len"}
    if not isinstance(model, dict) or model.keys() != expected_fields:
        raise ValueError("Unsupported Radiance model settings")
    for key, value in _SUPPORTED_PROFILE.items():
        if type(model[key]) is not type(value) or model[key] != value:
            raise ValueError(f"Unsupported Radiance setting: {key}")
    context = model["max-model-len"]
    if type(context) is not int or not 1024 <= context <= MAX_RADIANCE_CONTEXT or context % 256:
        raise ValueError("Radiance model context is outside the supported profile")
    if model["model"] != str(load_model(recipe_directory).path(Path("/models"))):
        raise ValueError("Radiance model must name the pinned local .rad file")
    return settings


def render_radiance_settings(recipe_directory: Path, *, port: int, context: int) -> str:
    """Render the validated profile for the selected container port and context."""
    settings = load_radiance_settings(recipe_directory)
    if settings["server"]["port"] != port:
        raise ValueError("Radiance native port differs from the launch manifest")
    model = next(iter(settings["models"].values()))
    if not 1024 <= context <= model["max-model-len"] or context % 256:
        raise ValueError("Radiance context exceeds the tracked model profile")
    model["max-model-len"] = context
    return yaml.safe_dump(settings, sort_keys=False)
