"""Pin installed, checkout, and explicitly adopted authorities for retained recipes."""

import json
import os
import stat
import subprocess
from collections.abc import Iterator
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from doctor import read_json
from launcher import instance_name, runtime_identifier
from preparation_jobs import SourceInput, snapshot_source_input
from upgrade_strata import (
    expected_trial_files,
    manifest_path,
    matches_trial_file,
    trial_file_value,
    trial_names,
)


@dataclass(frozen=True)
class RetainedSelections:
    directories: tuple[Path, ...]
    inputs: tuple[SourceInput, ...]


def capture_retained_selections(
    prefix: Path, checkout: Path, recipe: str, *, allow_no_definition: bool = False
) -> RetainedSelections:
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
    if not directories and not allow_no_definition:
        raise ValueError(f"No retained recipe definition for {recipe}")
    if any(snapshot_source_input(Path(pin.path)) != pin for pin in inputs):
        raise ValueError(f"Retained selection changed while reading: {recipe}")
    return RetainedSelections(tuple(directories), tuple(sorted(inputs, key=lambda pin: pin.path)))


@dataclass(frozen=True)
class RetainedTrial:
    runtime: str
    release: str
    checkout: Path
    recipes: tuple[str, ...]
    inputs: tuple[SourceInput, ...]


def capture_retained_trials(common: Path, models: Path) -> tuple[RetainedTrial, ...]:
    """Pin relevant trials in an explicitly identified Git common directory.

    Call under the trial guard. This cannot establish which repositories use
    the same data root; the caller must supply every applicable common directory.
    """
    if not _directory(common) or not models.is_absolute() or models != models.resolve():
        raise ValueError("Retained trial roots must be canonical")
    worktrees = _registered_worktrees(common)
    result: list[RetainedTrial] = []
    for runtime in ("strata", "exllamav3-tabbyapi", "comfyui"):
        directory = common / f"{runtime}-trials"
        if not _directory(directory):
            continue
        for path in sorted(directory.iterdir()):
            if not path.name.endswith(".json"):
                raise ValueError(f"Retained trial registry has an unrecognized entry: {path}")
            identifier = runtime_identifier(f"{runtime}/releases/{path.stem}")
            pin = _pin_required(path)
            state = read_json(path)
            data = _trial_path(state, "models", path)
            if not (data.is_relative_to(models) or models.is_relative_to(data)):
                continue
            if data != models:
                raise ValueError(f"Retained trial uses an overlapping data root: {path}")
            result.append(_capture_trial(common, state, pin, identifier, worktrees))
    if _registered_worktrees(common) != worktrees:
        raise ValueError(f"Retained trial worktree registrations changed: {common}")
    return tuple(result)


def _registered_worktrees(common: Path) -> dict[Path, str]:
    output = _git_trial(common, "--git-dir", str(common), "worktree", "list", "--porcelain", "-z")
    worktrees: dict[Path, str] = {}
    for entry in output.split(b"\0\0"):
        if not entry:
            continue
        first, *details = entry.split(b"\0")
        if not first.startswith(b"worktree "):
            raise ValueError(f"Invalid retained trial worktree registry: {common}")
        path = Path(os.fsdecode(first.removeprefix(b"worktree ")))
        branches = [
            os.fsdecode(item.removeprefix(b"branch "))
            for item in details
            if item.startswith(b"branch ")
        ]
        if len(branches) == 1 and not any(item.startswith(b"prunable") for item in details):
            worktrees[path] = branches[0]
    return worktrees


def _git_trial(directory: Path, *args: str) -> bytes:
    env = {name: value for name, value in os.environ.items() if not name.startswith("GIT_")}
    try:
        return subprocess.check_output(
            ["git", *args], cwd=directory, env=env, stderr=subprocess.PIPE, timeout=10
        )
    except (OSError, subprocess.SubprocessError) as error:
        raise ValueError(f"Cannot inspect retained trial Git identity: {directory}") from error


def _require_trial_worktree(common: Path, checkout: Path, branch: str) -> None:
    top = _git_trial(checkout, "rev-parse", "--show-toplevel")
    actual_common = _git_trial(checkout, "rev-parse", "--path-format=absolute", "--git-common-dir")
    actual_branch = _git_trial(checkout, "symbolic-ref", "--quiet", "HEAD")
    if (top, actual_common, actual_branch) != (
        os.fsencode(checkout) + b"\n",
        os.fsencode(common) + b"\n",
        os.fsencode(branch) + b"\n",
    ):
        raise ValueError(
            f"Retained trial worktree Git identity differs from registration: {checkout}"
        )


def _trial_path(state: dict[str, Any], field: str, record: Path) -> Path:
    value = state.get(field)
    if isinstance(value, str):
        path = Path(value)
        if path.is_absolute() and path.as_posix() == value and ".." not in path.parts:
            _directory(path)
            return path
    raise ValueError(f"Retained trial has invalid {field}: {record}")


def _capture_trial(
    common: Path,
    state: dict[str, Any],
    pin: SourceInput,
    identifier: str,
    worktrees: dict[Path, str],
) -> RetainedTrial:
    record = Path(pin.path)
    runtime, _, release = identifier.split("/")
    checkout = _trial_path(state, "candidate", record)
    branch = f"refs/heads/{runtime}-{release}"
    if worktrees.get(checkout) != branch or not _directory(checkout):
        raise ValueError(
            f"Retained trial candidate is not the registered release worktree: {record}"
        )
    _require_trial_worktree(common, checkout, branch)
    files = state.get("files")
    if not isinstance(files, dict):
        raise ValueError(f"Retained trial generated file list is invalid: {record}")
    recipes = trial_names(files)
    if not recipes or set(files) != expected_trial_files(Path("runtimes") / identifier, recipes):
        raise ValueError(f"Retained trial generated file list is invalid: {record}")
    inputs = {pin}
    for name, expected in files.items():
        path = checkout / name
        inputs.add(_pin_required(path))
        if not matches_trial_file(path, trial_file_value(Path(name), expected)):
            raise ValueError(f"Retained trial generated file differs from its record: {path}")
    inputs.update(_trial_recipe_inputs(state, checkout, identifier, recipes))
    if any(snapshot_source_input(Path(item.path)) != item for item in inputs):
        raise ValueError(f"Retained trial inputs changed: {record}")
    return RetainedTrial(
        runtime,
        release,
        checkout,
        tuple(recipes),
        tuple(sorted(inputs, key=lambda item: item.path)),
    )


def _trial_recipe_inputs(
    state: dict[str, Any], checkout: Path, identifier: str, recipes: list[str]
) -> Iterator[SourceInput]:
    model_locks = state.get("model_locks", {})
    if (
        not isinstance(model_locks, dict)
        or not set(model_locks) <= set(recipes)
        or (not identifier.startswith("strata/") and set(model_locks) != set(recipes))
    ):
        raise ValueError(f"Retained trial model snapshots are invalid: {checkout}")
    for recipe in recipes:
        instance_name(recipe)
        manifest = checkout / manifest_path(recipe)
        if read_json(manifest).get("runtime") != identifier:
            raise ValueError(f"Retained trial has a different runtime selection: {manifest}")
        yield from _selection_inputs(checkout, manifest.parent)
        lock = manifest.with_name("models.lock.json")
        selected_lock = read_json(lock)
        if recipe in model_locks and selected_lock != model_locks[recipe]:
            raise ValueError(f"Retained trial model lock differs from its record: {lock}")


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
