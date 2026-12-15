"""Detect legacy links that make recipe deletion unsafe without transferring payloads."""

import stat
from collections import deque
from pathlib import Path


def _within(path: Path, scopes: tuple[Path, ...]) -> bool:
    return any(path.is_relative_to(scope) for scope in scopes)


def _raise(error: OSError) -> None:
    raise error


def _trace(path: Path, departing: tuple[Path, ...]) -> tuple[Path, bool]:
    """Follow components in filesystem order, including dependencies before '..'."""
    current = Path(path.anchor)
    remaining = deque(path.parts[1:])
    hops = 0
    while remaining:
        part = remaining.popleft()
        if part == "..":
            current = current.parent
            continue
        current /= part
        if _within(current, departing):
            return current, True
        if stat.S_ISLNK(current.lstat().st_mode):
            hops += 1
            if hops > 40:
                raise ValueError(f"Cyclic or excessive redirections: {path}")
            target = current.readlink()
            if target.is_absolute():
                current = Path(target.anchor)
                remaining.extendleft(reversed(target.parts[1:]))
            else:
                current = current.parent
                remaining.extendleft(reversed(target.parts))
    return current, False


def is_legacy_transfer_residue(path: Path) -> bool:
    """Detect names reserved for the retired materialization operation."""
    return path.name.startswith(".lifecycle-transfer-")


def legacy_link_blockers(models: Path, departing: tuple[Path, ...]) -> tuple[str, ...]:
    """Inspect managed consumer trees without following directory links or writing anything."""
    if not departing:
        return ()
    blockers: list[str] = []
    for name in ("recipes", "models", "projectors", "comfyui-backups", "comfyui-trials"):
        root = models / name
        try:
            _inspect_tree(root, departing, blockers)
        except (OSError, ValueError, RuntimeError) as error:
            blockers.append(f"Cannot inspect consumer root {root}: {error}")
    return tuple(blockers)


def _inspect_tree(root: Path, departing: tuple[Path, ...], blockers: list[str]) -> None:
    try:
        mode = root.lstat().st_mode
    except FileNotFoundError:
        return
    if not stat.S_ISDIR(mode):
        raise ValueError("Expected a real directory")
    for folder, directories, filenames in root.walk(on_error=_raise):
        for name in sorted([*directories, *filenames]):
            path = folder / name
            if is_legacy_transfer_residue(path):
                blockers.append(f"Unresolved legacy transfer staging: {path}")
                if name in directories:
                    directories.remove(name)
                continue
            if _within(path, departing):
                if name in directories:
                    directories.remove(name)
                continue
            if not path.is_symlink():
                continue
            try:
                source, dependent = _trace(path, departing)
                if dependent:
                    blockers.append(
                        f"Legacy consumer depends on removal scope: {path} (through {source}); "
                        "restore independent sources before removing this recipe"
                    )
                elif not source.is_relative_to(root) and source.is_dir():
                    raise ValueError(f"Unresolved external directory: {source}")
            except (OSError, ValueError, RuntimeError) as error:
                blockers.append(f"Cannot verify legacy link {path}: {error}")
        directories.sort()
