"""Read and pin verified, recipe-scoped runtime selections without Docker or Git."""

import hashlib
import json
import re
import stat
from collections.abc import Iterator
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any


def runtime_identifier(value: object) -> str:
    """Validate a runtime name or release path relative to the runtimes directory."""
    if not isinstance(value, str) or not re.fullmatch(
        r"(?:[a-z0-9][a-z0-9-]*|"
        r"(?:strata|exllamav3-tabbyapi|comfyui|radiance)/releases/v[0-9][A-Za-z0-9.-]*)",
        value,
    ):
        raise ValueError("invalid runtime identifier")
    return value


def immutable_image(value: object) -> str:
    if not isinstance(value, str) or not re.fullmatch(r"sha256:[a-f0-9]{64}", value):
        raise ValueError("Expected an immutable Docker image ID")
    return value


def _hash(value: object) -> str:
    return hashlib.sha256(json.dumps(value, sort_keys=True).encode()).hexdigest()


def _digest(value: object) -> str:
    if not isinstance(value, str) or not re.fullmatch(r"[a-f0-9]{64}", value):
        raise ValueError("Expected a SHA-256 fingerprint")
    return value


def _absolute(value: object) -> str:
    if not isinstance(value, str) or "\x00" in value:
        raise ValueError("Expected an absolute selection path")
    path = Path(value)
    if not path.is_absolute() or ".." in path.parts or str(path) != value:
        raise ValueError(f"Expected a canonical selection path: {value}")
    return value


def _entry(path: Path, *, directory: bool, missing: bool = False) -> bool:
    if path.resolve() != path:
        raise ValueError(f"Redirected runtime selection input: {path}")
    try:
        info = path.lstat()
    except FileNotFoundError:
        if missing and not path.is_symlink():
            return False
        raise
    if not (stat.S_ISDIR(info.st_mode) if directory else stat.S_ISREG(info.st_mode)):
        raise ValueError(f"Unexpected runtime selection input: {path}")
    return True


def _file(path: Path) -> bytes:
    _entry(path, directory=False)
    return path.read_bytes()


def _files(path: Path) -> Iterator[Path]:
    _entry(path, directory=True)
    for child in sorted(path.iterdir()):
        if child.name == "__pycache__":
            continue
        if not child.is_symlink() and child.is_dir():
            yield from _files(child)
        else:
            yield child


def recipe_inputs(recipe: Path) -> str:
    """Fingerprint launch settings and recipe configuration, excluding only the runtime selector."""
    config = recipe / "config"
    manifest = config / "launch.json"
    launch = json.loads(_file(manifest))
    del launch["runtime"]
    return _hash(
        [
            launch,
            [
                (str(path.relative_to(config)), hashlib.sha256(_file(path)).hexdigest())
                for path in _files(config)
                if path != manifest
            ],
        ]
    )


def runtime_input_files(directory: Path, source: Path) -> set[Path]:
    """Identify the runtime's build, serving, and preparation closure."""
    descriptor = directory / "runtime.json"
    lock = directory / "container/versions.lock.json"
    _entry(lock, directory=False)
    trees = {directory / "container", source / "container", source / "scripts"}
    workflows = source / "workflows"
    if _entry(workflows, directory=True, missing=True):
        trees.add(workflows)
    files = {
        descriptor,
        *(
            path
            for tree in trees
            if _entry(tree, directory=True, missing=True)
            for path in _files(tree)
        ),
    }
    if directory != source:
        files.discard(source / "container/versions.lock.json")
        if source.name == "comfyui" and (directory / "container/requirements.lock") in files:
            files.discard(source / "container/requirements.lock")
    # Shared helpers imported by the container entry points are part of the release too.
    scripts = source.parents[1] / "scripts"
    helper_names = {
        "strata": ("atomic_rename.py", "container_process.py", "model_artifacts.py", "paths.py"),
        "exllamav3-tabbyapi": (
            "atomic_rename.py",
            "exl3_artifacts.py",
            "model_artifacts.py",
            "paths.py",
        ),
        "comfyui": ("container_process.py",),
    }
    helpers = [scripts / name for name in helper_names.get(source.name, ())]
    files.update(path for path in helpers if _entry(path, directory=False, missing=True))
    return files


def runtime_inputs(directory: Path, source: Path) -> str:
    return _hash(
        [
            (str(path.relative_to(source.parents[1])), hashlib.sha256(_file(path)).hexdigest())
            for path in sorted(runtime_input_files(directory, source))
        ]
    )


def installed_registry(snapshot: Path) -> str:
    stamp = json.loads(_file(snapshot / "VERSION"))
    if not isinstance(stamp, dict) or not stamp.get("trial_registry"):
        raise ValueError(f"Installed snapshot has no trial registry: {snapshot}; reinstall it")
    return _absolute(stamp["trial_registry"])


@dataclass(frozen=True)
class RuntimePin:
    runtime: str
    source: str  # "installed" follows the active snapshot; other values name a trial checkout.
    image: str
    inputs: str

    def directory(self, snapshot: Path) -> Path:
        root = snapshot if self.source == "installed" else Path(self.source)
        return root / "runtimes" / self.runtime


@dataclass(frozen=True)
class Adoption:
    trial: str
    smoke: str
    pin: RuntimePin


@dataclass(frozen=True)
class SelectionStack:
    recipe: str
    registry: str
    models: str
    recipe_inputs: str
    baseline: RuntimePin
    entries: tuple[Adoption, ...]
    restore_baseline: bool = False

    @property
    def active(self) -> RuntimePin:
        return self.entries[-1].pin if self.entries else self.baseline

    def record(self) -> dict[str, object]:
        contents = asdict(self)
        return {"version": 1, "contents": contents, "sha256": _hash(contents)}


def _fields(value: object, *fields: str) -> dict[str, Any]:
    if not isinstance(value, dict) or set(value) != set(fields):
        raise ValueError("Unknown runtime selection fields")
    return value


def _pin(value: object) -> RuntimePin:
    fields = _fields(value, "runtime", "source", "image", "inputs")
    source = fields["source"]
    return RuntimePin(
        runtime_identifier(fields["runtime"]),
        "installed" if source == "installed" else _absolute(source),
        immutable_image(fields["image"]),
        _digest(fields["inputs"]),
    )


def _adoption(value: object) -> Adoption:
    fields = _fields(value, "trial", "smoke", "pin")
    trial = _absolute(fields["trial"])
    pin = _pin(fields["pin"])
    if "/releases/" not in pin.runtime or pin.source not in (trial, "installed"):
        raise ValueError("Adoption must name an exact release and its verified source")
    return Adoption(trial, _digest(fields["smoke"]), pin)


def selection_path(prefix: Path, recipe: str) -> Path:
    if not re.fullmatch(r"[a-z0-9][a-z0-9_.-]{0,159}", recipe):
        raise ValueError(f"Invalid recipe ID: {recipe}")
    return prefix / "selections" / (recipe + ".json")


def read_selection(prefix: Path, recipe: str) -> SelectionStack | None:
    path = selection_path(prefix, recipe)
    try:
        if not _entry(path.parent, directory=True, missing=True) or not _entry(
            path, directory=False, missing=True
        ):
            return None
        saved = json.loads(_file(path))
        if saved == []:  # An empty legacy stack has no selected runtime.
            return None
        record = _fields(saved, "version", "contents", "sha256")
        fields = _fields(
            record["contents"],
            "recipe",
            "registry",
            "models",
            "recipe_inputs",
            "baseline",
            "entries",
            "restore_baseline",
        )
        if type(record["version"]) is not int or record["version"] != 1:
            raise ValueError("Unknown runtime selection version")
        if record["sha256"] != _hash(fields) or fields["recipe"] != recipe:
            raise ValueError("Runtime selection receipt does not match this recipe")
        if not isinstance(fields["entries"], list) or type(fields["restore_baseline"]) is not bool:
            raise ValueError("Invalid runtime selection stack")
        baseline = _pin(fields["baseline"])
        entries = tuple(_adoption(value) for value in fields["entries"])
        if (
            baseline.source != "installed"
            or not (entries or fields["restore_baseline"])
            or len({entry.trial for entry in entries}) != len(entries)
        ):
            raise ValueError("Invalid runtime selection history")
        return SelectionStack(
            recipe,
            _absolute(fields["registry"]),
            _absolute(fields["models"]),
            _digest(fields["recipe_inputs"]),
            baseline,
            entries,
            fields["restore_baseline"],
        )
    except (OSError, ValueError, RuntimeError) as error:
        raise ValueError(
            f"Unverified local runtime selection: {path}: {error}. "
            "Preserve the record and restore verified inputs, or back it up outside selections "
            "before explicitly returning to the published pin."
        ) from error
