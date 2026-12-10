"""Inventory scoped recipe payloads without following unowned paths."""

from __future__ import annotations

import hashlib
import json
import os
import re
import stat
import tempfile
from collections.abc import Iterable
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Literal

from lifecycle_locks import file_guard
from model_artifacts import source_bundle
from paths import create_managed_directory, data_home
from removal_entries import EntryIdentity, RemovalEntry

OutputKind = Literal["logs", "baselines"]
SHARED_DATA_DIRECTORIES = ("models", "projectors", ".cache")


@dataclass(frozen=True)
class LocalArtifact:
    path: Path
    kind: str
    device: int
    inode: int
    ownership: Path | None = None
    ownership_identity: tuple[int, int, int] | None = None


@dataclass(frozen=True)
class RemovalInventory:
    prefix: Path
    models: Path
    recipe: str
    artifacts: tuple[LocalArtifact, ...]
    shared: tuple[Path, ...]
    blockers: tuple[str, ...]
    user_data: tuple[Path, ...]


@dataclass(frozen=True)
class OutputOwner:
    models: str
    recipe: str
    path: str
    kind: OutputKind
    device: int
    inode: int
    verified: bool


@dataclass(frozen=True)
class OwnershipRecovery:
    """Ownership entries borrowed from the active removal journal under its lease."""

    models: Path
    recipe: str
    entries: tuple[RemovalEntry, ...]


def _recipe_name(name: str) -> None:
    if not re.fullmatch(r"[a-zA-Z0-9][a-zA-Z0-9_.-]*", name):
        raise ValueError(f"Invalid recipe identifier: {name!r}")


def _identity(path: Path) -> tuple[int, int]:
    if path != path.resolve():
        raise ValueError(f"Redirected artifact directory: {path}")
    status = path.lstat()
    if not stat.S_ISDIR(status.st_mode):
        raise ValueError(f"Expected an artifact directory: {path}")
    return status.st_dev, status.st_ino


def _overlaps(a: Path, b: Path) -> bool:
    return a.is_relative_to(b) or b.is_relative_to(a)


def _validate_output_scope(
    prefix: Path,
    models: Path,
    recipe: str,
    path: Path,
    kind: OutputKind,
) -> None:
    if _overlaps(path, prefix) or models.is_relative_to(path):
        raise ValueError(f"Unsafe output ownership path: {path}")
    if not path.is_relative_to(models):
        return
    common_logs = models / "logs"
    recipe_baselines = models / "baselines" / recipe
    if (kind == "logs" and common_logs in (path, path.parent)) or (
        path.is_relative_to(recipe_baselines) and path != recipe_baselines
    ):
        return
    reserved = (
        *SHARED_DATA_DIRECTORIES,
        "recipes",
        "baselines",
        "logs",
        "comfyui-backups",
    )
    if any(_overlaps(path, models / name) for name in reserved):
        raise ValueError(f"Output overlaps managed data: {path}")


def _require_outside_trial_scope(path: Path, models: Path) -> None:
    if _overlaps(path, models / "comfyui-trials"):
        raise ValueError(f"Output overlaps managed data: {path}")


def _known_data_roots(models: Path, owners: Iterable[OutputOwner]) -> set[Path]:
    return {models, data_home().expanduser().resolve(), *(Path(owner.models) for owner in owners)}


def _has_source_bundle(models: Path) -> bool:
    if models.is_symlink():
        return False
    with os.scandir(models) as entries:
        for child in entries:
            if not child.is_dir(follow_symlinks=False):
                continue
            try:
                source_bundle(models.parent, child.name)
            except ValueError:
                continue
            return True
    return False


def _require_no_shared_source_scope(
    path: Path, roots: set[Path], *, nested: bool = False, output: bool = False
) -> None:
    if path != path.resolve():
        raise ValueError(f"Redirected removal or output scope: {path}")
    for root in roots:
        if _overlaps(path, root / "models"):
            raise ValueError(f"Output overlaps shared model storage: {path} ({root / 'models'})")
    reserve_models_name = output
    for ancestor in (path, *path.parents):
        if ancestor in roots:
            reserve_models_name = False
        if ancestor.name == "models" and (
            reserve_models_name or (ancestor.parent / ".lifecycle.lock").is_file()
        ):
            raise ValueError(f"Output overlaps shared model storage: {path} ({ancestor})")
    if nested and path.is_dir():
        for directory, children, names in os.walk(path, onerror=_raise_walk_error):
            if "models" not in children:
                continue
            candidate = Path(directory) / "models"
            # Recipe-local legacy layouts also use models/; do not classify them by name alone.
            if ".lifecycle.lock" in names or _has_source_bundle(candidate):
                raise ValueError(f"Output contains shared model storage: {candidate}")


def _raise_walk_error(error: OSError) -> None:
    raise error


def require_no_shared_source_scope(
    prefix: Path,
    models: Path,
    path: Path,
    quarantine: Path,
    *,
    ownership_recovery: OwnershipRecovery | None = None,
) -> None:
    """Guard original and quarantined scopes, including resumed output deletion."""
    if path.is_relative_to(prefix) and quarantine.is_relative_to(prefix):
        return
    owners = [owner for _, owner, _ in _read_owners(prefix, ownership_recovery)]
    roots = _known_data_roots(models, owners)
    output = not path.is_relative_to(models) or any(owner.path == str(path) for owner in owners)
    for scope in (path, quarantine):
        _require_no_shared_source_scope(scope, roots, nested=True, output=output)


def _shared_source_blockers(artifacts: Iterable[LocalArtifact], roots: set[Path]) -> list[str]:
    blockers = []
    for item in artifacts:
        output = item.ownership is not None
        try:
            _require_no_shared_source_scope(item.path, roots, nested=True, output=output)
        except (OSError, ValueError) as error:
            blockers.append(str(error))
    return blockers


def _records(prefix: Path) -> Path:
    return prefix / "ownership/outputs"


def ownership_records(prefix: Path) -> Path:
    """Canonical directory holding per-output ownership records."""
    return _records(prefix)


def recipe_output_records(
    prefix: Path, models: Path, recipe: str, *, ownership_recovery: OwnershipRecovery | None = None
) -> frozenset[Path]:
    """Ownership records in this prefix that register outputs for one recipe and root."""
    _recipe_name(recipe)
    return frozenset(
        record
        for record, owner, _ in _read_owners(prefix, ownership_recovery)
        if owner.models == str(models) and owner.recipe == recipe
    )


def _record_path(prefix: Path, path: Path) -> Path:
    return _records(prefix) / (hashlib.sha256(os.fsencode(path)).hexdigest() + ".json")


def _children(directory: Path) -> list[Path]:
    try:
        _identity(directory)
        return sorted(directory.iterdir())
    except FileNotFoundError:
        return []


def _read_owners(
    prefix: Path, recovery: OwnershipRecovery | None = None
) -> list[tuple[Path, OutputOwner, tuple[int, int, int]]]:
    directory = _records(prefix)
    quarantined = {
        entry.quarantine: entry
        for entry in (() if recovery is None else recovery.entries)
        if entry.path.parent == directory and entry.state != "completed"
    }
    result: list[tuple[Path, OutputOwner, tuple[int, int, int]]] = []
    for record in _children(directory):
        entry = quarantined.get(record)
        original = entry.path if entry is not None else record
        descriptor = os.open(record, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
        with os.fdopen(descriptor, "rb") as stream:
            status = os.fstat(stream.fileno())
            if not stat.S_ISREG(status.st_mode) or status.st_size > 65536:
                raise ValueError(f"Invalid output ownership record: {record}")
            try:
                if entry is not None:
                    _require_quarantined_owner(entry, status)
                owner = OutputOwner(**json.loads(stream.read(65537)))
                _recipe_name(owner.recipe)
                root, path = Path(owner.models), Path(owner.path)
                if (
                    owner.kind not in {"logs", "baselines"}
                    or not root.is_absolute()
                    or not path.is_absolute()
                    or ".." in (*root.parts, *path.parts)
                    or _record_path(prefix, path) != original
                    or type(owner.device) is not int
                    or type(owner.inode) is not int
                    or type(owner.verified) is not bool
                ):
                    raise ValueError("Invalid owner fields")
                if entry is not None and (
                    recovery is None or root != recovery.models or owner.recipe != recovery.recipe
                ):
                    raise ValueError("Ownership quarantine differs from the journal's scope")
                _validate_output_scope(prefix, root, owner.recipe, path, owner.kind)
                if path == root / "logs" and owner.verified:
                    raise ValueError("Shared logs directory is not exclusive")
            except (TypeError, ValueError) as error:
                raise ValueError(f"Invalid output ownership record: {record}") from error
            current = record.lstat()
            identity = (status.st_dev, status.st_ino, status.st_ctime_ns)
            if identity != (current.st_dev, current.st_ino, current.st_ctime_ns):
                raise ValueError(f"Output ownership record changed: {record}")
        result.append((original, owner, identity))
    return result


def _require_quarantined_owner(entry: RemovalEntry, status: os.stat_result) -> None:
    if (
        EntryIdentity.observe(status) != entry.target
        or EntryIdentity.observe(entry.path.parent.lstat()) != entry.parent
    ):
        raise ValueError("Ownership quarantine identity changed")
    try:
        entry.path.lstat()
    except FileNotFoundError:
        return
    raise ValueError("Original ownership record is still present")


def _sync_path(path: Path) -> None:
    for directory in (path, *path.parents):
        descriptor = os.open(directory, os.O_DIRECTORY | os.O_NOFOLLOW)
        try:
            os.fsync(descriptor)
        finally:
            os.close(descriptor)


def _publish_owner(record: Path, owner: OutputOwner) -> None:
    create_managed_directory(record.parent)
    _identity(record.parent)
    with tempfile.NamedTemporaryFile(dir=record.parent.parent, delete=False) as stream:
        temporary = Path(stream.name)
        try:
            stream.write(json.dumps(asdict(owner), ensure_ascii=True).encode())
            stream.flush()
            os.fsync(stream.fileno())
            os.replace(temporary, record)
            _sync_path(record.parent)
        finally:
            temporary.unlink(missing_ok=True)


def reserve_output(
    prefix: Path,
    models: Path,
    recipe: str,
    path: Path,
    kind: OutputKind,
    *,
    allow_legacy: bool = False,
    new: bool = False,
) -> None:
    """Record exclusive ownership before a launcher writes logs or baseline output."""
    _recipe_name(recipe)
    prefix, models, path = prefix.resolve(), models.resolve(), path.absolute()
    if path != path.resolve():
        raise ValueError(f"Redirected output ownership path: {path}")
    _validate_output_scope(prefix, models, recipe, path, kind)
    _require_outside_trial_scope(path, models)
    with file_guard(prefix / "locks/output-ownership.lock", exclusive=True):
        shared_logs = models / "logs"
        ambiguous = path == shared_logs
        owners = _read_owners(prefix)
        roots = _known_data_roots(models, (owner for _, owner, _ in owners))
        _require_no_shared_source_scope(path, roots, nested=True, output=True)
        for _, owner, _ in owners:
            existing = Path(owner.path)
            if not _overlaps(path, existing):
                continue
            if existing == shared_logs and path.parent == existing and kind == "logs":
                ambiguous = True
                continue
            if owner.models == str(models) and owner.recipe == recipe:
                exact = path == existing and kind == owner.kind and not new
                try:
                    identity = _identity(existing)
                except FileNotFoundError:
                    if exact:
                        ambiguous |= not owner.verified
                        continue
                    raise
                if identity != (owner.device, owner.inode):
                    raise ValueError(f"Output directory identity changed: {existing}")
                if exact:
                    if not owner.verified and not allow_legacy:
                        raise ValueError(f"Unresolved legacy output ownership: {path}")
                    _sync_path(existing)
                    _sync_path(_records(prefix))
                    return
                if (
                    kind == "logs"
                    and owner.kind == "baselines"
                    and path == existing / "server-logs"
                ):
                    create_managed_directory(path)
                    _identity(path)
                    return
            raise ValueError(f"Conflicting output ownership: {path} overlaps {existing}")
        verified = not ambiguous and not _children(path)
        if not verified and not allow_legacy:
            raise ValueError(f"Cannot establish ownership of nonempty output directory: {path}")
        create_managed_directory(path, exist_ok=not new)
        device, inode = _identity(path)
        _sync_path(path)
        _publish_owner(
            _record_path(prefix, path),
            OutputOwner(str(models), recipe, str(path), kind, device, inode, verified),
        )


def inventory_removal(
    prefix: Path,
    models: Path,
    recipe: str,
    *,
    deletion_categories: tuple[str, ...] | None = None,
    ownership_recovery: OwnershipRecovery | None = None,
) -> RemovalInventory:
    """Read managed locations and register ambiguity as a blocker, without mutating them."""
    from preparation_recovery import UNRESOLVED, iter_jobs

    _recipe_name(recipe)
    prefix, models = prefix.resolve(), models.resolve()
    blockers: list[str] = []
    artifacts: list[LocalArtifact] = []
    registered: set[Path] = set()

    def add(
        path: Path,
        kind: str,
        owner_file: Path | None = None,
        owner: OutputOwner | None = None,
        owner_identity: tuple[int, int, int] | None = None,
    ) -> None:
        try:
            device, inode = _identity(path)
            if owner is not None and (device, inode) != (owner.device, owner.inode):
                raise ValueError(f"Output directory identity changed: {path}")
        except FileNotFoundError:
            if owner_file is not None:
                blockers.append(f"Registered output directory is missing: {path}")
        except (OSError, ValueError, RuntimeError) as error:
            blockers.append(str(error))
        else:
            artifacts.append(LocalArtifact(path, kind, device, inode, owner_file, owner_identity))

    add(models / "recipes" / recipe, "models")
    add(models / "baselines" / recipe, "baselines")
    try:
        owners = _read_owners(prefix, ownership_recovery)
        for record_path, owner, record_identity in owners:
            path = Path(owner.path)
            if owner.verified:
                registered.add(path)
            if owner.models == str(models) and owner.recipe == recipe:
                try:
                    _require_outside_trial_scope(path, models)
                except ValueError as error:
                    blockers.append(str(error))
                    continue
                if not owner.verified:
                    blockers.append(f"Unresolved legacy output ownership: {path}")
                    continue
                add(path, owner.kind, record_path, owner, record_identity)
        for directory in _children(models / "logs"):
            if directory not in registered:
                blockers.append(f"Unresolved log ownership: {directory}")
        for directory in _children(models / "comfyui-backups"):
            add(directory / recipe, "backups")
        for directory, job in iter_jobs(prefix):
            if job.selection.models == str(models) and job.selection.recipe == recipe:
                if job.state in UNRESOLVED:
                    blockers.append(f"Preparation job {job.identifier} requires reconciliation")
                else:
                    add(directory, "jobs")
        roots = _known_data_roots(models, (owner for _, owner, _ in owners))
        scoped = (
            item
            for item in artifacts
            if deletion_categories is None or item.kind in deletion_categories
        )
        blockers.extend(_shared_source_blockers(scoped, roots))
        for _, owner, _ in owners:
            path = Path(owner.path)
            if (owner.models != str(models) or owner.recipe != recipe) and any(
                _overlaps(path, item.path) for item in artifacts
            ):
                blockers.append(f"Output retained by another recipe or root: {path}")
        adopted = prefix / "selections" / f"{recipe}.json"
        if adopted.is_symlink() or adopted.exists():
            blockers.append(f"Resolve the adopted local selection before removal: {adopted}")
    except (OSError, ValueError, RuntimeError) as error:
        blockers.append(str(error))
    shared = tuple(
        path
        for path in (
            *(models / name for name in SHARED_DATA_DIRECTORIES),
            prefix / "app",
            prefix / "builds",
        )
        if path.exists()
    )
    recipe_data = models / "recipes" / recipe
    user_data = (
        recipe_user_data(recipe_data) if any(item.path == recipe_data for item in artifacts) else ()
    )
    return RemovalInventory(
        prefix, models, recipe, tuple(artifacts), shared, tuple(blockers), user_data
    )


def recipe_user_data(recipe_data: Path) -> tuple[Path, ...]:
    """Report user directories or links at a recipe's data path."""
    return tuple(
        path
        for name in ("input", "output", "user")
        if (path := recipe_data / name).exists() or path.is_symlink()
    )
