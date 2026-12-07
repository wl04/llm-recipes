"""Merge an explicitly configured recipe into the invoking user's Pi model registry."""

import copy
import fcntl
import json
import os
import shutil
import stat
import tempfile
from pathlib import Path
from typing import Any

from pi_json import PiDocument


def _object(value: object, field: str) -> dict[str, Any]:
    if not isinstance(value, dict):
        raise ValueError(f"{field} must be an object")
    return value


def _models(provider: dict[str, Any]) -> list[dict[str, Any]]:
    models = provider.setdefault("models", [])
    if not isinstance(models, list) or not all(
        isinstance(m, dict) and isinstance(m.get("id"), str) for m in models
    ):
        raise ValueError("expected a models array with a string id on each model")
    if len({m["id"] for m in models}) != len(models):
        raise ValueError("duplicate model IDs in provider")
    return models


def _fill_defaults(target: dict[str, Any], defaults: dict[str, Any]) -> None:
    for key, value in defaults.items():
        if key not in target:
            target[key] = value
        elif isinstance(value, dict) and isinstance(target[key], dict):
            _fill_defaults(target[key], value)


def _merge_entry(
    document: dict[str, Any],
    key: str,
    defaults: dict[str, Any],
    model: dict[str, Any],
    url: str,
    context: int,
    vision: str,
) -> None:
    providers = _object(document.setdefault("providers", {}), "providers")
    provider = _object(providers.setdefault(key, {}), key)
    existing = _models(provider)
    other_ids = {m["id"] for m in existing} | _object(
        provider.get("modelOverrides", {}), "modelOverrides"
    ).keys()
    if provider.get("baseUrl") != url and other_ids - {model["id"]}:
        raise ValueError(f"changing {key}.baseUrl would redirect other models")

    _fill_defaults(provider, defaults)
    provider["baseUrl"] = url
    current = next((m for m in existing if m["id"] == model["id"]), None)
    if current is None:
        current = {}
        existing.append(current)
    _fill_defaults(current, model)
    current.update(
        name=model["name"],
        contextWindow=context,
        input=["text"] if vision == "off" else ["text", "image"],
    )


def sync_recipe(template: Path, port: int, context: int, vision: str) -> None:
    if shutil.which("pi") is None or not template.is_file():
        return

    path = template
    try:
        recipe = _object(json.loads(template.read_text()), "recipe")
        entries = _object(recipe.get("providers"), "providers")
        if len(entries) != 1:
            raise ValueError("a launch recipe must describe one Pi provider")
        key, defaults = next(iter(entries.items()))
        defaults = _object(defaults, key).copy()
        models = _models(defaults)
        if len(models) != 1 or not isinstance(models[0].get("name"), str):
            raise ValueError("a launch recipe must describe one named Pi model")
        del defaults["models"]
        model = models[0]
        url = f"http://127.0.0.1:{port}/v1"

        agent = os.environ.get("PI_CODING_AGENT_DIR") or "~/.pi/agent"
        path = (Path(agent).expanduser() / "models.json").resolve()
        path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        directory = os.open(path.parent, os.O_DIRECTORY)
        try:
            fcntl.flock(directory, fcntl.LOCK_EX)
            try:
                original = path.read_text(encoding="utf-8-sig")
            except FileNotFoundError:
                original = "{}"
            stored = PiDocument(original)
            document = copy.deepcopy(_object(stored.data, "models.json"))
            _merge_entry(document, key, defaults, model, url, context, vision)
            if document != stored.data:
                with tempfile.NamedTemporaryFile(
                    mode="w", encoding="utf-8", dir=path.parent, delete_on_close=False
                ) as temporary:
                    if path.exists():
                        os.fchmod(temporary.fileno(), stat.S_IMODE(path.stat().st_mode))
                    if original == stored.json:
                        json.dump(document, temporary, indent=2, ensure_ascii=False)
                        temporary.write("\n")
                    else:
                        temporary.write(stored.render(document))
                    temporary.close()
                    os.replace(temporary.name, path)
        finally:
            os.close(directory)
    except (OSError, ValueError) as error:
        raise ValueError(f"Pi configuration at {path}: {error}") from error
