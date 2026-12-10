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

_Exl3Component = Literal["target", "draft", "converted"]
_StrataOutput = Literal["pack", "mtp", "mtp_gguf"]


def recipe_transfer_claims(
    recipe: Recipe, models: Path, link: Path, files: tuple[Path, ...]
) -> Iterator[dict[str, FileClaim]]:
    """Return applicable claim sources at models-root-relative paths.

    Component receipts are read only for layouts the transfer touches. This
    cannot establish claims for Strata MTP without a pinned engine tensor table.
    """
    root = models / recipe.data_subpath
    if not link.is_relative_to(root):
        raise ValueError(f"Transfer is outside the retained recipe: {link}")
    scope = link.relative_to(root)
    if recipe.adapter == "comfyui":
        yield _in_models(recipe, comfyui_claims((recipe.directory,)))
    elif recipe.adapter == "tabbyapi":
        for claims in _exl3_transfer_claims(recipe, root, scope):
            yield _in_models(recipe, claims)
    elif recipe.adapter == "strata":
        yield from _strata_transfer_claims(recipe, models, scope, files)
    else:
        raise ValueError(f"Unsupported retained recipe adapter: {recipe.adapter}")


def _in_models(recipe: Recipe, claims: dict[str, FileClaim]) -> dict[str, FileClaim]:
    return {(recipe.data_subpath / name).as_posix(): claim for name, claim in claims.items()}


def _overlap(scope: Path, component: Path) -> bool:
    return scope.is_relative_to(component) or component.is_relative_to(scope)


def _prepared(recipe: Recipe) -> Path:
    if "/" in recipe.runtime:
        return Path("prepared") / recipe.runtime_directory.name
    return Path("prepared/base") if recipe.adapter == "strata" else Path()


def _exl3_transfer_claims(
    recipe: Recipe, root: Path, scope: Path
) -> Iterator[dict[str, FileClaim]]:
    lock = _read_metadata(recipe.directory / "config/models.lock.json", "EXL3 model lock")
    components: tuple[_Exl3Component, ...] = (
        ("converted",) if "inventory" in lock["target"] else ("target", "draft", "converted")
    )
    for component in components:
        if component == "draft" and "draft" not in lock:
            continue
        if component == "converted" and "conversion" not in lock:
            continue
        relative = _exl3_component_path(recipe, lock, component)
        if _overlap(scope, relative):
            claims = exl3_claims(recipe, root, component)
            yield claims
            if component == "target" and "conversion" in lock:
                yield _exl3_target_from_conversion(recipe, root, lock, relative, claims)


def _exl3_target_from_conversion(
    recipe: Recipe,
    root: Path,
    lock: dict[str, Any],
    target: Path,
    target_claims: dict[str, FileClaim],
) -> dict[str, FileClaim]:
    relative = _exl3_component_path(recipe, lock, "converted")
    directory = root
    for part in relative.parts:
        directory /= part
        try:
            info = directory.lstat()
        except FileNotFoundError:
            return {}
        if not stat.S_ISDIR(info.st_mode):
            raise ValueError(f"Not a real EXL3 conversion directory: {directory}")
    path = directory / "prepared.json"
    try:
        path.lstat()
    except FileNotFoundError:
        return {}
    receipt = _read_metadata(path, "EXL3 converted receipt")
    if "target_inventory" not in receipt:
        return {}
    source = _exl3_source(lock, "draft")
    if receipt.get("source") != source or receipt.get("target") != lock["target"]:
        raise ValueError(f"EXL3 converted receipt refers to different models: {path}")
    _require_exl3_conversion(recipe, lock, receipt, path)
    hashes = {Path(name).name: claim["sha256"] for name, claim in target_claims.items()}
    return _exl3_file_claims(target, hashes, {"inventory": receipt["target_inventory"]}, path)


def _strata_transfer_claims(
    recipe: Recipe, models: Path, scope: Path, files: tuple[Path, ...]
) -> Iterator[dict[str, FileClaim]]:
    yield strata_claims(recipe, models, "weights")
    lock = _read_metadata(recipe.directory / "config/models.lock.json", "Strata model lock")
    prepared = _prepared(recipe)
    for component in ("pack", "mtp", "mtp_gguf"):
        layout = prepared / _strata_component_path(lock, component)
        if not _overlap(scope, layout):
            continue
        if component == "mtp_gguf":
            runtime = layout / "rt"
            root = models / recipe.data_subpath
            if not any(
                path.is_relative_to(root / layout) and not path.is_relative_to(root / runtime)
                for path in files
            ):
                continue
        yield strata_claims(recipe, models, component)


def comfyui_claims(recipe_directories: Iterable[Path]) -> dict[str, FileClaim]:
    """Collect smoke and workflow pins from selections sharing a recipe data root.

    The caller supplies all applicable, independently identified selections and
    must keep their inputs stable. No claims are inferred from model bytes.
    """
    claims: dict[str, FileClaim] = {}
    for recipe in recipe_directories:
        for checkpoint in _checkpoints(recipe):
            name = f"models/{checkpoint.comfyui_name}"
            claim: FileClaim = {"size": checkpoint.size_bytes, "sha256": checkpoint.sha256}
            if claims.setdefault(name, claim) != claim:
                raise ValueError(f"Conflicting retained claims for {name}: {recipe}")
    return claims


def exl3_claims(recipe: Recipe, consumer: Path, component: _Exl3Component) -> dict[str, FileClaim]:
    """Bind a retained EXL3 component to its own receipt and selected recipe locks.

    The caller supplies the independently identified selection and stable consumer
    root. A receipt reached through a donor symlink cannot establish a claim.
    """
    if (recipe.adapter, recipe.engine) != ("tabbyapi", "exllamav3"):
        raise ValueError(f"Not an EXL3 selection: {recipe.directory}")
    lock = _read_metadata(recipe.directory / "config/models.lock.json", "EXL3 model lock")
    spec = _exl3_source(lock, "target" if component == "target" else "draft")
    relative = _exl3_component_path(recipe, lock, component)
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


def _exl3_component_path(recipe: Recipe, lock: dict[str, Any], component: _Exl3Component) -> Path:
    key = "conversion" if component == "converted" else component
    entry = lock.get(key)
    if not isinstance(entry, dict) or not _flat_name(entry.get("directory")):
        raise ValueError(f"Invalid EXL3 {component} directory")
    folder = Path(entry["directory"])
    if component != "converted":
        return folder
    prepared = _prepared(recipe)
    if "inventory" in lock["target"] and "/" not in recipe.runtime:
        prepared = Path("prepared/base")
    return prepared / folder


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
    valid_target = receipt.get("target") if "inventory" in target else receipt.get("target", target)
    if (
        not build
        or receipt.get("build") != build
        or valid_target != target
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
    prepared = recipe.data_subpath / _prepared(recipe)
    layout = _strata_component_path(lock, component)
    inputs = _strata_artifact_inputs(lock, component, mtp_tensors)
    records = _strata_output_records(recipe, models / prepared, lock, component, inputs)
    if component == "mtp_gguf" and set(records) != {f"mtp-{inputs['expert_quantization']}.gguf"}:
        raise ValueError(f"Strata MTP intermediate differs from the quantization lock: {prepared}")
    claims: dict[str, FileClaim] = {}
    for name, record in records.items():
        relative = _relative_name(name, "Strata output")
        claims[(prepared / layout / relative).as_posix()] = _sized_claim(record, "size", name)
    return claims


def _strata_component_path(lock: dict[str, Any], component: _StrataOutput) -> Path:
    if component == "pack":
        if not isinstance(lock.get("pack", {}), dict):
            raise ValueError("Invalid Strata pack lock")
        return strata_pack_path(lock)
    return Path("mtp/rt" if component == "mtp" else "mtp")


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
        key = (recipe.data_subpath / "prepared" / path).as_posix()
        claims[key] = _sized_claim(projector, "size_bytes", str(path))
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
    yield parse_checkpoint(read_json(smoke), smoke, retained_claim=True)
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
            yield from load_workflow(lock, retained_claim=True)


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
