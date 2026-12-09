"""Pin installed, checkout, and explicitly adopted authorities for retained recipes."""

import json
import stat
from collections.abc import Iterator
from dataclasses import dataclass
from pathlib import Path

from doctor import read_json
from launcher import instance_name, runtime_identifier
from preparation_jobs import SourceInput, snapshot_source_input


@dataclass(frozen=True)
class RetainedSelections:
    directories: tuple[Path, ...]
    inputs: tuple[SourceInput, ...]


def capture_retained_selections(prefix: Path, checkout: Path, recipe: str) -> RetainedSelections:
    """Pin the named recipe's base, installed, rollback and adopted definitions.

    Missing adopted selections block instead of falling back. The caller must
    coordinate selection writers and compare a fresh snapshot before use.
    """
    instance_name(recipe)
    if not _directory(checkout):
        raise ValueError(f"Missing retained checkout: {checkout}")
    adopted, stack = _adopted_checkouts(prefix, recipe)
    inputs = [stack] if stack else []
    directories: list[Path] = []
    for source in dict.fromkeys((checkout, prefix / "app", prefix / "app.prev", *adopted)):
        selected = _recipe_config(source, recipe)
        if selected is None:
            if source in adopted:
                raise ValueError(f"Missing adopted recipe {recipe}: {source}")
            continue
        directories.append(selected.parent)
        inputs.extend(_selection_inputs(source, selected))
    if not directories:
        raise ValueError(f"No retained recipe definition for {recipe}")
    if any(snapshot_source_input(Path(pin.path)) != pin for pin in inputs):
        raise ValueError(f"Retained selection changed while reading: {recipe}")
    return RetainedSelections(tuple(directories), tuple(sorted(inputs, key=lambda pin: pin.path)))


def _adopted_checkouts(prefix: Path, recipe: str) -> tuple[tuple[Path, ...], SourceInput | None]:
    registry = prefix / "selections"
    if not _directory(prefix) or not _directory(registry):
        return (), None
    path = registry / f"{recipe}.json"
    if not _regular_file(path):
        return (), None
    pin = snapshot_source_input(path)
    try:
        entries = json.loads(path.read_text())
    except (OSError, ValueError) as error:
        raise ValueError(f"Invalid retained selection stack: {path}: {error}") from error
    if not isinstance(entries, list) or any(not isinstance(value, str) for value in entries):
        raise ValueError(f"Invalid retained selection stack: {path}")
    checkouts: list[Path] = []
    for value in entries:
        checkout = Path(value)
        if checkout.as_posix() != value or not _directory(checkout):
            raise ValueError(f"Missing adopted checkout for {recipe}: {checkout}")
        checkouts.append(checkout)
    return tuple(checkouts), pin


def _recipe_config(checkout: Path, recipe: str) -> Path | None:
    path = checkout
    for name in ("recipes", recipe, "config"):
        if not _directory(path):
            return None
        path /= name
    return path if _directory(path) and _regular_file(path / "launch.json") else None


def _selection_inputs(checkout: Path, config: Path) -> Iterator[SourceInput]:
    manifest = config / "launch.json"
    yield snapshot_source_input(manifest)
    runtime = runtime_identifier(read_json(manifest).get("runtime"))
    yield _pin_required(config / "models.lock.json")
    selected = checkout
    for segment in ("runtimes", *Path(runtime).parts):
        selected /= segment
        if not _directory(selected):
            raise ValueError(f"Missing retained runtime directory: {selected}")
    yield _pin_required(selected / "runtime.json")
    container = selected / "container"
    if not _directory(container):
        raise ValueError(f"Missing retained runtime directory: {container}")
    yield _pin_required(container / "versions.lock.json")
    workflows = config / "workflows"
    if _directory(workflows):
        for lock in sorted(workflows.iterdir()):
            if lock.name.endswith(".lock.json"):
                yield _pin_required(lock)


def _pin_required(path: Path) -> SourceInput:
    if not _regular_file(path):
        raise ValueError(f"Missing retained selection input: {path}")
    return snapshot_source_input(path)


def _directory(path: Path) -> bool:
    return _named_entry(path, directory=True)


def _regular_file(path: Path) -> bool:
    return _named_entry(path, directory=False)


def _named_entry(path: Path, *, directory: bool) -> bool:
    if not path.is_absolute() or ".." in path.parts or "\x00" in str(path):
        raise ValueError(f"Invalid retained selection path: {path}")
    try:
        info = path.lstat()
    except FileNotFoundError:
        if path.parent != path:
            _directory(path.parent)
        return False
    if stat.S_ISLNK(info.st_mode) or path != path.resolve(strict=True):
        raise ValueError(f"Redirected retained selection: {path}")
    if not (stat.S_ISDIR(info.st_mode) if directory else stat.S_ISREG(info.st_mode)):
        raise ValueError(f"Unexpected retained selection entry type: {path}")
    return True
