"""Collect independent payload claims for retained recipe layouts."""

import re
import stat
from collections.abc import Iterable, Iterator
from pathlib import Path
from typing import Any, Literal

from doctor import read_json
from launcher import Recipe
from model_artifacts import FileClaim
from prepare_comfyui_models import Checkpoint, load_workflow, parse_checkpoint


def comfyui_claims(recipe_directories: Iterable[Path]) -> dict[str, FileClaim]:
    """Collect smoke and workflow pins from selections sharing a recipe data root.

    The caller supplies all applicable, independently identified selections and
    must keep their inputs stable. No claims are inferred from model bytes.
    """
    claims: dict[str, FileClaim] = {}
    for recipe in recipe_directories:
        for checkpoint in _checkpoints(recipe):
            name = checkpoint.relative_path
            claim: FileClaim = {"size": checkpoint.size_bytes, "sha256": checkpoint.sha256}
            if claims.setdefault(name, claim) != claim:
                raise ValueError(f"Conflicting retained claims for {name}: {recipe}")
    return claims


def exl3_claims(
    recipe: Recipe, consumer: Path, component: Literal["target", "draft", "converted"]
) -> dict[str, FileClaim]:
    """Bind a retained EXL3 component to its own receipt and selected recipe locks.

    The caller supplies the independently identified selection and stable consumer
    root. A receipt reached through a donor symlink cannot establish a claim.
    """
    if (recipe.adapter, recipe.engine) != ("tabbyapi", "exllamav3"):
        raise ValueError(f"Not an EXL3 selection: {recipe.directory}")
    lock = _read_exl3_metadata(recipe.directory / "config/models.lock.json", "model lock")
    spec = _exl3_source(lock, "target" if component == "target" else "draft")
    relative = Path(spec["directory"])
    if component == "converted":
        conversion = lock.get("conversion")
        if not isinstance(conversion, dict) or not _flat_name(conversion.get("directory")):
            raise ValueError("Invalid EXL3 conversion directory")
        relative = Path(conversion["directory"])
        if "/" in recipe.runtime:
            relative = Path("prepared") / recipe.runtime_directory.name / relative
    receipt_path = consumer / relative / "prepared.json"
    receipt = _read_exl3_metadata(receipt_path, "receipt")
    if receipt.get("source") != spec:
        raise ValueError(f"EXL3 source lock differs from receipt: {receipt_path}")
    hashes = receipt.get("sha256")
    if (
        not isinstance(hashes, dict)
        or "config.json" not in hashes
        or any(not _flat_name(name) or not _digest(digest) for name, digest in hashes.items())
        or not any(name.endswith(".safetensors") for name in hashes)
    ):
        raise ValueError(f"Invalid EXL3 receipt checksums: {receipt_path}")
    if component == "converted":
        _require_exl3_conversion(recipe, lock, receipt, receipt_path)
    elif set(hashes) != set(spec["files"]):
        raise ValueError(f"EXL3 download inventory differs from source lock: {receipt_path}")
    return _exl3_file_claims(relative, hashes, receipt, receipt_path)


def _exl3_source(lock: dict[str, Any], component: str) -> dict[str, Any]:
    spec = lock.get(component)
    if not isinstance(spec, dict) or not _flat_name(spec.get("directory")):
        raise ValueError(f"Invalid EXL3 {component} source directory")
    repository, revision, files = (spec.get(key) for key in ("repo_id", "revision", "files"))
    if (
        not isinstance(repository, str)
        or not re.fullmatch(r"[\w-][\w.-]*/[\w-][\w.-]*", repository, re.ASCII)
        or not isinstance(revision, str)
        or not re.fullmatch(r"[0-9a-f]{40}", revision)
        or not isinstance(files, list)
        or not files
        or any(not _flat_name(name) for name in files)
        or len(set(files)) != len(files)
    ):
        raise ValueError(f"Invalid EXL3 {component} source lock")
    return spec


def _require_exl3_conversion(
    recipe: Recipe, lock: dict[str, Any], receipt: dict[str, Any], path: Path
) -> None:
    build = _read_exl3_metadata(
        recipe.runtime_directory / "container/versions.lock.json", "build lock"
    )
    target = _exl3_source(lock, "target")
    arguments = lock["conversion"].get("arguments")
    recorded = receipt.get("arguments")
    if (
        not build
        or receipt.get("build") != build
        or receipt.get("target", target) != target
        or not isinstance(arguments, list)
        or not arguments
        or not isinstance(recorded, list)
        or not all(isinstance(argument, str) for argument in recorded)
        or recorded[-len(arguments) :] != arguments
    ):
        raise ValueError(f"EXL3 conversion lock differs from receipt: {path}")


def _exl3_file_claims(
    relative: Path, hashes: dict[str, str], receipt: dict[str, Any], path: Path
) -> dict[str, FileClaim]:
    inventory = receipt.get("inventory")
    if "inventory" in receipt and (
        not isinstance(inventory, dict) or set(inventory) != set(hashes)
    ):
        raise ValueError(f"Incomplete EXL3 receipt inventory: {path}")
    claims: dict[str, FileClaim] = {}
    for name, digest in hashes.items():
        key = (relative / name).as_posix()
        if inventory is None:
            claims[key] = {"sha256": digest}
            continue
        record = inventory[name]
        if (
            not isinstance(record, dict)
            or record.get("sha256") != digest
            or type(record.get("size")) is not int
            or record["size"] <= 0
        ):
            raise ValueError(f"EXL3 receipt inventory differs for {name}: {path}")
        claims[key] = {"size": record["size"], "sha256": digest}
    return claims


def _flat_name(value: object) -> bool:
    return isinstance(value, str) and value not in {"", ".", ".."} and Path(value).name == value


def _digest(value: object) -> bool:
    return isinstance(value, str) and re.fullmatch(r"[0-9a-f]{64}", value) is not None


def _read_exl3_metadata(path: Path, label: str) -> dict[str, Any]:
    _require_lock(path, f"EXL3 {label}")
    return read_json(path)


def _checkpoints(recipe: Path) -> Iterator[Checkpoint]:
    config = recipe / "config"
    smoke = config / "models.lock.json"
    _require_lock(smoke)
    yield parse_checkpoint(read_json(smoke), smoke)
    workflows = config / "workflows"
    try:
        info = workflows.lstat()
    except FileNotFoundError:
        return
    if not stat.S_ISDIR(info.st_mode):
        raise ValueError(f"Not a real ComfyUI workflow directory: {workflows}")
    for lock in sorted(workflows.iterdir()):
        if lock.name.endswith(".lock.json"):
            _require_lock(lock)
            yield from load_workflow(lock)


def _require_lock(path: Path, label: str = "ComfyUI lock") -> None:
    try:
        canonical = path.resolve(strict=True)
        info = path.lstat()
    except OSError as error:
        raise ValueError(f"Cannot inspect {label}: {path}: {error}") from error
    if not path.is_absolute() or canonical != path:
        raise ValueError(f"Redirected {label}: {path}")
    if not stat.S_ISREG(info.st_mode):
        raise ValueError(f"Not a regular {label}: {path}")
