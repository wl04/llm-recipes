"""Validate Linux mount topology independently of Docker's mount inventory."""

from __future__ import annotations

import os
import re
from dataclasses import dataclass
from itertools import pairwise
from pathlib import Path

_MOUNTINFO = Path("/proc/self/mountinfo")
_ESCAPES = {b"040": b" ", b"011": b"\t", b"012": b"\n", b"134": b"\\"}


@dataclass(frozen=True)
class _Mount:
    identifier: bytes
    parent: bytes
    device: bytes
    root: Path | None
    target: Path


def _mount_path(raw: bytes) -> Path:
    decoded = re.sub(rb"\\(040|011|012|134)", lambda match: _ESCAPES[match[1]], raw)
    path = Path(os.fsdecode(decoded))
    if not path.is_absolute() or ".." in path.parts:
        raise ValueError("Invalid path in Linux mount inventory")
    return path


def _parse_mounts(content: bytes) -> list[_Mount]:
    mounts: list[_Mount] = []
    for line in content.split(b"\n"):
        if not line:
            continue
        info, separator, fs = line.partition(b" - ")
        fields = info.split(b" ")
        if not separator or len(fields) < 6 or not re.fullmatch(rb"\d+:\d+", fields[2]):
            raise ValueError("Incomplete Linux mount inventory")
        namespace_file = fs.startswith(b"nsfs ") and not fields[3].startswith(b"/")
        root = None if namespace_file else _mount_path(fields[3])
        mounts.append(_Mount(fields[0], fields[1], fields[2], root, _mount_path(fields[4])))
    return mounts


def _location(path: Path, mounts: list[_Mount]) -> tuple[_Mount, Path]:
    covering = [mount for mount in mounts if path.is_relative_to(mount.target)]
    if not covering:
        raise ValueError(f"No observed filesystem for removal scope: {path}")
    covering.sort(key=lambda item: len(item.target.parts))
    for parent, child in pairwise(covering):
        if child.target == parent.target or child.parent != parent.identifier:
            raise ValueError(f"Ambiguous mount ancestry for removal scope: {path}")
    mount = covering[-1]
    if mount.root is None:
        raise ValueError(f"Unsupported special mount at removal scope: {path}")
    return mount, mount.root / path.relative_to(mount.target)


def _overlap(first: Path, second: Path) -> bool:
    return first.is_relative_to(second) or second.is_relative_to(first)


def require_safe_removal_mounts(
    prefix: Path, models: Path, scopes: tuple[Path, ...], *, mountinfo: bytes | None = None
) -> None:
    """Refuse overlapping roots and deletion scopes exposed through extra local mounts."""
    mounts = _observed_mounts(mountinfo)
    runtime_mount, runtime_root = _location(prefix, mounts)
    model_mount, model_root = _location(models, mounts)
    if runtime_mount.device == model_mount.device and _overlap(runtime_root, model_root):
        raise ValueError("The runtime prefix aliases the model root")
    _require_unmounted(scopes, mounts)


def require_unmounted_paths(scopes: tuple[Path, ...], *, mountinfo: bytes | None = None) -> None:
    """Refuse paths with Linux mounts below them or aliases in the current namespace."""
    _require_unmounted(scopes, _observed_mounts(mountinfo))


def _observed_mounts(mountinfo: bytes | None) -> list[_Mount]:
    try:
        return _parse_mounts(_MOUNTINFO.read_bytes() if mountinfo is None else mountinfo)
    except OSError as error:
        raise ValueError(f"Cannot inspect Linux mounts: {error}") from error


def _require_unmounted(scopes: tuple[Path, ...], mounts: list[_Mount]) -> None:
    for path in scopes:
        mount, location = _location(path, mounts)
        for other in mounts:
            if other.target.is_relative_to(path):
                raise ValueError(f"Mount at or below removal scope {path}: {other.target}")
            if (
                other != mount
                and other.device == mount.device
                and (other.root is None or _overlap(other.root, location))
            ):
                raise ValueError(f"Removal scope {path} has a mount alias at {other.target}")
