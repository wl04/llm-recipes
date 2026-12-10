#!/usr/bin/env python3
"""Validate native TabbyAPI settings and launch on the discrete GPU."""

import argparse
import os
import sys
import tempfile
from pathlib import Path
from typing import Any

import exl3_layout
import gpu
from ruamel.yaml import YAML

RUNTIME = Path(__file__).resolve().parents[1]


def apply_overrides(config: dict[str, Any], context: int, vision_on: bool, draft_on: bool) -> None:
    """Apply the CLI context, vision, and draft choices to the loaded TabbyAPI config."""
    config["model"].update(
        max_seq_len=context,
        cache_size=context,
        vision=vision_on,
        vision_offload=False,
    )
    config["draft_model"]["draft_mode"] = "model" if draft_on else "disabled"


def validate_sections(config: dict[str, Any]) -> None:
    """Reject unknown fields in each TabbyAPI section; pydantic would ignore them."""
    sys.path.insert(0, "/opt/src/tabbyAPI")
    from typing import get_args

    from common.config_models import TabbyConfigModel  # pyright: ignore[reportMissingImports]

    for section, fields in config.items():
        annotation = TabbyConfigModel.model_fields[section].annotation
        model = next(t for t in get_args(annotation) if t is not type(None))
        unknown = set(fields) - set(model.model_fields)
        if section == "sampling":
            from common.sampling import BaseSamplerRequest, split_sampling_section  # pyright: ignore[reportMissingImports]

            unknown -= set(BaseSamplerRequest.model_fields)
            split_sampling_section(fields, "the sampling config")
        if unknown:
            raise ValueError(f"Unknown settings in {section}: {unknown}")
    TabbyConfigModel.model_validate(config)


def configure_models(
    config: dict[str, Any], recipe: Path, pins: Path, draft_on: bool, *, check_config: bool = False
) -> None:
    """Resolve model paths and check the verified source and recipe's converted draft."""
    from exl3_artifacts import (
        check_conversion,
        check_source_preparation,
        conversion_path,
        prepared_root,
        source_path,
    )

    data_root = Path("/models")
    lock = exl3_layout.read_object(recipe / "config/models.lock.json")
    target = source_path(data_root, lock["target"])
    prepared = prepared_root(data_root / "recipes" / recipe.name, pins.name or "base")
    if config["model"]["model_name"] != target.name:
        raise ValueError("TabbyAPI model name differs from the locked target ID")
    config["model"]["model_dir"] = str(target.parent)
    if draft_on:
        draft = conversion_path(prepared, lock)
        if config["draft_model"]["draft_model_name"] != draft.name:
            raise ValueError("TabbyAPI draft name differs from the locked output name")
        config["draft_model"]["draft_model_dir"] = str(draft.parent)
    if check_config:
        return
    versions = exl3_layout.read_object(RUNTIME / pins / "container/versions.lock.json")
    if exl3_layout.read_object(Path("/opt/build/versions.lock.json")) != versions:
        raise RuntimeError("Image pins differ from checkout; rebuild the recipe image")
    check_source_preparation(data_root, prepared, lock["target"])
    if draft_on:
        check_conversion(prepared, lock, versions)


def prepare_runtime(source: Path) -> Path:
    """Keep relative runtime writes owned by the invoking user."""
    runtime = Path(tempfile.mkdtemp(prefix="tabby-runtime-"))
    for name in ("templates", "sampler_overrides", "loras"):
        (runtime / name).symlink_to(source / name, target_is_directory=True)
    return runtime


def yaml_dump(config: dict[str, Any]) -> str:
    from io import StringIO

    stream = StringIO()
    YAML().dump(config, stream)
    return stream.getvalue()


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--recipe", type=Path, required=True)
    parser.add_argument("--runtime-pin", help=argparse.SUPPRESS)
    parser.add_argument("--draft", choices=("on", "off"), default="on")
    parser.add_argument("--vision", choices=("on", "off"), default="off")
    parser.add_argument("--context", type=int, default=4096)
    parser.add_argument("--check-config", action="store_true")
    args = parser.parse_args()
    if args.context < 1024 or args.context % 256:
        parser.error("context must be at least 1024 and a multiple of 256")
    recipe = args.recipe.resolve()
    try:
        pins = exl3_layout.selection(recipe, runtime_pin=args.runtime_pin)
    except ValueError as error:
        parser.error(str(error))
    yaml = YAML(typ="safe")
    config = yaml.load(recipe / "config/tabby.yml")
    if not isinstance(config, dict):
        raise RuntimeError(f"{recipe / 'config/tabby.yml'}: expected a YAML mapping")
    apply_overrides(config, args.context, args.vision == "on", args.draft == "on")
    sys.path.append("/repo-scripts")
    configure_models(config, recipe, pins, args.draft == "on", check_config=args.check_config)
    validate_sections(config)
    print(yaml_dump(config), flush=True)
    if args.check_config:
        return
    device, name = gpu.selected_device()
    os.environ["HIP_VISIBLE_DEVICES"] = str(device)
    print(f"Selected {name} (original HIP index {device})", flush=True)
    runtime = prepare_runtime(Path("/opt/src/tabbyAPI"))
    (runtime / "logs").symlink_to(Path("/logs"), target_is_directory=True)
    destination = runtime / "config.yml"
    destination.write_text(yaml_dump(config))
    os.chdir(runtime)
    os.execv(
        sys.executable, [sys.executable, "/opt/src/tabbyAPI/main.py", "--config", str(destination)]
    )


if __name__ == "__main__":
    main()
