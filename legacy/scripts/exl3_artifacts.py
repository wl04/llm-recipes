"""Shared layout and verification for locked EXL3 sources and derived drafts."""

import hashlib
import json
import os
import re
import tempfile
from pathlib import Path
from typing import Any, BinaryIO

from atomic_rename import rename_without_replacement
from model_artifacts import (
    artifact_path,
    check_exl3_inventory,
    file_info,
    source_bundle,
    verify_inventory,
)
from paths import create_managed_directory


def source_path(data_root: Path, spec: dict[str, Any]) -> Path:
    return artifact_path(
        data_root, source_bundle(data_root, spec["directory"]).relative_to(data_root).as_posix()
    )


def prepared_root(recipe_data: Path, release: str) -> Path:
    if release != "base" and not re.fullmatch(r"v[0-9][A-Za-z0-9.-]{0,126}", release):
        raise ValueError(f"Invalid EXL3 preparation release: {release!r}")
    return artifact_path(recipe_data, f"prepared/{release}")


def recipe_prepared_root(recipe_data: Path, locator: str, runtime_name: str) -> Path:
    """Use the effective release for conversion outputs, including adopted pins."""
    return prepared_root(recipe_data, runtime_name if "/" in locator else "base")


def writable_paths(recipe_data: Path, *, write_sources: bool) -> tuple[Path, ...]:
    paths = (recipe_data / "prepared", Path(".cache"))
    return (*paths, Path("models")) if write_sources else paths


def create_writable_paths(data_root: Path, recipe_data: Path, *, write_sources: bool) -> None:
    """Create required EXL3 bind roots while holding the data-root writer guard."""
    for path in writable_paths(recipe_data, write_sources=write_sources):
        create_managed_directory(artifact_path(data_root, path.as_posix()))


def locked_files(spec: dict[str, Any]) -> dict[str, dict[str, Any]]:
    source_bundle(Path("/"), spec["directory"])
    if not re.fullmatch(r"[a-f0-9]{40}", spec["revision"]):
        raise ValueError(f"Expected a pinned revision for {spec['directory']}")
    names, records = spec["files"], spec["inventory"]
    if (
        not isinstance(names, list)
        or not all(
            isinstance(name, str) and Path(name).name == name and name != ".." for name in names
        )
        or not isinstance(records, dict)
        or len(names) != len(records)
        or set(names) != set(records)
        or "config.json" not in records
        or not any(name.endswith(".safetensors") for name in names)
    ):
        raise ValueError(f"Incomplete or invalid source inventory: {spec['directory']}")
    for name, record in records.items():
        if (
            not isinstance(record, dict)
            or type(record.get("size_bytes")) is not int
            or record["size_bytes"] <= 0
        ):
            raise ValueError(f"Invalid locked file size: {name}")
        valid = (
            "sha256" in record
            and set(record) == {"size_bytes", "sha256"}
            and re.fullmatch(r"[a-f0-9]{64}", record["sha256"])
        ) or (
            "git_blob_sha1" in record
            and set(record) == {"size_bytes", "git_blob_sha1"}
            and re.fullmatch(r"[a-f0-9]{40}", record["git_blob_sha1"])
        )
        if not valid:
            raise ValueError(f"Invalid locked file digest: {name}")
    return records


def _digest_stream(stream: BinaryIO, algorithm: str, *, git_blob_size: int | None = None) -> str:
    result = hashlib.new(algorithm)
    if git_blob_size is not None:
        result.update(f"blob {git_blob_size}\0".encode())
    for chunk in iter(lambda: stream.read(8 * 1024 * 1024), b""):
        result.update(chunk)
    return result.hexdigest()


def digest(path: Path, algorithm: str = "sha256", *, git_blob: bool = False) -> str:
    with path.open("rb") as stream:
        size = os.fstat(stream.fileno()).st_size if git_blob else None
        return _digest_stream(stream, algorithm, git_blob_size=size)


def _identity(info: os.stat_result) -> dict[str, int]:
    return {
        "size_bytes": info.st_size,
        "mtime_ns": info.st_mtime_ns,
        "ctime_ns": info.st_ctime_ns,
    }


def _same_file(before: os.stat_result, after: os.stat_result) -> bool:
    return (
        os.path.samestat(before, after)
        and before.st_nlink == after.st_nlink
        and _identity(before) == _identity(after)
    )


def _verified_digest(path: Path, info: os.stat_result, *, git_blob: bool) -> str:
    descriptor = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    with os.fdopen(descriptor, "rb") as stream:
        opened = os.fstat(stream.fileno())
        if not _same_file(info, opened):
            raise ValueError(f"Source changed before verification: {path}")
        actual = _digest_stream(
            stream,
            "sha1" if git_blob else "sha256",
            git_blob_size=opened.st_size if git_blob else None,
        )
        if not _same_file(opened, os.fstat(stream.fileno())) or not _same_file(
            opened, path.lstat()
        ):
            raise ValueError(f"Source changed while verifying: {path}")
    return actual


def check_locked_file(path: Path, record: dict[str, Any], *, verify: bool) -> dict[str, int]:
    info = file_info(path)
    if info.st_nlink != 1:
        raise ValueError(f"EXL3 source file has multiple links: {path}")
    identity = _identity(info)
    if identity["size_bytes"] != record["size_bytes"]:
        raise ValueError(f"Size mismatch: {path}")
    if verify:
        git_blob = "git_blob_sha1" in record
        expected = record["git_blob_sha1" if git_blob else "sha256"]
        if _verified_digest(path, info, git_blob=git_blob) != expected:
            raise ValueError(f"Checksum mismatch: {path}")
    return identity


def inspect_source(
    folder: Path, spec: dict[str, Any], *, verify: bool, allow_missing: bool = False
) -> tuple[dict[str, dict[str, int]], list[str]]:
    """Check a flat locked bundle; only genuinely absent files may be downloaded."""
    records = locked_files(spec)
    try:
        unexpected = {path.name for path in folder.iterdir()} - records.keys()
    except FileNotFoundError:
        unexpected = set()
    if unexpected:
        raise ValueError(
            f"Unexpected files in EXL3 source bundle {folder}: {', '.join(sorted(unexpected))}"
        )
    identities: dict[str, dict[str, int]] = {}
    missing: list[str] = []
    for name, record in records.items():
        path = artifact_path(folder, name)
        try:
            identities[name] = check_locked_file(path, record, verify=verify)
        except FileNotFoundError:
            if not allow_missing:
                raise
            missing.append(name)
    if not missing:
        check_exl3_inventory(folder, set(records))
    return identities, missing


def receipt_path(prepared: Path, spec: dict[str, Any]) -> Path:
    model_id = source_bundle(Path("/"), spec["directory"]).name
    return artifact_path(prepared.parent, f"exl3-source/{model_id}.json")


def _read_receipt(path: Path) -> dict[str, Any]:
    try:
        result = json.loads(path.read_text())
    except (OSError, ValueError) as error:
        raise ValueError(f"Cannot read {path}: {error}") from error
    if not isinstance(result, dict):
        raise ValueError(f"Invalid EXL3 receipt: {path}")
    return result


def check_source_preparation(
    data_root: Path,
    prepared: Path,
    spec: dict[str, Any],
    *,
    verify: bool = False,
) -> None:
    """Check verified source identities, or independently rehash the pinned bundle."""
    identities, _ = inspect_source(source_path(data_root, spec), spec, verify=verify)
    if not verify:
        receipt = receipt_path(prepared, spec)
        if _read_receipt(receipt) != {"source": spec, "identities": identities}:
            raise ValueError(f"Stale EXL3 source verification: {receipt}")


def record_source_preparation(
    prepared: Path, spec: dict[str, Any], identities: dict[str, dict[str, int]]
) -> None:
    """Publish recipe-owned evidence after verifying the exact locked source bytes."""
    receipt = receipt_path(prepared, spec)
    try:
        existing = _read_receipt(receipt)
    except ValueError as error:
        if not isinstance(error.__cause__, FileNotFoundError):
            raise
        existing = None
    if existing is not None and existing.get("source") != spec:
        raise ValueError(f"Conflicting EXL3 source verification: {receipt}")
    value = {"source": spec, "identities": identities}
    if existing == value:
        return
    create_managed_directory(receipt.parent)
    with tempfile.NamedTemporaryFile(mode="w", dir=receipt.parent, delete=False) as temporary:
        path = Path(temporary.name)
        try:
            json.dump(value, temporary, indent=2)
            temporary.write("\n")
            temporary.close()
            if existing is None:
                descriptor = os.open(receipt.parent, os.O_DIRECTORY | os.O_NOFOLLOW)
                try:
                    rename_without_replacement(descriptor, path.name, receipt.name)
                finally:
                    os.close(descriptor)
            else:
                path.replace(receipt)
        finally:
            path.unlink(missing_ok=True)


def conversion_matches(receipt: dict[str, Any], lock: dict[str, Any]) -> bool:
    arguments = lock["conversion"]["arguments"]
    recorded = receipt.get("arguments")
    return (
        receipt.get("source") == lock["draft"]
        and receipt.get("target") == lock["target"]
        and isinstance(recorded, list)
        and bool(arguments)
        and recorded[-len(arguments) :] == arguments
    )


def conversion_path(prepared: Path, lock: dict[str, Any]) -> Path:
    name = lock["conversion"]["directory"]
    if not isinstance(name, str) or not re.fullmatch(r"[a-z0-9][a-z0-9_.-]{0,159}", name):
        raise ValueError(f"Invalid EXL3 draft output name: {name!r}")
    return artifact_path(prepared, name)


def check_conversion(
    prepared: Path, lock: dict[str, Any], versions: dict[str, Any], *, verify: bool = False
) -> None:
    folder = conversion_path(prepared, lock)
    receipt = _read_receipt(artifact_path(folder, "prepared.json"))
    if not conversion_matches(receipt, lock) or receipt.get("build") != versions:
        raise ValueError(f"Draft conversion lock differs: {folder}")
    inventory = receipt.get("inventory")
    if (
        not isinstance(inventory, dict)
        or not all(isinstance(record, dict) for record in inventory.values())
        or receipt.get("sha256")
        != {
            name: record.get("sha256")
            for name, record in inventory.items()
            if isinstance(record, dict)
        }
    ):
        raise ValueError(f"Incomplete converted draft inventory: {folder}")
    check_exl3_inventory(folder, set(inventory))
    verify_inventory(folder, inventory, verify=verify, sizes_only=not verify)
    if not verify:
        for name, record in inventory.items():
            if artifact_path(folder, name).stat().st_mtime_ns != record.get("mtime_ns"):
                raise ValueError(f"Converted draft file changed: {folder / name}")
