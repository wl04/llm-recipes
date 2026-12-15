"""Resolve the recipe's selected ExLlamaV3 build and its generated artifacts."""

import json
import re
import sys
from pathlib import Path
from typing import Any


def read_object(path: Path) -> dict[str, Any]:
    try:
        value = json.loads(path.read_text())
    except (OSError, ValueError) as error:
        raise ValueError(f"Cannot read {path}: {error}") from error
    if not isinstance(value, dict):
        raise ValueError(f"Expected a JSON object in {path}")
    return value


def _manifest_runtime(recipe: Path) -> str:
    path = recipe / "config/launch.json"
    try:
        data = json.loads(path.read_text())
    except json.JSONDecodeError as error:
        raise ValueError(
            f"{path}: launch settings are not readable: invalid JSON at line {error.lineno}"
        ) from error
    except OSError as error:
        raise ValueError(f"{path}: launch settings are not readable: {error}") from error
    if not isinstance(data, dict):
        raise ValueError(f"{path} must contain a JSON object")
    runtime = data.get("runtime")
    if not isinstance(runtime, str):
        raise ValueError(f'{path}: recipe launch settings have no "runtime" field')
    return runtime


def selection(recipe: Path, runtime_pin: str | None = None) -> Path:
    """Return the pin directory relative to the runtime's build context."""
    runtime = _manifest_runtime(recipe) if runtime_pin is None else runtime_pin
    if runtime == "exllamav3-tabbyapi":
        return Path(".")
    if not re.fullmatch(r"exllamav3-tabbyapi/releases/v[0-9][A-Za-z0-9.-]*", runtime):
        subject = "recipe" if runtime_pin is None else "runtime pin"
        raise ValueError(f"{recipe}: expected an exllamav3-tabbyapi {subject}")
    return Path(runtime).relative_to("exllamav3-tabbyapi")


def check_inventory(folder: Path, names: set[str]) -> None:
    """Verify the published EXL3 file list and any referenced weight shards."""
    from model_artifacts import check_exl3_inventory

    check_exl3_inventory(folder, names)


if __name__ == "__main__":
    # The host preparation wrapper needs the same image as the recipe launcher.
    pins = Path(__file__).resolve().parents[1] / selection(Path(sys.argv[1]))
    print(read_object(pins / "runtime.json")["image"])
