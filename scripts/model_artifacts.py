"""Inventory and stage immutable preparation artifacts without copying model payloads."""

import errno
import fcntl
import hashlib
import json
import os
import re
import shutil
import stat
import tempfile
from collections.abc import Iterable, Iterator, Mapping
from contextlib import contextmanager
from pathlib import Path
from typing import Any, NotRequired, TypedDict

from paths import create_managed_directory

FICLONE = 0x40049409
UNSUPPORTED_LINK = {errno.EXDEV, errno.EPERM, errno.EACCES, errno.EMLINK, errno.EOPNOTSUPP}
UNSUPPORTED_CLONE = UNSUPPORTED_LINK | {errno.ENOTTY, errno.EINVAL, errno.ENOSYS}
PAYLOAD_SUFFIXES = {".bin", ".gguf", ".safetensors"}


class FileClaim(TypedDict):
    size: NotRequired[int]
    sha256: str


class FileRecord(TypedDict):
    sha256: str
    size: int
    mtime_ns: int


def sha256(path: Path) -> str:
    with path.open("rb") as source:
        return hashlib.file_digest(source, "sha256").hexdigest()


def strata_pack_inputs(lock: dict[str, Any], projector: dict[str, Any] | None) -> dict[str, Any]:
    """Keep ordered, published target identities separate from projector and MTP settings."""
    return {
        "shards": [
            {"repository": lock["repository"], "revision": lock["revision"], **item}
            for item in lock["files"]
            if not projector or item["path"] != projector["source"]
        ],
        "options": {"compat_bf16": False, **lock.get("pack", {})},
    }


def strata_mtp_inputs(lock: dict[str, Any]) -> dict[str, Any]:
    return {key: lock["mtp"][key] for key in ("repository", "revision", "expert_quantization")}


def strata_requires_hadamard(native_expert_header: str) -> bool:
    return "experts v5:" in native_expert_header


def strata_pack_path(lock: Mapping[str, Any]) -> Path:
    name = lock.get("pack", {}).get("directory", "iq3_xxs")
    if not isinstance(name, str) or not re.fullmatch(r"[a-z0-9][a-z0-9_-]*", name):
        raise ValueError("Invalid Strata pack directory")
    return Path("packs") / name


def reuse_download(data_root: Path, target: Path, size: int, digest: str) -> bool:
    """Publish a verified local payload, irrespective of its recipe, filename or publisher."""
    if target.exists():
        return False
    for parent in (data_root / "recipes", data_root / "projectors"):
        if parent.is_symlink():
            continue
        for folder, dirs, files in os.walk(parent):
            dirs[:] = [d for d in dirs if not d.startswith(".") and d != "prepared"]
            for name in files:
                if name.startswith(".") or name.endswith((".part", ".lock", ".tmp", ".incomplete")):
                    continue
                source = Path(folder) / name
                try:
                    info = source.lstat()
                    if not stat.S_ISREG(info.st_mode) or info.st_size != size:
                        continue
                    create_managed_directory(target.parent)
                    print(f"Checking local file {source} for {target.name}…", flush=True)
                    if info.st_dev != target.parent.stat().st_dev and sha256(source) != digest:
                        continue
                    with tempfile.TemporaryDirectory(dir=target.parent, prefix=".reuse-") as stage:
                        payload = Path(stage) / "payload"
                        stage_payload(source, payload, size, allow_copy=True)
                        if payload.is_symlink() or sha256(payload) != digest:
                            continue
                        payload.rename(target)
                except FileNotFoundError:
                    continue
                print(f"Reused {source} as {target}", flush=True)
                return True
    return False


def artifact_path(root: Path, name: str) -> Path:
    relative = Path(name)
    path = root / relative
    if relative.is_absolute() or ".." in relative.parts or path.absolute() != path.resolve():
        raise ValueError(f"Redirected preparation artifact: {path}")
    return path


def source_bundle(data_root: Path, model_id: object) -> Path:
    """Locate a model bundle by its explicit, filesystem-safe ID."""
    if not isinstance(model_id, str) or not re.fullmatch(r"[a-z0-9][a-z0-9_.-]{0,159}", model_id):
        raise ValueError(f"Invalid model bundle ID: {model_id!r}")
    return data_root / "models" / model_id


def strata_mtp_cache(data_root: Path, repository: str, revision: str) -> Path:
    """Locate the verified tensor ranges for one pinned MTP source."""
    if (
        not re.fullmatch(r"[\w.-]+/[\w.-]+", repository)
        or any(part in (".", "..") for part in repository.split("/"))
        or not re.fullmatch("[a-f0-9]{40}", revision)
    ):
        raise ValueError("Expected a Hugging Face repository and a pinned MTP commit")
    return artifact_path(data_root, f".cache/strata/mtp/{repository}/{revision}")


def strata_weight_sources(
    root: Path, lock: dict[str, Any], projector: dict[str, Any] | None, *, use_vision: bool
) -> Iterator[tuple[Path, dict[str, Any]]]:
    """Select the published files needed for a recipe's CPU preparation."""
    data_root = root.parents[1]
    bundle = source_bundle(data_root, lock["model_id"])
    for item in lock["files"]:
        name = item["path"]
        if projector and name == projector["source"]:
            if not use_vision or artifact_path(root / "prepared", projector["path"]).is_file():
                continue
            yield artifact_path(source_bundle(data_root, projector["model_id"]), name), item
        else:
            yield artifact_path(bundle, name), item


def file_info(path: Path) -> os.stat_result:
    info = path.stat()
    if not stat.S_ISREG(info.st_mode) or not info.st_size:
        raise ValueError(f"Missing or empty preparation artifact: {path}")
    return info


def check_exl3_inventory(folder: Path, names: set[str]) -> None:
    """Verify the flat EXL3 serving file list and all shards named by its index."""
    if "config.json" not in names or not any(name.endswith(".safetensors") for name in names):
        raise ValueError(f"Incomplete EXL3 inventory: {folder}")
    for name in names:
        if Path(name).name != name:
            raise ValueError(f"Invalid EXL3 artifact name: {name}")
        file_info(artifact_path(folder, name))
    index = artifact_path(folder, "model.safetensors.index.json")
    if index.is_file():
        try:
            files = set(json.loads(index.read_text())["weight_map"].values())
        except (ValueError, KeyError, TypeError, AttributeError) as error:
            raise ValueError(f"Invalid EXL3 shard index: {index}") from error
        if index.name not in names or not files or not files <= names:
            raise ValueError(f"Incomplete EXL3 shard index: {index}")


def inventory(root: Path, names: Iterable[str] | None = None) -> dict[str, FileRecord]:
    """Record complete file identities for a trusted, finished preparation."""
    if names is None:
        names = (
            path.relative_to(root).as_posix()
            for path in sorted(root.rglob("*"))
            if path.is_symlink() or not path.is_dir()
        )
    result: dict[str, FileRecord] = {}
    for name in names:
        path = artifact_path(root, name)
        info = file_info(path)
        result[name] = {"size": info.st_size, "mtime_ns": info.st_mtime_ns, "sha256": sha256(path)}
    if not result:
        raise ValueError(f"Empty preparation inventory: {root}")
    return result


def verify_inventory(
    root: Path,
    records: Mapping[str, FileRecord],
    *,
    verify: bool = False,
    sizes_only: bool = False,
) -> None:
    """Verify sizes and rehash changed files, or every file on explicit verification."""
    if not records:
        raise ValueError(f"Empty preparation inventory: {root}")
    for name, record in records.items():
        verify_file_record(artifact_path(root, name), record, verify=verify, sizes_only=sizes_only)


def verify_file_record(
    path: Path, record: FileClaim | FileRecord, *, verify: bool = False, sizes_only: bool = False
) -> None:
    """Check size and checksum; a preparation record may supply a fast-path mtime."""
    info = file_info(path)
    if "size" in record and info.st_size != record["size"]:
        raise ValueError(f"Preparation size mismatch: {path}")
    if (
        not sizes_only
        and (verify or info.st_mtime_ns != record.get("mtime_ns"))
        and sha256(path) != record["sha256"]
    ):
        raise ValueError(f"Preparation checksum mismatch: {path}")


def verify_output_receipt(
    folder: Path,
    layout: Mapping[str, str],
    *,
    verify: bool = False,
    required: Iterable[str] = (),
) -> None:
    """Check that a versioned preparation still contains every recorded serving file."""
    metadata = artifact_path(folder, "artifacts.json")
    try:
        receipt = json.loads(metadata.read_text())
        if receipt.get("schema") != 1:
            raise ValueError("unsupported artifact schema")
        covered: set[str] = set()
        for artifact, relative in layout.items():
            verify_inventory(
                folder / relative, receipt[artifact]["files"], sizes_only=not verify, verify=verify
            )
            covered.update(
                (Path(relative) / name).as_posix() for name in receipt[artifact]["files"]
            )
        missing = set(required) - covered
        if missing:
            raise ValueError(f"Unrecorded serving files: {', '.join(sorted(missing))}")
    except (OSError, ValueError, KeyError, TypeError, AttributeError) as error:
        raise ValueError(f"Invalid artifact receipt {metadata}: {error}") from error


def stage_files(
    donor: Path,
    candidate: Path,
    records: Mapping[str, FileRecord],
    *,
    allow_copy: bool = False,
) -> dict[str, FileRecord]:
    """Stage verified files into a private directory; only payloads may share inodes."""
    result: dict[str, FileRecord] = {}
    for name, record in records.items():
        source = artifact_path(donor, name)
        dest = artifact_path(candidate, name)
        create_managed_directory(dest.parent)
        if source.suffix in PAYLOAD_SUFFIXES:
            stage_payload(source, dest, record["size"], allow_copy=allow_copy)
        else:
            shutil.copyfile(source, dest)
        info = file_info(dest)
        if info.st_size != record["size"]:
            raise ValueError(f"Preparation size changed while staging: {source}")
        if (
            source.suffix not in PAYLOAD_SUFFIXES or info.st_mtime_ns != record["mtime_ns"]
        ) and sha256(dest) != record["sha256"]:
            raise ValueError(f"Preparation checksum changed while staging: {source}")
        result[name] = {**record, "mtime_ns": info.st_mtime_ns}
    return result


class CopyApprovalRequired(ValueError):
    """Staging needs an explicitly approved full payload copy."""


def stage_payload(
    source: Path,
    dest: Path,
    size: int,
    *,
    allow_copy: bool,
    share_inode: bool = True,
) -> None:
    """Stage bytes at a private destination; callers verify content before publication."""
    if share_inode:
        try:
            os.link(source, dest, follow_symlinks=False)
        except OSError as error:
            if error.errno not in UNSUPPORTED_LINK:
                raise
        else:
            return
    try:
        with source.open("rb") as reader, dest.open("xb") as writer:
            fcntl.ioctl(writer.fileno(), FICLONE, reader.fileno())
    except OSError as error:
        if error.errno not in UNSUPPORTED_CLONE:
            raise
        dest.unlink(missing_ok=True)
    else:
        return
    if not allow_copy:
        raise CopyApprovalRequired(
            f"Copying {source} requires {size:,} bytes; retry with --allow-copy"
        )
    with source.open("rb") as reader, dest.open("xb") as writer:
        shutil.copyfileobj(reader, writer)


@contextmanager
def staged_preparation(final: Path, owner: Mapping[str, object]) -> Iterator[Path]:
    """Publish a complete versioned preparation by renaming its private staging directory."""
    stage = final.with_name(f".{final.name}.partial")
    artifact_path(final.parent, final.name)
    artifact_path(final.parent, stage.name)
    marker = stage / "preparing.json"
    if stage.exists():
        try:
            previous = json.loads(artifact_path(stage, marker.name).read_text())
        except (OSError, ValueError) as error:
            raise ValueError(f"Cannot verify partial preparation at {stage}: {error}") from error
        if previous != owner:
            raise ValueError(f"Conflicting partial preparation at {stage}")
        try:
            shutil.rmtree(stage)
        except OSError as error:
            raise ValueError(f"Cannot clear partial preparation at {stage}: {error}") from error
    create_managed_directory(stage, exist_ok=False)
    marker.write_text(json.dumps(dict(owner)) + "\n")
    yield stage
    stage.rename(final)
    (final / marker.name).unlink()
