"""Verify and erase the store for scripts/reset-launcher.sh."""

import json
import os
import re
import shlex
import stat
import subprocess
import sys
import tomllib
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path

Identity = tuple[int, int]
DirectorySnapshot = tuple[tuple[Identity, ...], Identity | None]
_MOUNTINFO = Path("/proc/self/mountinfo")


def _identity(info: os.stat_result) -> Identity:
    return info.st_dev, info.st_ino


@contextmanager
def _inspect_directory(path: Path) -> Iterator[tuple[DirectorySnapshot, int | None]]:
    flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
    parent = os.open("/", flags)
    try:
        ancestors = [_identity(os.fstat(parent))]
        for part in path.parent.parts[1:]:
            try:
                child = os.open(part, flags, dir_fd=parent)
            except FileNotFoundError:
                yield (tuple(ancestors), None), None
                return
            os.close(parent)
            parent = child
            ancestors.append(_identity(os.fstat(parent)))
        try:
            info = os.stat(path.name, dir_fd=parent, follow_symlinks=False)
        except FileNotFoundError:
            yield (tuple(ancestors), None), parent
        else:
            if not stat.S_ISDIR(info.st_mode):
                raise ValueError(f"Refusing unsafe deletion target: {str(path)!r}")
            yield (tuple(ancestors), _identity(info)), parent
    finally:
        os.close(parent)


def _read_optional(path: Path, limit: int) -> bytes | None:
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    except FileNotFoundError:
        return None
    with os.fdopen(fd, "rb") as stream:
        if not stat.S_ISREG(os.fstat(stream.fileno()).st_mode):
            raise ValueError(f"Expected a regular file: {str(path)!r}")
        content = stream.read(limit + 1)
        if len(content) > limit:
            raise ValueError(f"File exceeds the size limit: {str(path)!r}")
        return content


def _present(path: Path) -> bool:
    try:
        path.lstat()
    except FileNotFoundError:
        return False
    return True


def _registered_data(authority: Path, database: Path, default: Path, requested: str) -> Path:
    raw = _read_optional(authority / "registration.json", 8192)
    if raw is None:
        if _present(authority) or _present(database):
            raise ValueError("Authority registration is missing for an existing store.")
        if requested:
            raise ValueError("No custom data directory is registered; omit the argument.")
        return default
    invalid = "Authority registration is incomplete or malformed."
    try:
        record = json.loads(raw)
    except (ValueError, RecursionError) as exc:
        raise ValueError(invalid) from exc
    if not isinstance(record, dict):
        raise ValueError(invalid)
    store = record.get("store")
    if not isinstance(store, str) or not store:
        raise ValueError(invalid)
    for field in ("database", "data_path"):
        value = record.get(field)
        if not isinstance(value, str) or not Path(value).is_absolute() or "\0" in value:
            raise ValueError(invalid)
    if Path(record["database"]) != database:
        raise ValueError("XDG_STATE_HOME does not match the registered store.")
    data = Path(record["data_path"])
    if data != default and requested != str(data):
        raise ValueError(f"Review the custom data directory and pass it explicitly: {str(data)!r}")
    if data == default and requested:
        raise ValueError("No custom data directory is registered; omit the argument.")
    paths = (
        ("file", database),
        ("state", database.parent),
        ("data", data),
        ("authority", authority),
    )
    for field, path in paths:
        identity = record.get(field)
        if (
            not isinstance(identity, list)
            or len(identity) != 2
            or not all(type(number) is int for number in identity)
        ):
            raise ValueError(invalid)
        info = path.lstat()
        correct_type = (
            stat.S_ISREG(info.st_mode) and info.st_nlink == 1
            if field == "file"
            else stat.S_ISDIR(info.st_mode)
        )
        if (
            not correct_type
            or path.resolve() != path
            or info.st_uid != os.getuid()
            or info.st_mode & 0o022
            or identity != list(_identity(info))
        ):
            raise ValueError(f"Registered {field} identity changed or is unsafe: {str(path)!r}")
    return data


def _xdg_path(variable: str, fallback: Path) -> Path:
    return Path(os.environ.get(variable) or fallback) / "llm-recipes"


def _mounts() -> list[Path]:
    mounts = []
    for row in _MOUNTINFO.read_bytes().split(b"\n"):
        if row:
            path = row.split(b" ", 5)[4]
            decoded = re.sub(rb"\\([0-7]{3})", lambda match: bytes([int(match[1], 8)]), path)
            mounts.append(Path(os.fsdecode(decoded)))
    return mounts


def _mount_at(path: Path, mounts: list[Path]) -> Path:
    return max(
        (mount for mount in mounts if path.is_relative_to(mount)), key=lambda p: len(p.parts)
    )


def _plan(repo: Path, home: Path, requested: str) -> dict[Path, DirectorySnapshot]:
    authority = home / ".llm-recipes-authority"
    config = _xdg_path("XDG_CONFIG_HOME", home / ".config")
    state = _xdg_path("XDG_STATE_HOME", home / ".local/state")
    data = _xdg_path("XDG_DATA_HOME", home / ".local/share")
    cache = _xdg_path("XDG_CACHE_HOME", home / ".cache")
    if _present(authority / "activation.json"):
        raise ValueError("Managed release kits are not supported by this script.")
    registered = _registered_data(authority, state / "launcher.sqlite3", data, requested)
    settings = _read_optional(config / "settings.toml", 65536)
    if settings is not None:
        saved = tomllib.loads(settings.decode()).get("data", str(data))
        if not isinstance(saved, str) or Path(saved) not in (data, registered):
            raise ValueError("Configured data does not match the registered store.")
    roots = [config, state, data, cache]
    if registered != data:
        roots.append(registered)
    roots.append(authority)
    mounts = _mounts()
    with _inspect_directory(repo) as (checkout, _), _inspect_directory(home) as (account, _):
        checkout_ancestors, checkout_identity = checkout
        account_ancestors, account_identity = account
    protected_directories = {
        *checkout_ancestors,
        checkout_identity,
        *account_ancestors,
        account_identity,
    }
    protected_mounts = [
        (_mount_at(repo, mounts), repo.stat().st_dev),
        (_mount_at(home, mounts), home.stat().st_dev),
        *((mount, mount.stat().st_dev) for mount in mounts if mount.is_relative_to(repo)),
    ]
    if len(set(roots)) != len(roots):
        raise ValueError("Launcher directories must be separate.")
    plan: dict[Path, DirectorySnapshot] = {}
    for root in roots:
        if (
            root.anchor != "/"
            or not str(root).isprintable()
            or root.resolve() != root
            or home.is_relative_to(root)
            or repo.is_relative_to(root)
            or root.is_relative_to(repo)
            or any(mount.is_relative_to(root) for mount in mounts)
        ):
            raise ValueError(f"Refusing unsafe deletion target: {str(root)!r}")
        if any(root.is_relative_to(other) for other in roots if other != root):
            raise ValueError(f"Refusing overlapping deletion target: {str(root)!r}")
        with _inspect_directory(root) as (snapshot, _):
            ancestors, identity = snapshot
            if identity is not None:
                if identity in protected_directories or checkout_identity in ancestors:
                    raise ValueError(f"Target overlaps a protected directory: {str(root)!r}")
                mount = _mount_at(root, mounts)
                if any(
                    identity[0] == device and mount != protected
                    for protected, device in protected_mounts
                ):
                    raise ValueError(
                        f"Refusing alternate mount of a protected filesystem: {str(root)!r}"
                    )
            plan[root] = snapshot
    return plan


def _erase(plan: dict[Path, DirectorySnapshot]) -> None:
    if any(mount.is_relative_to(path) for mount in _mounts() for path in plan):
        raise ValueError("A launcher directory contains a mount; no directories removed.")
    for path, expected in plan.items():
        with _inspect_directory(path) as (current, parent):
            if current != expected:
                raise ValueError(f"Deletion target changed: {str(path)!r}")
            if parent is None or current[1] is None:
                continue
            # Resolve the leaf relative to the verified physical parent, not the displayed path.
            subprocess.run(
                ["rm", "-rf", "--one-file-system", "--preserve-root=all", "--", path.name],
                cwd=f"/proc/self/fd/{parent}",
                pass_fds=(parent,),
                check=True,
            )


def _reset(repo: Path, commit: str, requested: str) -> None:
    home = Path(os.environ["HOME"])
    plan = _plan(repo, home, requested)
    bin_dir = Path(subprocess.check_output(["uv", "tool", "dir", "--bin"], text=True).rstrip("\n"))
    installed = subprocess.check_output(["uv", "tool", "list"], text=True)
    print(f"Install main at {commit} after permanently deleting:")
    for path in plan:
        print(f"  {shlex.quote(str(path))}")
    if input("Type DELETE to continue: ") != "DELETE":
        raise ValueError("Aborted. No changes made.")
    if _plan(repo, home, requested) != plan:
        raise ValueError("A deletion target changed after confirmation. No changes made.")
    if re.search(r"^llm-recipes(?:\s|$)", installed, re.MULTILINE):
        subprocess.run(["uv", "tool", "uninstall", "llm-recipes"], check=True)
    _erase(plan)
    source = f"git+https://github.com/wl04/llm-recipes.git@{commit}"
    subprocess.run(["uv", "tool", "install", "--python", "3.14", source], check=True)
    subprocess.run([bin_dir / "llm-recipes", "--version"], check=True)
    subprocess.run([bin_dir / "llm-recipes", "paths"], check=True)


if __name__ == "__main__":
    repo, commit, requested = sys.argv[1:]
    try:
        _reset(Path(repo).resolve(), commit, requested)
    except EOFError:
        sys.exit("Aborted. No changes made.")
    except (OSError, ValueError, subprocess.CalledProcessError) as exc:
        sys.exit(f"Reset stopped: {exc}")
