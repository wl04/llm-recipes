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


def _data_hint(path: Path, *, warn: bool, database: Path | None = None) -> Path | None:
    raw = _read_optional(path, 8192 if database is not None else 65536)
    if raw is None:
        return None
    registered_database = None
    try:
        if database is not None:
            record = json.loads(raw)
            if not isinstance(record, dict):
                raise ValueError("Expected a registration object")
            saved_database = record.get("database")
            if isinstance(saved_database, str) and "\0" not in saved_database:
                saved_path = Path(saved_database)
                if saved_path.is_absolute():
                    registered_database = saved_path
            data_path = record["data_path"]
        else:
            data_path = tomllib.loads(raw.decode()).get("data")
            if data_path is None:
                return None
        if not isinstance(data_path, str) or not Path(data_path).is_absolute() or "\0" in data_path:
            raise ValueError("Expected an absolute data path")
    except (KeyError, ValueError, RecursionError) as exc:
        if warn:
            print(
                f"Cannot read a data path from {str(path)!r} ({type(exc).__name__}); "
                "pass any custom paths explicitly.",
                file=sys.stderr,
            )
        data_path = None
    if registered_database is not None and registered_database != database:
        raise ValueError("Set XDG_STATE_HOME to match the registered store before purging.")
    return Path(data_path) if data_path is not None else None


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


def _plan(
    repo: Path, home: Path, requested: tuple[str, ...], *, warn: bool = False
) -> dict[Path, DirectorySnapshot]:
    authority = home / ".llm-recipes-authority"
    config = _xdg_path("XDG_CONFIG_HOME", home / ".config")
    state = _xdg_path("XDG_STATE_HOME", home / ".local/state")
    data = _xdg_path("XDG_DATA_HOME", home / ".local/share")
    cache = _xdg_path("XDG_CACHE_HOME", home / ".cache")
    if _present(authority / "activation.json"):
        raise ValueError("Managed release kits are not supported by this script.")
    custom = tuple(dict.fromkeys(Path(path) for path in requested))
    known = (
        _data_hint(config / "settings.toml", warn=warn),
        _data_hint(authority / "registration.json", warn=warn, database=state / "launcher.sqlite3"),
    )
    for path in known:
        if path is not None and path != data and path not in custom:
            raise ValueError(
                f"Review the custom data directory and pass it explicitly: {str(path)!r}"
            )
    roots = [config, state, data, cache, *(path for path in custom if path != data)]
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


def _raise_walk_error(error: OSError) -> None:
    raise error


def _unseal_directories(path: Path, parent: int, expected: Identity) -> None:
    root = os.open(path.name, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=parent)
    try:
        if _identity(os.fstat(root)) != expected:
            raise ValueError(f"Deletion target changed: {str(path)!r}")
        for _, _, _, fd in os.fwalk(".", dir_fd=root, onerror=_raise_walk_error):
            info = os.fstat(fd)
            if info.st_dev != expected[0]:
                raise ValueError(f"Directory crosses a filesystem boundary: {str(path)!r}")
            mode = stat.S_IMODE(info.st_mode)
            if info.st_uid == os.getuid() and not mode & stat.S_IWUSR:
                os.fchmod(fd, mode | stat.S_IWUSR)
    finally:
        os.close(root)


def _erase(plan: dict[Path, DirectorySnapshot]) -> None:
    if any(mount.is_relative_to(path) for mount in _mounts() for path in plan):
        raise ValueError("A launcher directory contains a mount; no directories removed.")
    for path, expected in plan.items():
        with _inspect_directory(path) as (current, parent):
            if current != expected:
                raise ValueError(f"Deletion target changed: {str(path)!r}")
            if parent is None or current[1] is None:
                continue
            _unseal_directories(path, parent, current[1])
            try:
                leaf = os.stat(path.name, dir_fd=parent, follow_symlinks=False)
            except FileNotFoundError as exc:
                raise ValueError(f"Deletion target disappeared: {str(path)!r}") from exc
            if not stat.S_ISDIR(leaf.st_mode) or _identity(leaf) != current[1]:
                raise ValueError(f"Deletion target changed: {str(path)!r}")
            # Resolve the leaf relative to the verified physical parent, not the displayed path.
            subprocess.run(
                ["rm", "-rf", "--one-file-system", "--preserve-root=all", "--", path.name],
                cwd=f"/proc/self/fd/{parent}",
                pass_fds=(parent,),
                check=True,
            )


def _reset(repo: Path, commit: str, requested: tuple[str, ...]) -> None:
    home = Path(os.environ["HOME"])
    plan = _plan(repo, home, requested, warn=True)
    installed = subprocess.check_output(["uv", "tool", "list"], text=True)
    if commit:
        print(f"Install main at {commit} after permanently deleting:")
    else:
        print("Permanently delete launcher files without reinstalling:")
    for path in plan:
        print(f"  {shlex.quote(str(path))}")
    if input("Type DELETE to continue: ") != "DELETE":
        raise ValueError("Aborted. No changes made.")
    if _plan(repo, home, requested) != plan:
        raise ValueError("A deletion target changed after confirmation. No changes made.")
    if re.search(r"^llm-recipes(?:\s|$)", installed, re.MULTILINE):
        subprocess.run(["uv", "tool", "uninstall", "llm-recipes"], check=True)
    _erase(plan)
    if not commit:
        return
    bin_dir = Path(subprocess.check_output(["uv", "tool", "dir", "--bin"], text=True).rstrip("\n"))
    source = f"git+https://github.com/wl04/llm-recipes.git@{commit}"
    subprocess.run(["uv", "tool", "install", "--python", "3.14", source], check=True)
    subprocess.run([bin_dir / "llm-recipes", "--version"], check=True)
    subprocess.run([bin_dir / "llm-recipes", "paths"], check=True)


if __name__ == "__main__":
    repo, commit, *requested = sys.argv[1:]
    try:
        _reset(Path(repo).resolve(), commit, tuple(requested))
    except EOFError:
        sys.exit("Aborted. No changes made.")
    except (OSError, ValueError, subprocess.CalledProcessError) as exc:
        sys.exit(f"Reset stopped: {exc}")
