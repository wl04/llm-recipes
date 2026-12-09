"""Collect independent payload claims for retained recipe layouts."""

import re
import stat
from collections.abc import Iterable, Iterator, Mapping
from pathlib import Path
from typing import Any, Literal

from doctor import read_json, strata_weight_path
from launcher import Recipe
from model_artifacts import FileClaim, strata_mtp_inputs, strata_pack_inputs, strata_pack_path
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
    lock = _read_metadata(recipe.directory / "config/models.lock.json", "EXL3 model lock")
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
    receipt = _read_metadata(receipt_path, "EXL3 receipt")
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
    build = _read_metadata(
        recipe.runtime_directory / "container/versions.lock.json", "EXL3 build lock"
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


def strata_claims(
    recipe: Recipe,
    models: Path,
    component: Literal["weights", "pack", "mtp", "mtp_gguf"],
    *,
    mtp_tensors: Mapping[str, str] | None = None,
) -> dict[str, FileClaim]:
    """Collect Strata claims relative to the data root, including shared projectors.

    Generated outputs require the selected preparation's recorded file hashes;
    present bytes or a legacy owner record alone cannot supply those claims.
    MTP claims also require the independently pinned tensor table from the
    selected engine, not a table copied out of the artifact receipt.
    """
    if (recipe.adapter, recipe.engine) != ("strata", "strata") or not _flat_name(recipe.name):
        raise ValueError(f"Not a valid Strata selection: {recipe.directory}")
    lock = _read_metadata(recipe.directory / "config/models.lock.json", "Strata model lock")
    if component == "weights":
        return _strata_locked_weights(recipe, models, lock)
    prepared = recipe.data_subpath
    if "/" in recipe.runtime:
        prepared = prepared / "prepared" / recipe.runtime_directory.name
    if component == "pack":
        if not isinstance(lock.get("pack", {}), dict):
            raise ValueError("Invalid Strata pack lock")
        layout = strata_pack_path(lock)
    else:
        layout = Path("mtp/rt" if component == "mtp" else "mtp")
    inputs = _strata_artifact_inputs(lock, component, mtp_tensors)
    records = _strata_output_records(recipe, models / prepared, lock, component, inputs)
    if component == "mtp_gguf" and set(records) != {f"mtp-{inputs['expert_quantization']}.gguf"}:
        raise ValueError(f"Strata MTP intermediate differs from the quantization lock: {prepared}")
    claims: dict[str, FileClaim] = {}
    for name, record in records.items():
        relative = _relative_name(name, "Strata output")
        claims[(prepared / layout / relative).as_posix()] = _sized_claim(record, "size", name)
    return claims


def _strata_locked_weights(
    recipe: Recipe, models: Path, lock: dict[str, Any]
) -> dict[str, FileClaim]:
    files = lock.get("files")
    if not isinstance(files, list) or not files:
        raise ValueError("Missing Strata weight file lock")
    claims: dict[str, FileClaim] = {}
    projector = lock.get("projector")
    if "projector" in lock:
        if not isinstance(projector, dict) or not _flat_name(projector.get("source")):
            raise ValueError("Invalid Strata projector source")
        path = _relative_name(projector.get("path"), "Strata projector")
        if (
            path.parts[0] != "projectors"
            or path.suffix != ".gguf"
            or path.name == projector["source"]
        ):
            raise ValueError(f"Invalid Strata projector output: {path}")
        claims[path.as_posix()] = _sized_claim(projector, "size_bytes", str(path))
    root = models / recipe.data_subpath
    paths: set[str] = set()
    for file in files:
        if not isinstance(file, dict):
            raise ValueError("Invalid Strata weight record")
        name = _relative_name(file.get("path"), "Strata weight").as_posix()
        key = strata_weight_path(root, lock, name).relative_to(models).as_posix()
        if key in claims:
            raise ValueError(f"Duplicate Strata weight path: {key}")
        claims[key] = _sized_claim(file, "size_bytes", name)
        paths.add(name)
    if projector and projector["source"] not in paths:
        raise ValueError("Missing locked Strata projector source")
    return claims


def _strata_artifact_inputs(
    lock: dict[str, Any], component: str, mtp_tensors: Mapping[str, str] | None
) -> dict[str, Any]:
    try:
        if component == "pack":
            return strata_pack_inputs(lock, lock.get("projector"))
        inputs = strata_mtp_inputs(lock)
    except (KeyError, TypeError) as error:
        raise ValueError(f"Invalid Strata {component} inputs in model lock") from error
    if not all(isinstance(value, str) and value for value in inputs.values()) or not re.fullmatch(
        r"[a-z0-9_]+", inputs["expert_quantization"]
    ):
        raise ValueError(f"Invalid Strata {component} inputs in model lock")
    if not mtp_tensors or any(
        not _flat_name(name) or not _digest(digest) for name, digest in mtp_tensors.items()
    ):
        raise ValueError("Missing complete pinned Strata MTP tensor checksums")
    return {**inputs, "tensors": dict(mtp_tensors)}


def _strata_output_records(
    recipe: Recipe, prepared: Path, lock: dict[str, Any], component: str, inputs: dict[str, Any]
) -> dict[str, Any]:
    build = _read_metadata(
        recipe.runtime_directory / "container/versions.lock.json", "Strata build lock"
    )
    owner = _read_metadata(prepared / "prepared.json", "Strata preparation receipt")
    if (
        not build
        or owner.get("image") != build
        or owner.get("models") != {key: value for key, value in lock.items() if key != "projector"}
        or type(owner.get("artifact_schema")) is not int
        or owner["artifact_schema"] != 1
    ):
        raise ValueError(
            f"Strata preparation receipt lacks matching inventory provenance: {prepared}"
        )
    receipt = _read_metadata(prepared / "artifacts.json", "Strata artifact receipt")
    entries = receipt.get(component)
    if (
        type(receipt.get("schema")) is not int
        or receipt["schema"] != 1
        or not isinstance(entries, dict)
    ):
        raise ValueError(f"Missing Strata {component} artifact records: {prepared}")
    if entries.get("inputs") != inputs:
        raise ValueError(f"Strata {component} artifact inputs differ from model lock: {prepared}")
    files = entries.get("files")
    if not isinstance(files, dict) or not files:
        raise ValueError(f"Missing Strata {component} file records: {prepared}")
    return files


def _relative_name(value: object, label: str) -> Path:
    if isinstance(value, str) and value and "\x00" not in value:
        path = Path(value)
        if (
            not path.is_absolute()
            and path.parts
            and ".." not in path.parts
            and path.as_posix() == value
        ):
            return path
    raise ValueError(f"Invalid {label} path: {value!r}")


def _sized_claim(record: object, size_field: str, name: str) -> FileClaim:
    if (
        not isinstance(record, dict)
        or type(record.get(size_field)) is not int
        or record[size_field] <= 0
        or not _digest(record.get("sha256"))
    ):
        raise ValueError(f"Invalid Strata file claim: {name}")
    return {"size": record[size_field], "sha256": record["sha256"]}


def _read_metadata(path: Path, label: str) -> dict[str, Any]:
    _require_lock(path, label)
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
