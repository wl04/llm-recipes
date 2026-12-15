"""Personal recipe membership and isolated observations of the bundled catalog."""

import json
import os
from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from pathlib import Path

from launcher import Recipe, discover_recipes, instance_name
from lifecycle_locks import file_guard
from paths import recipe_data_dir
from prepare_comfyui_models import load_smoke_checkpoint, verify_checkpoint
from private_records import read_bounded_record, replace_private_record

SCHEMA_VERSION = 1
PREFERENCES_FILE = "recipes.json"


def _membership(ids: Iterable[str]) -> tuple[str, ...]:
    names = tuple(instance_name(name) for name in ids)
    if len(set(names)) != len(names):
        raise ValueError("Recipe preferences contain duplicate IDs")
    return tuple(sorted(names))


def read_membership(prefix: Path) -> tuple[str, ...] | None:
    """Return None only when the user has not saved a selection."""
    path = prefix / "preferences" / PREFERENCES_FILE
    try:
        record = json.loads(read_bounded_record(path))
    except FileNotFoundError:
        return None
    except (OSError, ValueError) as error:
        raise ValueError(f"Cannot read recipe preferences: {error}") from error
    if (
        not isinstance(record, dict)
        or type(record.get("schema_version")) is not int
        or record["schema_version"] != SCHEMA_VERSION
    ):
        raise ValueError(f"Unsupported recipe preferences: {path}")
    names = record.get("selected")
    if not isinstance(names, list) or not all(isinstance(name, str) for name in names):
        raise ValueError(f"Expected a list of recipe IDs: {path}")
    return _membership(names)


def save_membership(
    prefix: Path, selected: Iterable[str], *, expected: tuple[str, ...] | None
) -> None:
    """Save the reviewed membership without overwriting changed or invalid preferences."""
    names = _membership(selected)
    directory = prefix / "preferences"
    with file_guard(directory / "recipes.lock", exclusive=True):
        if read_membership(prefix) != expected:
            raise ValueError("Recipe selection changed. Reopen the catalog and review it again.")
        content = json.dumps({"schema_version": SCHEMA_VERSION, "selected": names}, indent=2) + "\n"
        descriptor = os.open(directory, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
        try:
            replace_private_record(descriptor, PREFERENCES_FILE, content.encode())
        finally:
            os.close(descriptor)


@dataclass(frozen=True)
class CatalogEntry:
    recipe: Recipe | None
    archived: bool = False
    reason: str = ""


@dataclass(frozen=True)
class LibraryObservation:
    membership: tuple[str, ...] | None
    entries: dict[str, CatalogEntry]


def _observe_entry(recipes: Path, prefix: Path, name: str, *, canonical: bool) -> CatalogEntry:
    folder = recipes / name
    archived = False
    try:
        if folder.is_symlink() or not folder.is_dir():
            return CatalogEntry(None, reason="Recipe is not in this catalog")
        try:
            metadata = json.loads(read_bounded_record(folder / "catalog.json"))
        except FileNotFoundError:
            metadata = {"status": "active"}
        if not isinstance(metadata, dict) or metadata.get("status") not in ("active", "archived"):
            raise ValueError("catalog.json must declare an active or archived status")
        archived = metadata["status"] == "archived"
        recipe = discover_recipes(
            recipes, name=name, prefix=prefix, bounded=True, local=not canonical
        )[name]
    except (OSError, ValueError, KeyError, RuntimeError) as error:
        return CatalogEntry(None, archived, reason=str(error))
    return CatalogEntry(recipe, archived)


def observe_library(recipes: Path, prefix: Path, *, canonical: bool = False) -> LibraryObservation:
    """Resolve only selected recipe IDs, keeping failed members visible."""
    membership = read_membership(prefix)
    entries = {
        name: _observe_entry(recipes, prefix, name, canonical=canonical)
        for name in membership or ()
    }
    return LibraryObservation(membership, entries)


def observe_catalog(recipes: Path, prefix: Path, *, canonical: bool = False) -> LibraryObservation:
    """Read the local catalog independently of membership and without probing readiness."""
    membership = read_membership(prefix)
    ids = set(membership or ())
    entries = {}
    with os.scandir(recipes) as children:
        for child in children:
            try:
                if (
                    child.is_dir(follow_symlinks=False)
                    and (Path(child.path) / "config/launch.json").exists()
                ):
                    ids.add(child.name)
            except OSError as error:
                entries[child.name] = CatalogEntry(None, reason=str(error))
    for name in sorted(ids - entries.keys()):
        try:
            instance_name(name)
        except ValueError as error:
            entries[name] = CatalogEntry(None, reason=str(error))
        else:
            entries[name] = _observe_entry(recipes, prefix, name, canonical=canonical)
    return LibraryObservation(membership, entries)


def _has_smoke_checkpoint(recipe: Recipe, data: Path) -> bool:
    try:
        checkpoint = load_smoke_checkpoint(recipe.directory)
        verify_checkpoint(checkpoint, checkpoint.path(data), checksum=False)
    except OSError, TypeError, ValueError:
        return False
    return True


def suggest_membership(
    names: Iterable[str], entries: Mapping[str, CatalogEntry], data: Path
) -> tuple[str, ...]:
    """Suggest existing local use without treating it as membership or ownership."""
    suggestions = []
    for name in names:
        if (entry := entries.get(name)) is not None:
            if entry.recipe is None:
                continue
            if entry.recipe.selection is not None or (
                entry.recipe.adapter == "comfyui" and _has_smoke_checkpoint(entry.recipe, data)
            ):
                suggestions.append(name)
                continue
        prepared = recipe_data_dir(data, name) / "prepared"
        try:
            if next(prepared.iterdir(), None) is not None:
                suggestions.append(name)
        except OSError:
            continue
    return tuple(suggestions)
